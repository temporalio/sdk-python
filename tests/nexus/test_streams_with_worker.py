"""Tests of Streams with a Worker on the test server."""

import asyncio
import dataclasses
from collections.abc import Sequence
from datetime import timedelta
from typing import Any

import pytest

import temporalio.streams
import temporalio.streams.workflow
from temporalio import activity, workflow
from temporalio.api.enums.v1 import EventType, StreamErrorReason, TaskQueueType
from temporalio.api.streamservice.v1 import (
    AppendRecordsRequest,
    CreateStreamRequest,
    CreateStreamResponse,
    DescribeStreamResponse,
    ReadRecordsRequest,
)
from temporalio.api.taskqueue.v1 import TaskQueue
from temporalio.api.workflowservice.v1 import DescribeTaskQueueRequest
from temporalio.client import Client
from temporalio.common import RetryPolicy
from temporalio.converter import DataConverter
from temporalio.exceptions import ApplicationError
from temporalio.nexus.system.stream_service import (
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
from tests.helpers import new_worker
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
    """Make each generated Stream call in turn and return what each one gave.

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


async def test_the_workflow_store_configs_of_the_config_reach_core(
    client: Client,
) -> None:
    store, writing = FaultStore(), Hold()
    slow = temporalio.streams.WorkflowStreamStoreConfig(
        try_deadline=timedelta(minutes=1)
    )
    quick = temporalio.streams.WorkflowStreamStoreConfig(
        retry_initial_interval=timedelta(milliseconds=50),
        retry_max_interval=timedelta(milliseconds=50),
        try_deadline=timedelta(milliseconds=200),
    )
    client = stream_client(
        client,
        store,
        default_workflow_store_config=slow,
        workflow_store_configs={store.name(): quick},
    )
    calls: list[list[Any]] = [
        ["create", "configs", 0],
        ["append", "configs", [1]],
        ["flush", "configs"],
    ]
    store.faults["append_records"].append(writing)
    # Under the default's try deadline of 1 minute, Core would resend the held append
    # only after this timeout. So the entry of the Store must win.
    async with asyncio.timeout(20):
        ran = await run(client, RunOptions(_CallsWorkflow, [calls]))
    assert writing.cancelled.is_set()
    appends = [
        request_id
        for request, request_id in store.calls
        if isinstance(request, AppendRecordsRequest)
    ]
    # The resend keeps the request id of the try that the deadline cut off.
    assert len(appends) == 2 and appends[0] == appends[1]
    assert ran.result == [["memory", True], ["0000000000000001"]]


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
        await temporalio.streams.workflow.create_stream(
            id="after append", body_type=int
        )


async def test_workflow_task_retries_write_as_one_producer(client: Client) -> None:
    store, writing = FaultStore(), Hold()
    client = stream_client(client, store)
    stream = await client.create_stream(id="task producers", body_type=int)
    store.faults["append_records"].append(writing)
    # Fail the second task after it writes, so its retry writes to the same Stream.
    store.faults["create_stream"].append(raises(ConnectionError("down")))

    async def second_task(handle: Any, _worker: Any) -> None:
        # The first task has started once its append reaches the Store, so the Signal
        # opens the second task.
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
    """Logs the type of each Activity that its Worker runs."""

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
    options = RunOptions(
        _CallsWorkflow, [[["create", "bodies"], ["append", "bodies", [1, 2]]]]
    )
    ran = await run(client, options)
    assert ran.result[0] == ["memory", True]
    # Each body gets its own codec call with no context
    assert [call for call in calls if call[1] is None] == [("encode", None, 1)] * 2

    # The codec refuses a body that it encoded with another context
    page = await client.get_stream(StreamRef[int](id="bodies")).read_page()
    assert [record.body for record in page.records] == [1, 2]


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
        # The flush orders the append before the describe in the calls of the Store.
        await created.flush()
        await created.describe()
        stream = temporalio.streams.workflow.get_stream(StreamRef[int](id=shared))
        stream.append(2)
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
    # The replay takes the flush answer from History and calls no Store.
    assert len(store.calls) == calls
    page = await client.get_stream(StreamRef[int](id="ordered")).read_page()
    assert [record.body for record in page.records] == [1, 2, 3, 4]
    # The flush answers for the appends before it, not for the later one.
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
    # The Store loses the answer of the first create of each run, so the Workflow Task
    # fails after its create ran, and its next attempt makes the create again.
    faults = [loses_answer(), lambda call: call(), loses_answer()]
    store.faults["create_stream"].extend(faults)
    ran = await run(
        stream_client(client, store), RunOptions(_ChainWorkflow, ["chain", 2])
    )
    # Each run makes its create twice, and the Store takes all four for one create.
    assert ran.result is True
    creates = [i for r, i in store.calls if isinstance(r, CreateStreamRequest)]
    assert len(creates) == 4 and len(set(creates)) == 1
