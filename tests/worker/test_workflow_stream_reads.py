"""Tests of Stream reads in Workflow code, with a Worker on the test server."""

import asyncio
import contextlib
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import timedelta
from typing import Any

import pytest

import temporalio.streams
import temporalio.streams.workflow
from temporalio import activity, workflow
from temporalio.api.enums.v1 import StreamErrorReason
from temporalio.api.streamservice.v1 import DueWatch
from temporalio.client import Client, WorkflowHandle
from temporalio.streams import StreamError, StreamRef
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker
from tests.helpers import assert_task_fail_eventually, new_worker
from tests.helpers.streams import (
    FaultStore,
    RunOptions,
    run,
    stream_client,
    written_records,
)


@pytest.fixture(autouse=True)
def skip_without_a_notifier(env: WorkflowEnvironment) -> None:
    if env.supports_time_skipping:
        pytest.skip(
            "A run that waits for a Record has no Workflow Task and no Timer, so a "
            "time-skipping server takes it for idle. The older one also has no "
            "standalone Activities, which wake the run"
        )


async def _stream(client: Client, id: str, *bodies: int) -> None:
    """Create a Stream with the given Records."""
    stream = await client.create_stream(id=id, body_type=int)
    if bodies:
        stream.append(*bodies)
        await stream.flush()


async def _append(client: Client, id: str, *bodies: Any) -> None:
    stream = client.get_stream(StreamRef[Any](id=id))
    stream.append(*bodies)
    await stream.flush()


@workflow.defn
class _ReadWorkflow:
    """Reads the given number of Records from each Stream at the same time."""

    @workflow.run
    async def run(self, counts: dict[str, int]) -> dict[str, list[int]]:
        async def read(id: str, count: int) -> list[int]:
            bodies: list[int] = []
            stream = temporalio.streams.workflow.get_stream(StreamRef[int](id=id))
            async for record in stream.read(max_records=2):
                bodies.append(record.body)
                if len(bodies) == count:
                    break
            return bodies

        read_all = [read(id, count) for id, count in counts.items()]
        return dict(zip(counts, await asyncio.gather(*read_all)))


async def test_a_workflow_reads_records_from_before_and_after_it_parks(
    client: Client,
) -> None:
    store = FaultStore()
    client = stream_client(client, store)
    await _stream(client, "a", 1, 2, 3)
    await _stream(client, "b")

    async def during(_handle: WorkflowHandle[Any, Any], _worker: Worker) -> None:
        # Wait for the watches on both Streams. Once the Workflow Task ends, only the
        # notifier can wake the run.
        await store.watched.get()
        await store.watched.get()
        await _append(client, "b", 10)
        await _append(client, "a", 4)
        await _append(client, "b", 20)

    options = RunOptions(_ReadWorkflow, [{"a": 4, "b": 2}], during=during)
    assert (await run(client, options)).result == {"a": [1, 2, 3, 4], "b": [10, 20]}
    assert store.open_iterators == 0


class _LosesConnection(FaultStore):
    """Store that sends more watches than the bridge can buffer, for runs that don't
    exist, and then loses its connection."""

    def __init__(self) -> None:
        super().__init__()
        self.sent = [
            DueWatch(id=f"{uuid.uuid4()}/wf", stream_id="a") for _ in range(250)
        ]
        self.not_removed = {watch.id for watch in self.sent}
        self.removed_all = asyncio.Event()

    async def due_watches(self, request: Any, *, context: Any) -> AsyncIterator[Any]:
        while self.sent:
            yield self.sent.pop()
            if not self.sent:
                raise ConnectionError("The Store lost its connection")
        async for watch in super().due_watches(request, context=context):
            yield watch

    async def remove_watches(self, request: Any, *, context: Any) -> Any:
        self.not_removed -= {watch.id for watch in request.watches}
        if not self.not_removed:
            self.removed_all.set()
        return await super().remove_watches(request, context=context)


