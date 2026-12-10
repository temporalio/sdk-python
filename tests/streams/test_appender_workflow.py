"""Tests of the buffered appender in Workflow code, with a Worker on the test server."""

import asyncio
import uuid
from typing import Any

import pytest

import temporalio.streams
import temporalio.streams.workflow
from temporalio import workflow
from temporalio.api.streamservice.v1 import AppendRecordsRequest
from temporalio.client import Client
from temporalio.converter import PayloadConverter
from temporalio.nexus.system.stream_service import StreamRef
from temporalio.worker import Replayer
from tests.helpers import new_worker
from tests.helpers.streams import FaultStore, RunOptions, run, sets, stream_client

_TOOLS = 4
_EVENTS = 3
_SIGNALS = 5


@workflow.defn
class _ToolsWorkflow:
    @workflow.run
    async def run(self, stream_id: str) -> None:
        stream = temporalio.streams.workflow.get_stream(StreamRef[int](id=stream_id))
        async with temporalio.streams.BufferedAppender(stream) as events:

            async def tool(index: int) -> None:
                for event in range(_EVENTS):
                    events.append(index * _EVENTS + event)
                    await asyncio.sleep(0)

            await asyncio.gather(*(tool(index) for index in range(_TOOLS)))


@workflow.defn
class _HandlersWorkflow:
    @workflow.init
    def __init__(self, stream_id: str) -> None:
        self._events = temporalio.streams.BufferedAppender(
            temporalio.streams.workflow.get_stream(StreamRef[int](id=stream_id))
        )
        self._written = 0

    @workflow.signal
    async def event(self, value: int) -> None:
        async with self._events:
            self._events.append(value)
        self._written += 1

    @workflow.run
    async def run(self, _stream_id: str) -> None:
        await workflow.wait_condition(lambda: self._written == _SIGNALS)


@workflow.defn
class _OutsideBlockWorkflow:
    @workflow.run
    async def run(self, stream_id: str) -> list[str]:
        appender = temporalio.streams.BufferedAppender(
            temporalio.streams.workflow.get_stream(StreamRef[int](id=stream_id))
        )
        errors = []
        try:
            appender.append(1)
        except RuntimeError as err:
            errors.append(str(err))
        async with appender:
            appender.append(2)
        try:
            appender.append(3)
        except RuntimeError as err:
            errors.append(str(err))
        return errors


@workflow.defn
class _MinBatchWorkflow:
    def __init__(self) -> None:
        self._done = False

    @workflow.signal
    def done(self) -> None:
        self._done = True

    @workflow.run
    async def run(self, stream_id: str) -> None:
        stream = temporalio.streams.workflow.get_stream(StreamRef[int](id=stream_id))
        async with temporalio.streams.BufferedAppender(
            stream, min_batch_records=3, max_batch_records=3
        ) as appender:
            appender.append(1, 2, 3, 4, 5)
            await workflow.wait_condition(lambda: self._done)


def _batches(store: FaultStore) -> list[list[int]]:
    """Return the Records of each append that reached the Store."""
    return [
        [
            PayloadConverter.default.from_payload(record.body, int)
            for record in request.records
        ]
        for request in store.requests
        if isinstance(request, AppendRecordsRequest)
    ]


@pytest.mark.parametrize("cached", [True, False])
async def test_appends_of_concurrent_coroutines_share_batches_and_replay(
    client: Client, cached: bool
) -> None:
    store = FaultStore()
    client = stream_client(client, store)
    await client.create_stream(id="tools", body_type=int)
    # With no cache, each Workflow Task replays the run, so the batches must form again
    # in the same way.
    options = RunOptions(_ToolsWorkflow, ["tools"], cached=cached, replay=True)
    ran = await run(client, options)
    assert ran.result is None
    batches = _batches(store)
    # The replay of the Replayer took the results from History and wrote nothing.
    assert sum(map(len, batches)) == _TOOLS * _EVENTS
    assert 1 < len(batches) < _TOOLS * _EVENTS
    written = [value for batch in batches for value in batch]
    for index in range(_TOOLS):
        own = [value for value in written if value // _EVENTS == index]
        assert own == [index * _EVENTS + event for event in range(_EVENTS)]


@pytest.mark.parametrize("cached", [True, False])
async def test_signal_handlers_of_one_activation_share_one_append(
    client: Client, cached: bool
) -> None:
    store = FaultStore()
    client = stream_client(client, store)
    await client.create_stream(id="handlers", body_type=int)
    task_queue = f"tq-{uuid.uuid4()}"
    handle = await client.start_workflow(
        _HandlersWorkflow.run,
        "handlers",
        id=f"wf-{uuid.uuid4()}",
        task_queue=task_queue,
    )
    # The signals arrive before a Worker polls, so their handlers run in the first
    # activation.
    for value in range(_SIGNALS):
        await handle.signal(_HandlersWorkflow.event, value)
    async with new_worker(
        client,
        _HandlersWorkflow,
        task_queue=task_queue,
        max_cached_workflows=1000 if cached else 0,
    ):
        await handle.result()
    await Replayer(
        workflows=[_HandlersWorkflow],
        data_converter=client.data_converter,
        stream_config=client.config()["stream_config"],
    ).replay_workflow(await handle.fetch_history())
    assert _batches(store) == [list(range(_SIGNALS))]


async def test_workflow_appends_outside_async_with_raise_on_a_worker(
    client: Client,
) -> None:
    store = FaultStore()
    client = stream_client(client, store)
    await client.create_stream(id="outside", body_type=int)
    ran = await run(client, RunOptions(_OutsideBlockWorkflow, ["outside"], replay=True))
    assert len(ran.result) == 2
    assert all("`async with`" in message for message in ran.result)
    assert _batches(store) == [[2]]


async def test_records_under_the_minimum_are_written_when_the_block_exits(
    client: Client,
) -> None:
    store = FaultStore()
    client = stream_client(client, store)
    await client.create_stream(id="minimum", body_type=int)
    first_batch_written = asyncio.Event()
    store.faults["append_records"].append(sets(first_batch_written))

    async def check_first_batch(handle: Any, _worker: Any) -> None:
        await asyncio.wait_for(first_batch_written.wait(), 10)
        assert _batches(store) == [[1, 2, 3]]
        page = await client.get_stream(StreamRef[int](id="minimum")).read_page()
        assert [record.body for record in page.records] == [1, 2, 3]
        await handle.signal(_MinBatchWorkflow.done)

    options = RunOptions(
        _MinBatchWorkflow, ["minimum"], replay=True, during=check_first_batch
    )
    assert (await run(client, options)).result is None
    assert _batches(store) == [[1, 2, 3], [4, 5]]
