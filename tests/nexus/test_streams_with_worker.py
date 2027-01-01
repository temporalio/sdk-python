"""Tests of Streams with a Worker on the test server."""

import asyncio
import concurrent.futures
import dataclasses
import threading
from collections.abc import Awaitable, Callable, Sequence
from datetime import timedelta
from typing import Any, cast

import pytest

import temporalio.api.common.v1
import temporalio.bridge.worker
import temporalio.client._stream_store
import temporalio.streams
import temporalio.streams.workflow
from temporalio import activity, workflow
from temporalio.api.enums.v1 import (
    EventType,
    StreamErrorReason,
    TaskQueueType,
    WorkflowTaskFailedCause,
)
from temporalio.api.streamservice.v1 import (
    CreateStreamRequest,
    CreateStreamResponse,
    DescribeStreamResponse,
    ReadRecordsRequest,
)
from temporalio.api.taskqueue.v1 import TaskQueue
from temporalio.api.workflowservice.v1 import DescribeTaskQueueRequest
from temporalio.client import Client, WorkflowFailureError
from temporalio.common import RetryPolicy
from temporalio.converter import (
    DataConverter,
    PayloadCodec,
)
from temporalio.exceptions import ApplicationError
from temporalio.nexus.system.stream_service import (
    ClientProducer,
    Producer,
    ProducerKindClient,
    ProducerKindLocalActivity,
    ProducerKindWorkflow,
    StreamIdConflictPolicy,
    StreamRef,
)
from temporalio.streams import StreamError, current_producer
from temporalio.worker import (
    ActivityInboundInterceptor,
    Interceptor,
    Replayer,
    Worker,
)
from temporalio.worker._workflow_streams import _HAND_OFF_APPENDS
from tests.helpers import (
    LogCapturer,
    assert_task_fail_eventually,
    new_worker,
)
from tests.helpers.streams import (
    CodecCall,
    ContextCodec,
    FaultStore,
    Hold,
    RunOptions,
    answers,
    failure_note,
    loses_answer,
    raises,
    run,
    sets,
    stream_client,
)


async def _answers(
    api: Any, calls: Sequence[Sequence[Any]], store: str | None = None
) -> list[Any]:
    """Call the generated Stream methods in order and return their results.

    ``api`` is a client or the ``temporalio.streams.workflow`` module, which both have
    ``create_stream`` and ``get_stream``. ``store`` is the Store name of each ref.
    """
    streams: dict[str, Any] = {}
    answers: list[Any] = []
    for operation, stream_id, *args in calls:
        stream = streams.get(stream_id) or api.get_stream(
            StreamRef[int](id=stream_id, store=store)
        )
        try:
            if operation == "create":
                policy = StreamIdConflictPolicy(args[0]) if args and args[0] else None
                stream = await api.create_stream(
                    id=stream_id, store=store, id_conflict_policy=policy, body_type=int
                )
                streams[stream_id] = stream
                answers.append([stream.stream_ref.store, stream.created])
            elif operation == "append":
                stream.append(*args[0])
            elif operation == "flush":
                flushed = await stream.flush()
                answers.append([(flushed.last_offset or b"").hex()])
            elif operation == "read":
                page = await stream.read_page()
                bodies = [record.body for record in page.records]
                last = page.records[-1].offset if page.records else b""
                answers.append([bodies, last.hex()])
            else:
                described = await stream.describe()
                answers.append([(described.last_offset or b"").hex()])
        except StreamError as err:
            answers.append(["error", err.reason, err.message])
    return answers


@activity.defn
async def _calls_activity(calls: list[list[Any]]) -> list[Any]:
    return await _answers(activity.client(), calls)


@workflow.defn
class _CallsWorkflow:
    @workflow.run
    async def run(self, calls: list[list[Any]], in_activity: bool = False) -> list[Any]:
        if in_activity:
            return await workflow.execute_activity(
                _calls_activity, calls, start_to_close_timeout=timedelta(seconds=10)
            )
        return await _answers(temporalio.streams.workflow, calls)


@activity.defn
async def _append_one(stream_id: str) -> None:
    stream = activity.client().get_stream(StreamRef[int](id=stream_id))
    stream.append(1)
    await stream.flush()


@workflow.defn
class _OneActivityIdWorkflow:
    @workflow.run
    async def run(self, stream_id: str) -> None:
        for _ in range(2):
            await workflow.execute_activity(
                _append_one,
                stream_id,
                activity_id="one id",
                start_to_close_timeout=timedelta(seconds=10),
            )


async def test_two_activities_with_one_id_write_as_two_producers(
    client: Client,
) -> None:
    store = FaultStore()
    client = stream_client(client, store)
    await client.create_stream(id="one id", body_type=int)
    options = RunOptions(_OneActivityIdWorkflow, ["one id"], activities=[_append_one])
    ran = await run(client, options)
    # The Producer of each Activity has the id of the Activity's scheduled event.
    scheduled = _events(ran.history, EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED)
    page = await store.memory.read_records(
        ReadRecordsRequest(stream_id="one id"),
        context=temporalio.streams.StreamStoreCallContext(),
    )
    producers = [record.producer.workflow_activity for record in page.records]
    assert [(p.activity_id, p.scheduled_event_id) for p in producers] == [
        ("one id", event.event_id) for event in scheduled
    ]