async def test_core_gets_each_watch_that_the_store_sent_before_an_error(
    client: Client,
) -> None:
    store = _LosesConnection()
    client = stream_client(client, store)
    await _stream(client, "a")

    async def during(_handle: WorkflowHandle[Any, Any], _worker: Worker) -> None:
        # Core must remove a handled watch even if the run does not exist.
        await store.removed_all.wait()
        await store.watched.get()
        await _append(client, "a", 1)

    options = RunOptions(_ReadWorkflow, [{"a": 1}], during=during)
    assert (await run(client, options)).result == {"a": [1]}


async def test_a_replay_reads_the_same_records_from_the_store(client: Client) -> None:
    store = FaultStore()
    client = stream_client(client, store)
    await _stream(client, "a", *range(5))

    async def during(_handle: WorkflowHandle[Any, Any], _worker: Worker) -> None:
        await store.watched.get()
        await _append(client, "a", 5, 6)

    # Without a cache, each Workflow Task replays the run on the Worker.
    options = RunOptions(_ReadWorkflow, [{"a": 7}], cached=False, during=during)
    ran = await run(client, options)
    assert ran.result == {"a": list(range(7))}

    store.calls.clear()
    replayer = Replayer(
        workflows=[_ReadWorkflow], stream_config=client.config()["stream_config"]
    )
    await replayer.replay_workflow(ran.history)
    assert store.calls


@workflow.defn
class _TimeoutWorkflow:
    def __init__(self) -> None:
        self._timed_out = False

    @workflow.run
    async def run(self) -> list[int]:
        records = temporalio.streams.workflow.get_stream(StreamRef[int](id="a")).read()
        try:
            await asyncio.wait_for(anext(records), 0.1)
        except asyncio.TimeoutError:
            self._timed_out = True
        return [(await anext(records)).body, (await anext(records)).body]

    @workflow.update
    async def timed_out(self) -> None:
        await workflow.wait_condition(lambda: self._timed_out)


async def test_a_timeout_loses_no_record_and_repeats_none(client: Client) -> None:
    client = stream_client(client, FaultStore())
    await _stream(client, "a")

    async def during(handle: WorkflowHandle[Any, Any], _worker: Worker) -> None:
        await handle.execute_update(_TimeoutWorkflow.timed_out)
        await _append(client, "a", 1, 2)

    options = RunOptions(_TimeoutWorkflow, during=during, replay=True)
    assert (await run(client, options)).result == [1, 2]


@workflow.defn
class _RefusedWorkflow:
    def __init__(self) -> None:
        self._created = False

    @workflow.run
    async def run(self) -> list[Any]:
        records = temporalio.streams.workflow.get_stream(StreamRef[int](id="a")).read()
        with pytest.raises(StreamError) as raised:
            await anext(records)
        refusal = raised.value
        await workflow.wait_condition(lambda: self._created)
        return [refusal.reason, refusal.message, (await anext(records)).body]

    @workflow.signal
    def created(self) -> None:
        self._created = True


async def test_the_next_anext_after_a_refusal_reads_again(client: Client) -> None:
    store = FaultStore()
    client = stream_client(client, store)
    refused = asyncio.Event()

    async def fault(call: Callable[[], Awaitable[Any]]) -> Any:
        try:
            return await call()
        finally:
            refused.set()

    store.faults["read_records"].append(fault)

    async def during(handle: WorkflowHandle[Any, Any], _worker: Worker) -> None:
        await refused.wait()
        await _stream(client, "a", 1)
        await handle.signal(_RefusedWorkflow.created)

    options = RunOptions(_RefusedWorkflow, during=during)
    assert (await run(client, options)).result == [
        StreamErrorReason.STREAM_ERROR_REASON_NOT_FOUND,
        "The Stream 'a' doesn't exist",
        1,
    ]


@workflow.defn
class _BadBodyWorkflow:
    @workflow.run
    async def run(self) -> list[str]:
        records = temporalio.streams.workflow.get_stream(StreamRef[int](id="a")).read()
        errors = [str((await anext(records)).body)]
        for _ in range(2):
            try:
                await anext(records)
            except Exception as err:
                errors.append(repr(err))
        return errors