@workflow.defn
class _AppendWorkflow:
    """Runs the Activity ``append`` of a test."""

    @workflow.run
    async def run(self, attempts: int = 1) -> None:
        await workflow.execute_activity(
            "append",
            start_to_close_timeout=timedelta(seconds=10),
            retry_policy=RetryPolicy(
                initial_interval=timedelta(milliseconds=50), maximum_attempts=attempts
            ),
        )


def _lines(client: Client) -> Any:
    return cast(Any, client._impl)._stream_appends._lines


def _unraised(logs: LogCapturer) -> list[Any]:
    """Return each logged failure of an append that no flush raised."""
    return logs.find_all(lambda record: "no flush raised" in record.message)


@pytest.mark.parametrize("fails", [False, True])
async def test_the_append_lines_of_an_activity_attempt_go_when_it_ends(
    client: Client, fails: bool
) -> None:
    client = stream_client(client, FaultStore())
    # The Stream doesn't exist, so the Store refuses each append.
    stream = client.get_stream(StreamRef[int](id="missing"))
    other = Producer(
        kind=ProducerKindClient(ClientProducer(namespace="default", id="other"))
    )

    @activity.defn(name="append")
    async def append() -> None:
        stream.append(1)
        stream.append(2, producer=other)
        while any(line._calls for line in _lines(client).values()):
            await asyncio.sleep(0)
        if fails:
            raise ApplicationError("The attempt fails")

    with LogCapturer().logs_captured(activity.logger.base_logger) as logs:
        await run(client, RunOptions(_AppendWorkflow, activities=[append]))
    [warning] = _unraised(logs)
    assert warning.message.startswith(
        "An append of the Activity attempt to the Stream 'missing' failed with "
        "stream_not_found"
    )
    assert warning.__dict__["temporal_activity"]["activity_type"] == "append"
    # The caller can still flush with the Producer that it passed.
    assert len(_lines(client)) == 1
    with pytest.raises(StreamError):
        await stream.flush(producer=other)