async def test_a_body_that_does_not_convert_raises_what_a_client_read_raises(
    client: Client,
) -> None:
    client = stream_client(client, FaultStore())
    await _stream(client, "a", 1)
    await _append(client, "a", "not a number")
    with pytest.raises(Exception) as raised:
        await written_records(client.get_stream(StreamRef[int](id="a")))
    ran = await run(client, RunOptions(_BadBodyWorkflow))
    assert ran.result == ["1", repr(raised.value), repr(raised.value)]


@activity.defn
async def _one() -> int:
    return 1


@workflow.defn
class _WaitingWorkflow:
    def __init__(self) -> None:
        self._signals: list[int] = []

    @workflow.run
    async def run(self) -> list[int]:
        records = temporalio.streams.workflow.get_stream(StreamRef[int](id="a")).read()
        record = asyncio.ensure_future(anext(records))
        await workflow.wait_condition(lambda: bool(self._signals))
        ran = await workflow.execute_activity(
            _one, start_to_close_timeout=timedelta(seconds=10)
        )
        assert not record.done()
        temporalio.streams.workflow.get_stream(StreamRef[int](id="a")).append(3)
        return [*self._signals, ran, (await record).body]

    @workflow.signal
    def signal(self, value: int) -> None:
        self._signals.append(value)


async def test_a_signal_and_an_activity_result_reach_a_run_that_waits_for_a_record(
    client: Client,
) -> None:
    store = FaultStore()
    client = stream_client(client, store)
    await _stream(client, "a")

    async def during(handle: WorkflowHandle[Any, Any], _worker: Worker) -> None:
        await store.watched.get()
        await handle.signal(_WaitingWorkflow.signal, 2)

    options = RunOptions(_WaitingWorkflow, activities=[_one], during=during)
    assert (await run(client, options)).result == [2, 1, 3]


@workflow.defn
class _CloseWorkflow:
    @workflow.run
    async def run(self) -> list[int]:
        stream = temporalio.streams.workflow.get_stream(StreamRef[int](id="a"))
        async with contextlib.aclosing(stream.read(max_records=2)) as records:
            first = await anext(records)
        # The closed iterator must not return the unread Record of its page.
        after_close = [record.body async for record in records]
        assert not after_close
        second = await anext(stream.read(after_offset=first.offset))
        return [first.body, second.body]


async def test_a_closed_iterator_has_no_more_records(client: Client) -> None:
    client = stream_client(client, FaultStore())
    await _stream(client, "a", 1, 2, 3)
    options = RunOptions(_CloseWorkflow, replay=True)
    assert (await run(client, options)).result == [1, 2]


class _NoWatches(FaultStore):
    due_watches = temporalio.streams.StreamStore.due_watches
    remove_watches = temporalio.streams.StreamStore.remove_watches


async def test_a_read_from_a_store_without_watches_fails_the_workflow_task(
    client: Client,
) -> None:
    client = stream_client(client, _NoWatches())
    await _stream(client, "a", 1)
    async with new_worker(client, _ReadWorkflow) as worker:
        handle = await client.start_workflow(
            _ReadWorkflow.run,
            {"a": 1},
            id=f"wf-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        await assert_task_fail_eventually(
            handle,
            message_contains="This Store has no due_watches",
        )
        await handle.terminate()


@workflow.defn
class _RefusalWorkflow:
    @workflow.run
    async def run(self) -> list[Any]:
        records = temporalio.streams.workflow.get_stream(StreamRef[int](id="a")).read()
        with pytest.raises(StreamError) as raised:
            await anext(records)
        return [raised.value.reason, raised.value.message]


class _WrongReason(FaultStore):
    async def remove_watches(self, request: Any, *, context: Any) -> Any:
        raise StreamError(
            "No such notifier",
            reason=StreamErrorReason.STREAM_ERROR_REASON_NOT_FOUND,
        )


async def test_a_watch_method_cannot_refuse_a_read_as_a_missing_stream(
    client: Client,
) -> None:
    client = stream_client(client, _WrongReason())
    await _stream(client, "a", 1)
    reason, message = (await run(client, RunOptions(_RefusalWorkflow))).result
    assert reason == StreamErrorReason.STREAM_ERROR_REASON_STORE_CORRUPT
    assert "No such notifier" in message