async def test_a_pending_append_goes_on_after_its_activity_attempt_ends(
    client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(temporalio.client._stream_store, "_MAX_LINES", 1)
    store, held = FaultStore(), Hold()
    store.faults["append_records"].append(held)
    client = stream_client(client, store)
    stream = client.get_stream(StreamRef[int](id="missing"))

    @activity.defn(name="append")
    async def append() -> None:
        stream.append(1)

    await run(client, RunOptions(_AppendWorkflow, activities=[append]))
    with pytest.raises(RuntimeError, match="at most 1 append lines"):
        stream.append(2)
    assert not held.cancelled.is_set()
    held.release()
    [line] = _lines(client).values()
    while line._calls:
        await asyncio.sleep(0)
    # The attempt ended, so the refusal of append 1 doesn't block another Producer.
    stream.append(2)


async def test_an_attempt_can_append_with_the_producer_of_an_ended_attempt(
    client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(temporalio.client._stream_store, "_MAX_LINES", 1)
    fenced = StreamError("fenced", reason=StreamErrorReason.STREAM_ERROR_REASON_FENCED)
    store, first, second = FaultStore(), Hold(), Hold()
    store.faults["append_records"].extend([first, lambda _: second(refused)])
    client = stream_client(client, store)
    stream = await client.create_stream(id="s", body_type=int)
    producers: list[Producer] = []

    async def refused() -> None:
        raise fenced

    @activity.defn(name="append")
    async def append() -> None:
        if activity.info().attempt == 1:
            producers.append(current_producer())
            stream.append(1)
            raise ApplicationError("The first attempt fails")
        stream.append(2, producer=producers[0])
        await second.started.wait()
        # Append 1 gets its result while append 2 is pending. The sleep lets the client
        # process it.
        first.release()
        await asyncio.sleep(0.01)
        second.release()
        await asyncio.sleep(0.01)
        # The client keeps the line until a flush raises the refusal.
        with pytest.raises(RuntimeError, match="at most 1 append lines"):
            stream.append(3)
        with pytest.raises(StreamError) as raised:
            await stream.flush(producer=producers[0])
        assert raised.value is fenced

    ran = await run(client, RunOptions(_AppendWorkflow, [2], activities=[append]))
    assert ran.result is None


async def test_an_attempt_that_ends_late_keeps_the_line_of_the_next_attempt(
    client: Client,
) -> None:
    fenced = StreamError("fenced", reason=StreamErrorReason.STREAM_ERROR_REASON_FENCED)
    store = FaultStore()
    store.faults["append_records"].extend([lambda call: call(), raises(fenced)])
    client = stream_client(client, store)
    stream = await client.create_stream(id="s", body_type=int)
    producers: list[Producer] = []
    refused = asyncio.Event()

    @activity.defn(name="append")
    async def append() -> None:
        info = activity.info()
        if info.attempt == 1:
            producers.append(current_producer())
            stream.append(1)
            await stream.flush()
            # The server starts attempt 2 while this code still runs, as after a timeout.
            handle = client.get_async_activity_handle(task_token=info.task_token)
            await handle.fail(ApplicationError("The first attempt fails"))
            await refused.wait()
            return
        stream.append(2, producer=producers[0])
        while any(line._calls for line in _lines(client).values()):
            await asyncio.sleep(0)
        refused.set()
        # Attempt 1 ends during the sleep.
        await asyncio.sleep(0.05)
        with pytest.raises(StreamError) as raised:
            await stream.flush(producer=producers[0])
        assert raised.value is fenced

    ran = await run(client, RunOptions(_AppendWorkflow, [2], activities=[append]))
    assert ran.result is None


async def test_an_activity_completes_if_the_cleanup_of_its_appends_fails(
    client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    def end_attempt(_: Any) -> None:
        raise RuntimeError("The cleanup fails")

    appends = temporalio.client._stream_store._ClientStreamAppends
    monkeypatch.setattr(appends, "end_attempt", end_attempt)
    client = stream_client(client, FaultStore())
    stream = await client.create_stream(id="s", body_type=int)

    @activity.defn(name="append")
    async def append() -> None:
        stream.append(1)

    with LogCapturer().logs_captured(activity.logger.base_logger) as logs:
        ran = await run(client, RunOptions(_AppendWorkflow, activities=[append]))
    assert ran.result is None
    assert logs.find_log("Failed cleaning up the Stream appends")


async def test_the_append_lines_of_a_sync_activity_go_after_it_ends(
    client: Client,
) -> None:
    client = stream_client(client, FaultStore())
    stream = client.get_stream(StreamRef[int](id="missing"))

    async def append() -> None:
        stream.append(1)

    @activity.defn(name="append")
    def append_in_a_new_event_loop() -> None:
        loop = asyncio.new_event_loop()
        loop.run_until_complete(append())
        loop.close()

    with (
        concurrent.futures.ThreadPoolExecutor(1) as executor,
        LogCapturer().logs_captured(activity.logger.base_logger) as logs,
    ):
        options = RunOptions(
            _AppendWorkflow,
            activities=[append_in_a_new_event_loop],
            worker={"activity_executor": executor},
        )
        await run(client, options)
    assert len(_unraised(logs)) == 1
    assert not _lines(client)


async def test_an_activity_that_completes_asynchronously_can_still_flush(
    client: Client,
) -> None:
    client = stream_client(client, FaultStore())
    stream = client.get_stream(StreamRef[int](id="missing"))
    started: asyncio.Queue[tuple[bytes, Producer]] = asyncio.Queue()

    @activity.defn(name="append")
    async def append() -> None:
        stream.append(1)
        started.put_nowait((activity.info().task_token, current_producer()))
        activity.raise_complete_async()

    producers: list[Producer] = []

    async def complete(_handle: Any, _worker: Worker) -> None:
        token, producer = await started.get()
        producers.append(producer)
        await client.get_async_activity_handle(task_token=token).complete()

    options = RunOptions(_AppendWorkflow, activities=[append], during=complete)
    await run(client, options)
    with pytest.raises(StreamError):
        await stream.flush(producer=producers[0])


@activity.defn
async def _write_local_attempt(stream_id: str, retry: bool) -> str:
    info = activity.info()
    stream = activity.client().get_stream(StreamRef[str](id=stream_id))
    stream.append(info.activity_id)
    await stream.flush()
    if retry and info.attempt == 1:
        await activity.wait_for_worker_shutdown()
        raise ApplicationError("retry after a timer")
    kind = current_producer().kind
    assert isinstance(kind, ProducerKindLocalActivity)
    return kind.value.activity_id


@workflow.defn
class _LocalProducerWorkflow:
    @workflow.run
    async def run(self, stream_id: str) -> None:
        original_id = await workflow.execute_local_activity(
            _write_local_attempt,
            args=[stream_id, True],
            start_to_close_timeout=timedelta(seconds=10),
            local_retry_threshold=timedelta(milliseconds=50),
            retry_policy=RetryPolicy(
                initial_interval=timedelta(milliseconds=250), maximum_attempts=2
            ),
        )
        await workflow.execute_local_activity(
            _write_local_attempt,
            args=[stream_id, False],
            activity_id=original_id,
            start_to_close_timeout=timedelta(seconds=10),
        )


@workflow.defn
class _OutageThenLimitWorkflow:
    @workflow.run
    async def run(self, stream_id: str) -> list[Any]:
        stream = temporalio.streams.workflow.get_stream(StreamRef[int](id=stream_id))
        stream.append(1)
        outage: list[Any] = []
        try:
            await stream.flush()
        except StreamError as err:
            outage = [err.reason, err.message]
        # The Timer puts append 2 in a new Workflow Task while append 1
        # is still pending.
        await workflow.sleep(timedelta(milliseconds=1))
        stream.append(2)
        # Core holds append 2 and keeps the Workflow Task open. A flush here would raise
        # the outage of append 1 before the heartbeat.
        await workflow.sleep(timedelta(milliseconds=1))
        await stream.flush()
        return outage


@pytest.mark.parametrize("entry", [True, False])
async def test_the_workflow_store_configs_of_the_config_reach_core(
    client: Client, entry: bool
) -> None:
    store, writing = FaultStore(), Hold()
    quick = temporalio.streams.WorkflowStreamStoreConfig(
        outage_deadline=timedelta(milliseconds=200), max_pending_append_bytes=1
    )
    if entry:
        client = stream_client(
            client, store, workflow_store_configs={store.name(): quick}
        )
    else:
        client = stream_client(client, store, default_workflow_store_config=quick)
    await client.create_stream(id="configs", body_type=int)
    store.faults["append_records"].append(writing)
    options = RunOptions(
        _OutageThenLimitWorkflow, ["configs"], task_timeout=timedelta(seconds=2)
    )
    # With the default deadline of 1 minute, the flush would return after the Store
    # writes append 1 at 20 seconds. It fails only if Core has the `quick` config.
    release = asyncio.get_running_loop().call_later(20, writing.release)
    ran = await run(client, options)
    release.cancel()
    [reason, message] = ran.result
    assert reason == StreamErrorReason.STREAM_ERROR_REASON_STORE_UNAVAILABLE
    assert "for 200ms" in message
    # Append 2 would take the pending bytes past the limit of the config, so Core
    # held it and failed the Workflow Task at its heartbeat.
    [failed] = _events(ran.history, EventType.EVENT_TYPE_WORKFLOW_TASK_FAILED)
    assert failed.workflow_task_failed_event_attributes.cause == (
        WorkflowTaskFailedCause.WORKFLOW_TASK_FAILED_CAUSE_STREAM_FAILURE
    )
    # The failed Workflow Task evicted the run, which cancelled the pending call. The
    # retry sent append 1 again with its original `sequence`, and then append 2.
    assert writing.cancelled.is_set()
    page = await client.get_stream(StreamRef[int](id="configs")).read_page()
    assert [record.body for record in page.records] == [1, 2]


def _hand_offs(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Return a list that records the number of commands in each hand-off to Core."""
    handed: list[int] = []
    submit = temporalio.bridge.worker.Worker.submit_stream_commands

    def counting(self: Any, run_id: str, commands: Sequence[Any]) -> None:
        handed.append(len(commands))
        submit(self, run_id, commands)

    monkeypatch.setattr(
        temporalio.bridge.worker.Worker, "submit_stream_commands", counting
    )
    return handed


@workflow.defn
class _LongAppendWorkflow:
    @workflow.run
    async def run(self, stream_id: str, appends: int) -> None:
        stream = temporalio.streams.workflow.get_stream(StreamRef[int](id=stream_id))
        # Core gets the hand-offs before this Timer, which stays in the completion.
        timer = asyncio.ensure_future(workflow.sleep(timedelta(milliseconds=1)))
        await asyncio.sleep(0)
        for body in range(appends):
            stream.append(body)
        await stream.flush()
        await timer


async def test_a_long_series_of_appends_goes_to_core_in_hand_offs_and_replays(
    client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    handed = _hand_offs(monkeypatch)
    client = stream_client(client, FaultStore())
    await client.create_stream(id="long", body_type=int)
    appends = 3 * _HAND_OFF_APPENDS + 5
    await run(client, RunOptions(_LongAppendWorkflow, ["long", appends], replay=True))
    assert handed == [_HAND_OFF_APPENDS] * 3
    page = await client.get_stream(StreamRef[int](id="long")).read_page(
        max_records=appends
    )
    assert [record.body for record in page.records] == list(range(appends))


class _FirstHandOffSlowCodec(PayloadCodec):
    """Codec that yields to the event loop many times for the body ``0``, so that the
    first hand-off takes longer to encode than the second."""

    async def encode(
        self, payloads: Sequence[temporalio.api.common.v1.Payload]
    ) -> list[temporalio.api.common.v1.Payload]:
        if any(payload.data == b"0" for payload in payloads):
            for _ in range(5000):
                await asyncio.sleep(0)
        return list(payloads)

    async def decode(
        self, payloads: Sequence[temporalio.api.common.v1.Payload]
    ) -> list[temporalio.api.common.v1.Payload]:
        return list(payloads)


async def test_a_slow_codec_keeps_the_hand_offs_in_order_before_the_completion(
    client: Client,
) -> None:
    config = client.config()
    config["data_converter"] = dataclasses.replace(
        DataConverter.default, payload_codec=_FirstHandOffSlowCodec()
    )
    client = stream_client(Client(**config), FaultStore())
    await client.create_stream(id="codec", body_type=int)
    appends = 2 * _HAND_OFF_APPENDS + 40
    await run(client, RunOptions(_LongAppendWorkflow, ["codec", appends], replay=True))
    page = await client.get_stream(StreamRef[int](id="codec")).read_page(
        max_records=appends
    )
    assert [record.body for record in page.records] == list(range(appends))


_unblock = threading.Event()


@workflow.defn(sandboxed=False)
class _LateHandOffWorkflow:
    @workflow.run
    async def run(self, stream_id: str) -> None:
        if _unblock.is_set():
            return
        try:
            # The thread receives the deadlock interrupt only after the wait, so
            # `finally` runs after the Workflow Task failed.
            _unblock.wait(30)
        finally:
            stream = temporalio.streams.workflow.get_stream(
                StreamRef[int](id=stream_id)
            )
            for body in range(_HAND_OFF_APPENDS):
                stream.append(body)


async def test_a_hand_off_after_a_deadlock_never_reaches_core(
    client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    handed = _hand_offs(monkeypatch)
    complete = temporalio.bridge.worker.Worker.complete_workflow_activation

    async def unblocking(self: Any, completion: Any) -> None:
        await complete(self, completion)
        # Core has the failed Workflow Task, so a hand-off after this must not reach it.
        if "deadlock" in completion.failed.failure.message:
            _unblock.set()

    monkeypatch.setattr(
        temporalio.bridge.worker.Worker, "complete_workflow_activation", unblocking
    )
    client = stream_client(client, FaultStore())
    await client.create_stream(id="late", body_type=int)
    _unblock.clear()
    try:
        await run(client, RunOptions(_LateHandOffWorkflow, ["late"]))
    finally:
        # Free the Workflow thread if the test fails before the deadlock.
        _unblock.set()
    assert handed == []


class _FailingCodec(PayloadCodec):
    """Fails to encode the body ``0``."""

    async def encode(
        self, payloads: Sequence[temporalio.api.common.v1.Payload]
    ) -> list[temporalio.api.common.v1.Payload]:
        if any(payload.data == b"0" for payload in payloads):
            raise RuntimeError("The codec failed")
        return list(payloads)

    async def decode(
        self, payloads: Sequence[temporalio.api.common.v1.Payload]
    ) -> list[temporalio.api.common.v1.Payload]:
        return list(payloads)


_failed = threading.Event()


@workflow.defn(sandboxed=False)
class _FailingHandOffWorkflow:
    @workflow.run
    async def run(self, stream_id: str, appends: int, raises: bool) -> None:
        if _failed.is_set():
            return
        stream = temporalio.streams.workflow.get_stream(StreamRef[int](id=stream_id))
        for body in range(appends):
            stream.append(body)
        if raises:
            raise RuntimeError("The Workflow failed")


@pytest.mark.parametrize("raises", [True, False])
async def test_a_failed_hand_off_fails_the_workflow_task_and_keeps_an_earlier_failure(
    client: Client, monkeypatch: pytest.MonkeyPatch, raises: bool
) -> None:
    failures: list[str] = []
    complete = temporalio.bridge.worker.Worker.complete_workflow_activation

    async def capturing(self: Any, completion: Any) -> None:
        if completion.HasField("failed"):
            failures.append(completion.failed.failure.message)
        await complete(self, completion)
        # The next attempt of the Workflow Task succeeds.
        if failures:
            _failed.set()

    monkeypatch.setattr(
        temporalio.bridge.worker.Worker, "complete_workflow_activation", capturing
    )
    config = client.config()
    config["data_converter"] = dataclasses.replace(
        DataConverter.default, payload_codec=_FailingCodec()
    )
    client = stream_client(Client(**config), FaultStore())
    await client.create_stream(id="failed", body_type=int)
    _failed.clear()
    await run(
        client,
        RunOptions(_FailingHandOffWorkflow, ["failed", _HAND_OFF_APPENDS, raises]),
    )
    if raises:
        # The failure of the activation came first, so it stays.
        assert failures == ["The Workflow failed"]
    else:
        assert failures == ["Failed handing Stream commands to Core: The codec failed"]


async def test_local_activity_producers_survive_timer_retries_and_worker_restart(
    client: Client,
) -> None:
    store, writing = FaultStore(), Hold()
    client = stream_client(client, store)
    stream = await client.create_stream(id="local producers", body_type=str)
    store.faults["append_records"].append(writing)
    async with new_worker(
        client,
        _LocalProducerWorkflow,
        activities=[_write_local_attempt],
        identity="before restart",
        graceful_shutdown_timeout=timedelta(seconds=10),
    ) as first:
        queue = first.task_queue
        handle = await client.start_workflow(
            _LocalProducerWorkflow.run,
            args=[stream.stream_ref.id],
            id=queue,
            task_queue=queue,
        )
        await writing.started.wait()
        writing.release()
    async with new_worker(
        client,
        _LocalProducerWorkflow,
        activities=[_write_local_attempt],
        task_queue=queue,
        identity="after restart",
    ):
        await handle.result()
    history = await handle.fetch_history()
    await Replayer(workflows=[_LocalProducerWorkflow]).replay_workflow(history)
    assert len(_events(history, EventType.EVENT_TYPE_TIMER_STARTED)) == 1
    starts = _events(history, EventType.EVENT_TYPE_WORKFLOW_TASK_STARTED)
    workers = [
        event.workflow_task_started_event_attributes.identity for event in starts
    ]
    assert workers == ["before restart", "after restart"]
    before, after = starts[-2].event_id, starts[-1].event_id
    records = (await stream.read_page()).records
    first_id, retry_id, reused_id = [record.body for record in records]
    assert first_id == reused_id and first_id != retry_id
    producers = []
    for record in records:
        assert record.producer and isinstance(
            record.producer.kind, ProducerKindLocalActivity
        )
        producer = record.producer.kind.value
        assert producer.attempt and producer.attempt.task
        producers.append(
            (
                producer.seq,
                producer.activity_id,
                producer.attempt.task.started_event_id,
                producer.attempt.attempt,
            )
        )
    # The retry is a new schedule command, so the second Local Activity has seq 3.
    assert producers == [
        (1, first_id, before, 1),
        (1, first_id, after, 2),
        (3, first_id, after, 1),
    ]


@workflow.defn
class _WorkflowTaskProducerWorkflow:
    def __init__(self) -> None:
        self._go_on = False

    @workflow.signal
    def go_on(self) -> None:
        self._go_on = True

    @workflow.run
    async def run(self, stream_id: str) -> None:
        stream = temporalio.streams.workflow.get_stream(StreamRef[int](id=stream_id))
        stream.append(1)
        await workflow.wait_condition(lambda: self._go_on)
        stream.append(2)
        # A failed Workflow Task drops its pending appends, and the test reads Record 2
        # of both attempts.
        await stream.flush()
        await temporalio.streams.workflow.create_stream(
            id="after append", body_type=int
        )


async def test_workflow_task_retries_write_as_one_producer(client: Client) -> None:
    store, writing = FaultStore(), Hold()
    client = stream_client(client, store)
    stream = await client.create_stream(id="task producers", body_type=int)
    store.faults["append_records"].append(writing)
    # Fail the second Workflow Task after it writes, so its retry writes to the same
    # Stream.
    store.faults["create_stream"].append(raises(ConnectionError("down")))

    async def second_task(handle: Any, _worker: Any) -> None:
        # The first Workflow Task has started once its append reaches the Store, so
        # the Signal opens the second one.
        await asyncio.wait_for(writing.started.wait(), 10)
        await handle.signal(_WorkflowTaskProducerWorkflow.go_on)
        writing.release()

    options = RunOptions(
        _WorkflowTaskProducerWorkflow,
        [stream.stream_ref.id],
        replay=True,
        during=second_task,
    )
    ran = await run(client, options)
    assert ran.result is None
    [first, second] = _events(ran.history, EventType.EVENT_TYPE_WORKFLOW_TASK_COMPLETED)
    [failed] = _events(ran.history, EventType.EVENT_TYPE_WORKFLOW_TASK_FAILED)
    first_start = first.workflow_task_completed_event_attributes.started_event_id
    page = await stream.read_page()
    assert [record.body for record in page.records] == [1, 2, 2]
    ids = []
    for record in page.records:
        assert record.producer and isinstance(
            record.producer.kind, ProducerKindWorkflow
        )
        producer = record.producer.kind.value
        assert producer.attempt
        ids.append((producer.workflow_task_id, producer.attempt.started_event_id))
    assert ids == [
        (0, first_start),
        (first_start, failed.workflow_task_failed_event_attributes.started_event_id),
        (first_start, second.workflow_task_completed_event_attributes.started_event_id),
    ]


def _events(history: Any, event_type: EventType.ValueType) -> list[Any]:
    return [event for event in history.events if event.event_type == event_type]


class _ActivityTypes(Interceptor):
    """Collects the type of each Activity that its Worker runs."""

    def __init__(self) -> None:
        super().__init__()
        self.types: list[str] = []

    def intercept_activity(
        self, next: ActivityInboundInterceptor
    ) -> ActivityInboundInterceptor:
        self.types.append(activity.info().activity_type)
        return next


async def test_a_worker_with_only_workflows_creates_a_stream(client: Client) -> None:
    client = stream_client(client, FaultStore())
    interceptor = _ActivityTypes()
    pollers: list[Any] = []

    async def activity_pollers(handle: Any, worker: Worker) -> None:
        await handle.result()
        described = await client.workflow_service.describe_task_queue(
            DescribeTaskQueueRequest(
                namespace=client.namespace,
                task_queue=TaskQueue(name=worker.task_queue),
                task_queue_type=TaskQueueType.TASK_QUEUE_TYPE_ACTIVITY,
            )
        )
        pollers.extend(described.pollers)

    options = RunOptions(
        _CallsWorkflow,
        [[["create", "alone"], ["describe", "alone"]]],
        worker={"interceptors": [interceptor]},
        during=activity_pollers,
    )
    ran = await run(client, options)
    assert ran.result == [["memory", True], [""]]
    assert interceptor.types == ["__temporal_stream_store_call"] * 2
    assert not pollers


async def test_record_bodies_of_workflow_code_have_no_serialization_context(
    client: Client,
) -> None:
    calls: list[CodecCall] = []
    config = client.config()
    config["data_converter"] = dataclasses.replace(
        DataConverter.default, payload_codec=ContextCodec(calls)
    )
    client = stream_client(Client(**config), FaultStore())
    # A hand-off sends the first appends to Core, and the completion sends the last one.
    bodies = list(range(2 * _HAND_OFF_APPENDS + 2))
    appends = [["append", "bodies", bodies[at : at + 2]] for at in bodies[::2]]
    options = RunOptions(
        _CallsWorkflow, [[["create", "bodies"], *appends, ["flush", "bodies"]]]
    )
    ran = await run(client, options)
    assert ran.result[0] == ["memory", True]
    # Each body gets its own codec call with no context
    assert [call for call in calls if call[1] is None] == [("encode", None, 1)] * len(
        bodies
    )

    # The codec rejects a body that it encoded with another context
    stream = client.get_stream(StreamRef[int](id="bodies"))
    page = await stream.read_page(max_records=len(bodies))
    assert [record.body for record in page.records] == bodies


@workflow.defn
class _CreateMissingWorkflow:
    """Workflow that creates a missing Stream and flushes again, as in the README."""

    @workflow.run
    async def run(self, stream_id: str, bodies: list[int]) -> list[int]:
        stream = temporalio.streams.workflow.get_stream(StreamRef[int](id=stream_id))
        for body in bodies:
            stream.append(body)
        reasons: list[int] = []
        while True:
            try:
                await stream.flush()
                return reasons
            except StreamError as err:
                reasons.append(err.reason)
                if err.reason != StreamErrorReason.STREAM_ERROR_REASON_NOT_FOUND:
                    raise
                policy = StreamIdConflictPolicy.StreamIdConflictPolicyUseExisting
                await temporalio.streams.workflow.create_stream(
                    id=stream_id, body_type=int, id_conflict_policy=policy
                )


async def test_a_flush_after_the_create_of_a_missing_stream_writes_each_append_once(
    client: Client,
) -> None:
    client = stream_client(client, FaultStore())
    options = RunOptions(_CreateMissingWorkflow, ["missing", [1, 2, 3]], replay=True)
    ran = await run(client, options)
    assert ran.result == [StreamErrorReason.STREAM_ERROR_REASON_NOT_FOUND]
    page = await client.get_stream(StreamRef[int](id="missing")).read_page()
    assert [record.body for record in page.records] == [1, 2, 3]


@workflow.defn
class _RefusedWorkflow:
    @workflow.run
    async def run(self, stream_id: str, retry: bool) -> None:
        stream = temporalio.streams.workflow.get_stream(StreamRef[int](id=stream_id))
        stream.append(1)
        stream.append(2)
        try:
            await stream.flush()
        except StreamError as err:
            if retry:
                raise RuntimeError("retry the Workflow Task") from err
            raise


@pytest.mark.parametrize("retry", [False, True])
async def test_a_refusal_fails_the_workflow_or_only_its_workflow_task(
    client: Client, retry: bool
) -> None:
    store = FaultStore()
    client = stream_client(client, store)
    stream = await client.create_stream(id="refused", body_type=int)

    # Core can call again before the flush fails, so the Store refuses each call of the
    # first attempt of the Workflow Task.
    async def refuse(call: Callable[[], Awaitable[Any]]) -> Any:
        if store.requests[-1].producer.workflow.attempt.attempt > 1:
            return await call()
        store.faults["append_records"].append(refuse)
        unsupported = StreamErrorReason.STREAM_ERROR_REASON_UNSUPPORTED
        raise StreamError("Refused", reason=unsupported)

    store.faults["append_records"].append(refuse)
    ran = await run(client, RunOptions(_RefusedWorkflow, ["refused", retry]))
    failed_tasks = _events(ran.history, EventType.EVENT_TYPE_WORKFLOW_TASK_FAILED)
    page = await stream.read_page()
    bodies = [record.body for record in page.records]
    if retry:
        assert ran.result is None
        assert (len(failed_tasks), bodies) == (1, [1, 2])
    else:
        assert isinstance(ran.result, WorkflowFailureError)
        assert isinstance(ran.result.cause, ApplicationError)
        assert ran.result.cause.message == "Refused"
        assert (len(failed_tasks), bodies) == (0, [])


@pytest.mark.parametrize(
    "limits, bodies, message",
    [
        ({"max_batch_records": 1}, [1, 2], "The batch has 2 Records, more than 1"),
        ({"max_record_bytes": 1000}, [10**1000], "bytes, more than 1000"),
        ({"max_batch_bytes": 1500}, [10**800, 10**800], "bytes, more than 1500"),
    ],
)
async def test_an_append_over_the_limits_of_the_config_fails_its_workflow_task(
    client: Client, limits: dict[str, Any], bodies: list[int], message: str
) -> None:
    store = FaultStore()

    async def terminate_after_failure(handle: Any, _worker: Worker) -> None:
        await assert_task_fail_eventually(handle, message_contains=message)
        await handle.terminate()

    options = RunOptions(
        _CallsWorkflow, [[["append", "s", bodies]]], during=terminate_after_failure
    )
    ran = await run(stream_client(client, store, **limits), options)
    [failed, *_] = _events(ran.history, EventType.EVENT_TYPE_WORKFLOW_TASK_FAILED)
    assert failed.workflow_task_failed_event_attributes.cause == (
        WorkflowTaskFailedCause.WORKFLOW_TASK_FAILED_CAUSE_STREAM_FAILURE
    )
    assert not store.requests


async def test_workflow_code_gets_a_store_answer_that_breaks_the_contract_as_corrupt(
    client: Client,
) -> None:
    store = FaultStore()
    client = stream_client(client, store)
    store.faults["create_stream"].append(answers(CreateStreamResponse(created=False)))
    store.faults["describe_stream"].append(
        answers(DescribeStreamResponse(last_offset=bytes(1025)))
    )
    calls: list[list[Any]] = [["create", "s"], ["create", "s"], ["describe", "s"]]
    # The replay gets each error from History, and the Store has no fault left for it.
    ran = await run(client, RunOptions(_CallsWorkflow, [calls], replay=True))
    corrupt = StreamErrorReason.STREAM_ERROR_REASON_STORE_CORRUPT
    assert ran.result == [
        [
            "error",
            corrupt,
            "The Store returned an existing Stream without the UseExisting policy",
        ],
        ["memory", True],
        [
            "error",
            corrupt,
            "The last offset from the Store has 1025 bytes, more than 1024",
        ],
    ]
    assert not any(store.faults.values())


@activity.defn
async def _append_to(stream_id: str) -> None:
    stream = activity.client().get_stream(StreamRef[int](id=stream_id))
    stream.append(3)
    await stream.flush()


@workflow.defn
class _SwapWorkflow:
    def __init__(self) -> None:
        self._swapped = False

    @workflow.signal
    def swapped(self) -> None:
        self._swapped = True

    @workflow.run
    async def run(self, own: str, shared: str) -> str | None:
        created = await temporalio.streams.workflow.create_stream(id=own, body_type=int)
        await workflow.wait_condition(lambda: self._swapped)
        created.append(1)
        # Wait for the append, so that the Store receives it before the describe.
        await created.flush()
        await created.describe()
        stream = temporalio.streams.workflow.get_stream(StreamRef[int](id=shared))
        stream.append(2)
        # Without the flush, the next Workflow Task of the uncached run could replay and
        # send the append again, with the same `sequence`.
        await stream.flush()
        await workflow.execute_activity(
            _append_to, shared, start_to_close_timeout=timedelta(seconds=10)
        )
        return created.stream_ref.store


def _calls(store: FaultStore) -> list[tuple[str, str]]:
    """Return the request type and the Stream id of each call of a Store."""
    return [(type(r).__name__, r.stream_id) for r in store.requests]


# On a server with worker commands, a lone Worker polls in a loop after it gets a new
# client. So this test needs the local server, as `test_workflow_replace_worker_client`
# and `test_nexus_client_updates_when_worker_client_changes` do.
@pytest.mark.requires_local_server
async def test_workflow_code_keeps_the_stream_config_of_the_workers_first_client(
    client: Client,
) -> None:
    for cached in (True, False):
        with failure_note(f"cached {cached}"):
            first, other = FaultStore("first"), FaultStore("other")
            before, after = stream_client(client, first), stream_client(client, other)
            for each in (before, after):
                await each.create_stream(id="shared", body_type=int)
            created = asyncio.Event()
            first.faults["create_stream"].append(sets(created))

            async def swap(handle: Any, worker: Worker) -> None:
                await asyncio.wait_for(created.wait(), 10)
                worker.client = after
                await handle.signal(_SwapWorkflow.swapped)

            options = RunOptions(
                _SwapWorkflow,
                ["own", "shared"],
                activities=[_append_to],
                cached=cached,
                during=swap,
            )
            assert (await run(before, options)).result == "first"
            # After the swap, the calls of Workflow code still go to the Store of the
            # first client. The Activity calls through the Worker's new client.
            assert _calls(first) == [
                ("CreateStreamRequest", "shared"),
                ("CreateStreamRequest", "own"),
                ("AppendRecordsRequest", "own"),
                ("DescribeStreamRequest", "own"),
                ("AppendRecordsRequest", "shared"),
            ]
            assert _calls(other) == [
                ("CreateStreamRequest", "shared"),
                ("AppendRecordsRequest", "shared"),
            ]


@workflow.defn
class _AppendOnceWorkflow:
    @workflow.run
    async def run(self, stream_id: str) -> None:
        stream = temporalio.streams.workflow.get_stream(StreamRef[int](id=stream_id))
        stream.append(1)
        await stream.flush()


@workflow.defn
class _AppendFlushWorkflow:
    @workflow.run
    async def run(self, stream_id: str) -> str:
        stream = temporalio.streams.workflow.get_stream(StreamRef[int](id=stream_id))
        stream.append(1)
        stream.append(2, 3)
        flushed = await stream.flush()
        stream.append(4)
        # Core drops a pending append when the Workflow ends, and the test reads Record 4.
        await stream.flush()
        return (flushed.last_offset or b"").hex()


async def test_workflow_appends_and_a_flush_keep_call_order_and_replay(
    client: Client,
) -> None:
    store = FaultStore()
    client = stream_client(client, store)
    await client.create_stream(id="ordered", body_type=int)
    ran = await run(client, RunOptions(_AppendFlushWorkflow, ["ordered"]))
    calls = len(store.calls)
    replayer = Replayer(
        workflows=[_AppendFlushWorkflow], stream_config=client._config["stream_config"]
    )
    await replayer.replay_workflow(ran.history)
    # The replay takes the flush result from History and calls no Store.
    assert len(store.calls) == calls
    page = await client.get_stream(StreamRef[int](id="ordered")).read_page()
    assert [record.body for record in page.records] == [1, 2, 3, 4]
    # The flush returns the offset of the last append before it, not of the one after.
    assert ran.result == page.records[2].offset.hex()


async def test_a_replay_fails_when_the_selector_picks_another_store(
    client: Client,
) -> None:
    first, second = FaultStore("first"), FaultStore("second")
    for store in (first, second):
        await stream_client(client, store).create_stream(id="picked", body_type=int)
    options = RunOptions(_AppendOnceWorkflow, ["picked"])
    ran = await run(
        stream_client(client, first, second, store_selector=lambda _: first), options
    )
    assert ran.result is None
    for picked in (first, second):
        with failure_note(f"replay picks {picked.name()}"):

            def select(_: Any) -> FaultStore:
                return picked

            config = temporalio.streams.StreamConfig(
                [first, second], store_selector=select
            )
            replay = Replayer(workflows=[_AppendOnceWorkflow], stream_config=config)
            if picked is first:
                await replay.replay_workflow(ran.history)
                continue
            # SDK Core compares the Store of a replayed flush with History.
            with pytest.raises(workflow.NondeterminismError, match="Store `first`"):
                await replay.replay_workflow(ran.history)


@workflow.defn
class _ChainWorkflow:
    @workflow.run
    async def run(self, stream_id: str, runs: int) -> bool | None:
        stream = await temporalio.streams.workflow.create_stream(id=stream_id)
        if runs > 1:
            workflow.continue_as_new(args=[stream_id, runs - 1])
        return stream.created


async def test_a_create_in_a_later_run_of_the_chain_is_the_same_create(
    client: Client,
) -> None:
    store = FaultStore()
    # Losing the first create response in each run forces a Workflow Task
    # retry after the Store has already created the Stream.
    faults = [loses_answer(), lambda call: call(), loses_answer()]
    store.faults["create_stream"].extend(faults)
    ran = await run(
        stream_client(client, store), RunOptions(_ChainWorkflow, ["chain", 2])
    )
    # The Store should recognize all four calls across both runs as one create.
    assert ran.result is True
    creates = [i for r, i in store.calls if isinstance(r, CreateStreamRequest)]
    assert len(creates) == 4 and len(set(creates)) == 1
