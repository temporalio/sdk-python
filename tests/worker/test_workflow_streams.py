"""Tests of the Stream calls of one Workflow instance, with no server."""

import asyncio
import dataclasses
import random
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from google.protobuf.message import Message

import temporalio.api.common.v1
import temporalio.bridge.worker
import temporalio.common
import temporalio.converter
import temporalio.streams
import temporalio.streams.workflow
import temporalio.worker
from temporalio import workflow
from temporalio.api.common.v1 import ActivityType
from temporalio.api.enums.v1 import RetryState, StreamErrorReason, TimeoutType
from temporalio.api.failure.v1 import (
    ActivityFailureInfo,
    ApplicationFailureInfo,
    Failure,
    TimeoutFailureInfo,
)
from temporalio.api.sdk.v1 import CreateStreamResponse, StreamRef
from temporalio.api.sdk.v1.external_storage_pb2 import ExternalStorageReference
from temporalio.api.streamservice.v1 import DescribeStreamResponse
from temporalio.bridge.proto.activity_result import (
    ActivityResolution,
)
from temporalio.bridge.proto.activity_result import Success as ActivitySuccess
from temporalio.bridge.proto.workflow_activation import (
    CancelWorkflow,
    FireTimer,
    InitializeWorkflow,
    RemoveFromCache,
    ResolveActivity,
    StreamFlushed,
    WorkflowActivation,
    WorkflowActivationJob,
)
from temporalio.bridge.proto.workflow_commands import (
    AppendToStream,
    CompleteWorkflowExecution,
    RequestCancelLocalActivity,
    WorkflowCommand,
)
from temporalio.bridge.proto.workflow_completion import (
    Success,
    WorkflowActivationCompletion,
)
from temporalio.converter import (
    ExternalStorage,
    WorkflowSerializationContext,
)
from temporalio.converter._data_converter import _has_reference_marker
from temporalio.exceptions import ApplicationError
from temporalio.nexus.system.stream_service import StreamRef as ModelRef
from temporalio.nexus.system.stream_service.models import (
    CreateStreamRequest,
    CreateStreamResult,
    DescribeStreamRequest,
    StreamIdConflictPolicy,
)
from temporalio.streams import StreamError
from temporalio.testing import MemoryStreamStore
from temporalio.worker._workflow import _CommandAwareDataConverter
from temporalio.worker._workflow_instance import (
    _WorkflowInstanceImpl,
)
from temporalio.worker._workflow_streams import _HAND_OFF_APPENDS, _HAND_OFF_BYTES
from tests.helpers.streams import (
    CodecCall,
    ContextCodec,
    failure_note,
    wrapped,
)
from tests.test_extstore import InMemoryTestDriver


@workflow.defn
class _StreamWorkflow:
    @workflow.run
    async def run(self) -> None:
        pass


def _new_instance(
    workflow_class: type,
    stream_config: temporalio.streams.StreamConfig | None = None,
    interceptor_classes: Sequence[
        type[temporalio.worker.WorkflowInboundInterceptor]
    ] = (),
    failure_exception_types: Sequence[type[BaseException]] = (),
    submit_stream_commands: Callable[[Sequence[WorkflowCommand]], None] | None = None,
) -> _WorkflowInstanceImpl:
    defn = workflow._Definition.must_from_class(workflow_class)
    start_time = datetime(2026, 1, 1, tzinfo=timezone.utc)
    instance = temporalio.worker.UnsandboxedWorkflowRunner().create_instance(
        temporalio.worker.WorkflowInstanceDetails(
            payload_converter_factory=temporalio.converter.DataConverter.default._new_payload_converter,
            failure_converter_class=temporalio.converter.DefaultFailureConverter,
            interceptor_classes=interceptor_classes,
            defn=defn,
            info=workflow.Info(
                attempt=1,
                continued_run_id=None,
                cron_schedule=None,
                execution_timeout=None,
                first_execution_run_id="first-run",
                headers={},
                namespace="ns",
                original_execution_run_id="run",
                parent=None,
                root=None,
                priority=temporalio.common.Priority(),
                raw_memo={},
                retry_policy=None,
                run_id="run",
                run_timeout=None,
                search_attributes={},
                start_time=start_time,
                task_queue="tq",
                task_timeout=timedelta(seconds=10),
                typed_search_attributes=temporalio.common.TypedSearchAttributes.empty,
                workflow_id="wf",
                workflow_start_time=start_time,
                workflow_type=defn.name or "",
            ),
            randomness_seed=1,
            extern_functions={},
            disable_eager_activity_execution=False,
            worker_level_failure_exception_types=failure_exception_types,
            patch_activation_callback=None,
            last_completion_result=temporalio.api.common.v1.Payloads(),
            last_failure=None,
            stream_config=stream_config,
            submit_stream_commands=submit_stream_commands,
        )
    )
    assert isinstance(instance, _WorkflowInstanceImpl)
    return instance


async def _activate(
    instance: _WorkflowInstanceImpl,
    *jobs: WorkflowActivationJob,
    replaying: bool = False,
) -> WorkflowActivationCompletion:
    # A Worker runs an activation in another thread too, so that the tasks of the
    # Workflow don't run inside the task of the caller.
    activation = WorkflowActivation(run_id="run", jobs=jobs, is_replaying=replaying)
    return await asyncio.to_thread(instance.activate, activation)


async def test_stream_payloads_take_the_codec_with_no_context_and_no_storage() -> None:
    calls: list[CodecCall] = []
    driver = InMemoryTestDriver()
    converter = dataclasses.replace(
        temporalio.converter.DataConverter.default,
        payload_codec=ContextCodec(calls),
        external_storage=ExternalStorage(drivers=[driver], payload_size_threshold=0),
    )
    context = WorkflowSerializationContext(namespace="ns", workflow_id="wf")
    command_aware = _CommandAwareDataConverter.create(
        instance=_new_instance(_StreamWorkflow),
        context_free_dc=converter,
        workflow_context_dc=converter.with_context(context),
        workflow_context=context,
    )
    to_payload = temporalio.converter.PayloadConverter.default.to_payload
    reference = to_payload(ExternalStorageReference(driver_name=driver.name()))
    bodies = [to_payload("plain"), reference]
    result = to_payload("result")

    completion = WorkflowActivationCompletion(
        successful=Success(
            commands=[
                WorkflowCommand(
                    append_to_stream=AppendToStream(
                        seq=1, stream=StreamRef(id="s", store="memory"), bodies=bodies
                    )
                ),
                WorkflowCommand(
                    complete_workflow_execution=CompleteWorkflowExecution(result=result)
                ),
            ]
        )
    )
    await temporalio.bridge.worker.encode_completion(
        completion,
        command_aware,
        encode_headers=True,
        storage_concurrency_limit=1,
        context_free_data_converter=converter,
        namespace="ns",
    )
    append, complete = completion.successful.commands
    assert list(append.append_to_stream.bodies) == [wrapped(body) for body in bodies]
    stored = complete.complete_workflow_execution.result
    assert _has_reference_marker(stored)
    assert driver._store_calls == 1
    # The codec takes the result, the two bodies, and then the reference to the result.
    assert calls == [
        ("encode", context, 1),
        *[("encode", None, 1)] * 2,
        ("encode", context, 1),
    ]

    activation = WorkflowActivation(
        jobs=[
            WorkflowActivationJob(
                resolve_activity=ResolveActivity(
                    seq=1,
                    result=ActivityResolution(completed=ActivitySuccess(result=stored)),
                )
            ),
        ]
    )
    calls.clear()
    await temporalio.bridge.worker.decode_activation(
        activation, command_aware, decode_headers=True, storage_concurrency_limit=1
    )
    [activity] = activation.jobs
    assert activity.resolve_activity.result.completed.result == result
    assert driver._retrieve_calls == 1
    assert calls == [("decode", context, 1)] * 2


_REFUSALS = [
    StreamErrorReason.STREAM_ERROR_REASON_NOT_FOUND,
    StreamErrorReason.STREAM_ERROR_REASON_ALREADY_EXISTS,
    StreamErrorReason.STREAM_ERROR_REASON_EXPIRED,
    StreamErrorReason.STREAM_ERROR_REASON_FENCED,
]
_UNAVAILABLE = StreamErrorReason.STREAM_ERROR_REASON_STORE_UNAVAILABLE
_STORE_CALL = "__temporal_stream_store_call"


@dataclass
class _Call:
    operation: str
    stream: str
    store: str | None = None
    bodies: Sequence[int] = ()
    cancel: bool = False
    refusal: StreamErrorReason.ValueType | None = None
    timeout: bool = False
    unserved: bool = False
    outcome: Any = None


class _Script:
    phases: list[list[_Call]] = []
    intercepted: list[tuple[str, Any]] = []
    local_activities: list[str] = []


@workflow.defn
class _ScriptWorkflow:
    @workflow.run
    async def run(self) -> None:
        streams: dict[str, Any] = {}
        for phase in _Script.phases:
            tasks = [asyncio.ensure_future(self._call(streams, call)) for call in phase]
            # Each task makes its call in its first step.
            await asyncio.sleep(0)
            for call, task in zip(phase, tasks):
                if call.cancel:
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _call(self, streams: dict[str, Any], call: _Call) -> None:
        try:
            if call.operation == "create":
                stream = await temporalio.streams.workflow.create_stream(
                    id=call.stream, store=call.store, body_type=int
                )
                streams[call.stream] = stream
                call.outcome = (stream.stream_ref.store, stream.created)
                return
            stream = streams.get(call.stream) or temporalio.streams.workflow.get_stream(
                ModelRef[int](id=call.stream, store=call.store)
            )
            if call.operation == "append":
                stream.append(*call.bodies)
            elif call.operation == "flush":
                call.outcome = (await stream.flush()).last_offset
            else:
                described = await stream.describe()
                call.outcome = described.last_offset
        except StreamError as err:
            call.outcome = err.reason
        except asyncio.CancelledError:
            call.outcome = "cancelled"
            raise


class _RecordingInbound(temporalio.worker.WorkflowInboundInterceptor):
    def init(self, outbound: temporalio.worker.WorkflowOutboundInterceptor) -> None:
        super().init(_RecordingOutbound(outbound))


class _RecordingOutbound(temporalio.worker.WorkflowOutboundInterceptor):
    def start_local_activity(
        self, input: temporalio.worker.StartLocalActivityInput
    ) -> workflow.ActivityHandle[Any]:
        _Script.local_activities.append(input.activity)
        return super().start_local_activity(input)

    async def start_create_stream(self, request: Any, output_type: Any = None) -> Any:
        _Script.intercepted.append(("create", request))
        return await super().start_create_stream(request, output_type)

    def start_append_records(self, request: Any) -> None:
        _Script.intercepted.append(("append", request))
        super().start_append_records(request)

    async def start_flush_stream(self, request: Any) -> Any:
        _Script.intercepted.append(("flush", request))
        return await super().start_flush_stream(request)

    async def start_read_records(self, request: Any, output_type: Any = None) -> Any:
        _Script.intercepted.append(("read", request))
        return await super().start_read_records(request, output_type)

    async def start_describe_stream(self, request: Any) -> Any:
        _Script.intercepted.append(("describe", request))
        return await super().start_describe_stream(request)


def _resolve_call(
    call: _Call, seq: int, *, created: bool = True
) -> WorkflowActivationJob:
    converter = temporalio.converter.DefaultPayloadConverter()
    job = WorkflowActivationJob()
    if call.operation == "flush":
        job.resolve_stream_flush.seq = seq
        if call.refusal is not None:
            job.resolve_stream_flush.failed.reason = call.refusal
            job.resolve_stream_flush.failed.message = "The Store refused the call"
        else:
            job.resolve_stream_flush.flushed.CopyFrom(
                StreamFlushed(last_offset=b"last%d" % seq)
            )
        return job

    job.resolve_activity.seq = seq
    job.resolve_activity.is_local = True
    result = job.resolve_activity.result
    if call.cancel:
        result.cancelled.failure.canceled_failure_info.SetInParent()
    elif call.refusal is not None:
        temporalio.converter.DefaultFailureConverter().to_failure(
            StreamError("The Store refused the call", reason=call.refusal),
            converter,
            result.failed.failure,
        )
    elif call.unserved:
        result.failed.failure.CopyFrom(
            Failure(
                message="No Stream Store",
                application_failure_info=ApplicationFailureInfo(type="ValueError"),
            )
        )
    elif call.timeout:
        result.failed.failure.CopyFrom(
            Failure(
                message="Local Activity timed out",
                cause=Failure(
                    timeout_failure_info=TimeoutFailureInfo(
                        timeout_type=TimeoutType.TIMEOUT_TYPE_SCHEDULE_TO_CLOSE
                    )
                ),
                activity_failure_info=ActivityFailureInfo(
                    activity_type=ActivityType(name=_STORE_CALL),
                    retry_state=RetryState.RETRY_STATE_CANCEL_REQUESTED,
                ),
            )
        )
    else:
        answer: Message = (
            CreateStreamResponse(
                stream_ref=StreamRef(id=call.stream, store="b"), created=created
            )
            if call.operation == "create"
            else DescribeStreamResponse(last_offset=b"last%d" % seq)
        )
        result.completed.result.CopyFrom(
            converter.to_payload(answer.SerializeToString())
        )
    return job


@workflow.defn
class _ReuseStreamWorkflow:
    @workflow.run
    async def run(self) -> bool | None:
        stream = await temporalio.streams.workflow.create_stream(
            id="s",
            store="b",
            id_conflict_policy=StreamIdConflictPolicy.StreamIdConflictPolicyUseExisting,
        )
        return stream.created


@pytest.mark.parametrize("intercepted", [False, True])
async def test_create_reports_an_existing_stream_as_not_created(
    intercepted: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def existing(_self: Any, request: Any, _output_type: Any = None) -> Any:
        return CreateStreamResult(stream_ref=request.new_stream_ref, created=False)

    if intercepted:
        monkeypatch.setattr(_RecordingOutbound, "start_create_stream", existing)
    for replaying in (False, True):
        instance = _new_instance(
            _ReuseStreamWorkflow,
            temporalio.streams.StreamConfig([MemoryStreamStore(name="b")]),
            [_RecordingInbound],
        )
        completion = await _activate(
            instance,
            WorkflowActivationJob(initialize_workflow=InitializeWorkflow()),
            replaying=replaying,
        )
        if not intercepted:
            [schedule] = completion.successful.commands
            completion = await _activate(
                instance,
                _resolve_call(
                    _Call("create", "s"),
                    schedule.schedule_local_activity.seq,
                    created=False,
                ),
                replaying=replaying,
            )
        [command] = completion.successful.commands
        assert command.HasField("complete_workflow_execution")
        payload = command.complete_workflow_execution.result
        assert (
            temporalio.converter.PayloadConverter.default.from_payload(payload) is False
        )


@workflow.defn
class _EmptyIdWorkflow:
    @workflow.run
    async def run(self) -> list[int]:
        reasons: list[int] = []
        try:
            await temporalio.streams.workflow.create_stream(id="", body_type=int)
        except StreamError as err:
            reasons.append(err.reason)
        try:
            await temporalio.streams.workflow.get_stream(
                ModelRef[int](id="")
            ).describe()
        except StreamError as err:
            reasons.append(err.reason)
        return reasons


async def test_a_create_or_describe_with_an_empty_id_adds_no_command() -> None:
    instance = _new_instance(
        _EmptyIdWorkflow, temporalio.streams.StreamConfig([MemoryStreamStore()])
    )
    completion = await _activate(
        instance, WorkflowActivationJob(initialize_workflow=InitializeWorkflow())
    )
    [command] = completion.successful.commands
    payload = command.complete_workflow_execution.result
    invalid = StreamErrorReason.STREAM_ERROR_REASON_INVALID_ARGUMENT
    assert temporalio.converter.PayloadConverter.default.from_payload(payload) == [
        invalid,
        invalid,
    ]


@pytest.mark.parametrize("replaying", [False, True])
async def test_stream_calls_keep_call_order_and_their_results_in_reverse_jobs(
    replaying: bool,
) -> None:
    a, b = MemoryStreamStore(name="a"), MemoryStreamStore(name="b")
    selects: list[temporalio.streams.StreamSelectContext] = []

    def selector(
        context: temporalio.streams.StreamSelectContext,
    ) -> temporalio.streams.StreamStore:
        selects.append(context)
        return a

    phases = [
        [
            _Call("create", "created"),
            _Call("append", "appended", "a", [1, 2]),
            _Call("flush", "appended", "a"),
            _Call("describe", "described", "a"),
        ],
        [
            _Call("append", "created", bodies=[3]),
            _Call("flush", "created"),
            _Call("create", "cancelled", cancel=True),
            _Call("flush", "cancelled-flush", "a", cancel=True),
            _Call("describe", "refused", "a", refusal=_REFUSALS[0]),
        ],
    ]
    _Script.phases, _Script.intercepted, _Script.local_activities = phases, [], []
    instance = _new_instance(
        _ScriptWorkflow,
        temporalio.streams.StreamConfig([a, b], store_selector=selector),
        [_RecordingInbound],
    )
    converter = temporalio.converter.DefaultPayloadConverter()
    model_converter = temporalio.converter.DataConverter.default.payload_converter
    jobs = [WorkflowActivationJob(initialize_workflow=InitializeWorkflow())]
    seqs = {"append": 0, "flush": 0, "activity": 0}
    for phase in phases:
        completion = await _activate(instance, *jobs, replaying=replaying)
        commands = completion.successful.commands
        jobs = []
        cancelled: list[int] = []
        # Each call adds its command in its first step, so the commands keep the
        # order of the calls.
        for call, command in zip(phase, commands[: len(phase)], strict=True):
            kind = (
                call.operation if call.operation in ("append", "flush") else "activity"
            )
            seqs[kind] += 1
            seq = seqs[kind]
            stream = StreamRef(
                id=call.stream, store="b" if call.stream == "created" else "a"
            )
            if kind == "append":
                assert command.append_to_stream.seq == seq
                assert command.append_to_stream.stream == stream
                assert converter.from_payloads(command.append_to_stream.bodies) == list(
                    call.bodies
                )
                # Core gives no job for an append.
                continue
            if kind == "flush":
                assert command.flush_stream.seq == seq
                assert command.flush_stream.stream == stream
            else:
                activity = command.schedule_local_activity
                assert activity.seq == seq and activity.activity_type == _STORE_CALL
                *arguments, raw, request_id = activity.arguments
                assert converter.from_payloads([*arguments, request_id]) == [
                    "CreateStream" if call.operation == "create" else "DescribeStream",
                    "a",
                    "first-run" if call.operation == "create" else None,
                ]
                # The Local Activity gets the model of the call, as in client code
                if call.operation == "create":
                    create = model_converter.from_payload(raw, CreateStreamRequest[Any])
                    assert create.new_stream_ref.id == call.stream
                else:
                    describe = model_converter.from_payload(
                        raw, DescribeStreamRequest[Any]
                    )
                    assert describe.stream_ref.id == call.stream
                if call.cancel:
                    cancelled.append(seq)
            jobs.append(_resolve_call(call, seq))
        assert list(commands[len(phase) :]) == [
            WorkflowCommand(
                request_cancel_local_activity=RequestCancelLocalActivity(seq=seq)
            )
            for seq in cancelled
        ]
        jobs.reverse()
    completion = await _activate(instance, *jobs, replaying=replaying)
    [command] = completion.successful.commands
    assert command.HasField("complete_workflow_execution")
    calls = [call for phase in phases for call in phase]
    assert [call.outcome for call in calls] == [
        ("b", True),
        None,
        b"last1",
        b"last2",
        None,
        b"last2",
        "cancelled",
        "cancelled",
        _REFUSALS[0],
    ]
    assert not instance._streams._flushes
    assert selects == [
        temporalio.streams.StreamSelectContext(id=id, namespace="ns")
        for id in ("created", "cancelled")
    ]
    assert [operation for operation, _ in _Script.intercepted] == [
        call.operation for call in calls
    ]
    assert _Script.local_activities == [_STORE_CALL] * 4
    for operation, request in _Script.intercepted:
        if operation == "create":
            assert request.new_stream_ref.store is None
    assert (
        await _activate(
            instance, WorkflowActivationJob(remove_from_cache=RemoveFromCache())
        )
    ).HasField("successful")


@pytest.mark.parametrize("replaying", [False, True])
async def test_a_refusal_that_reaches_a_cancelled_flush_fails_the_next_flush_of_its_stream(
    replaying: bool,
) -> None:
    # Core reports the appends of an outage again in the next flush, so the SDK keeps
    # no outage.
    outage = _Call("flush", "s", "a", cancel=True, refusal=_UNAVAILABLE)
    first = _Call("flush", "s", "a", cancel=True, refusal=_REFUSALS[0])
    second = _Call("flush", "s", "a", cancel=True, refusal=_REFUSALS[1])
    other = _Call("flush", "other", "a")
    refused = _Call("flush", "s", "a", refusal=_REFUSALS[2])
    last = _Call("flush", "s", "a")
    flushes = [outage, first, second, other, refused, last]
    _Script.phases = [
        [_Call("append", "s", "a", [1]), outage, first, second],
        flushes[3:],
    ]
    _Script.intercepted, _Script.local_activities = [], []
    instance = _new_instance(
        _ScriptWorkflow, temporalio.streams.StreamConfig([MemoryStreamStore(name="a")])
    )
    completion = await _activate(
        instance,
        WorkflowActivationJob(initialize_workflow=InitializeWorkflow()),
        replaying=replaying,
    )
    assert [
        command.flush_stream.seq
        for command in completion.successful.commands
        if command.HasField("flush_stream")
    ] == [1, 2, 3, 4, 5, 6]
    # Core answers in command order. As in Core, a flush reports the first refusal
    # that no flush reported, and the later ones count as reported with it.
    completion = await _activate(
        instance,
        *(_resolve_call(call, seq) for seq, call in enumerate(flushes, 1)),
        replaying=replaying,
    )
    [command] = completion.successful.commands
    assert command.HasField("complete_workflow_execution")
    assert [call.outcome for call in flushes] == [
        "cancelled",
        "cancelled",
        "cancelled",
        b"last4",
        _REFUSALS[0],
        b"last6",
    ]


@workflow.defn
class _ReadWorkflow:
    @workflow.run
    async def run(self) -> str:
        try:
            await temporalio.streams.workflow.get_stream(
                ModelRef[int](id="s")
            ).read_page()
        except TypeError as err:
            return str(err)
        return "read"


async def test_a_workflow_read_reaches_the_interceptors_and_raises_with_no_command() -> (
    None
):
    _Script.intercepted = []
    instance = _new_instance(
        _ReadWorkflow,
        temporalio.streams.StreamConfig([MemoryStreamStore(name="a")]),
        [_RecordingInbound],
    )
    completion = await _activate(
        instance, WorkflowActivationJob(initialize_workflow=InitializeWorkflow())
    )
    assert [operation for operation, _ in _Script.intercepted] == ["read"]
    [command] = completion.successful.commands
    assert temporalio.converter.PayloadConverter.default.from_payload(
        command.complete_workflow_execution.result
    ) == ("ReadRecordsRequest is not a Stream request of Workflow code")


@workflow.defn
class _EndAfterCancelledFlushWorkflow:
    @workflow.run
    async def run(self) -> None:
        stream = temporalio.streams.workflow.get_stream(ModelRef[int](id="s"))
        stream.append(1)
        flushing = asyncio.ensure_future(stream.flush())
        await asyncio.sleep(0)
        flushing.cancel()
        await workflow.sleep(1)


async def test_a_run_that_ends_while_a_refusal_waits_completes() -> None:
    instance = _new_instance(
        _EndAfterCancelledFlushWorkflow,
        temporalio.streams.StreamConfig([MemoryStreamStore(name="a")]),
    )
    await _activate(
        instance, WorkflowActivationJob(initialize_workflow=InitializeWorkflow())
    )
    completion = await _activate(
        instance,
        _resolve_call(_Call("flush", "s", refusal=_REFUSALS[0]), 1),
        WorkflowActivationJob(fire_timer=FireTimer(seq=1)),
    )
    # Only a flush reports a refusal, so the refusal fails no Workflow Task.
    [command] = completion.successful.commands
    assert command.HasField("complete_workflow_execution")


class _HandOff:
    phases: list[list[tuple[str, int]]] = []


@workflow.defn
class _HandOffWorkflow:
    @workflow.run
    async def run(self) -> None:
        stream = temporalio.streams.workflow.get_stream(ModelRef[bytes](id="s"))
        flushes: list[asyncio.Future[Any]] = []
        for phase in _HandOff.phases:
            for operation, size in phase:
                if operation == "append":
                    stream.append(bytes(size))
                elif operation == "memo":
                    workflow.upsert_memo({"size": size})
                else:
                    flushes.append(asyncio.ensure_future(stream.flush()))
                    # The flush adds its command in its first step.
                    await asyncio.sleep(0)
            await workflow.sleep(1)


@pytest.mark.parametrize("replaying", [False, True])
async def test_an_activation_hands_its_stream_commands_to_core_at_each_threshold(
    replaying: bool,
) -> None:
    to_payload = temporalio.converter.PayloadConverter.default.to_payload
    names = {
        "append": "append_to_stream",
        "flush": "flush_stream",
        "memo": "modify_workflow_properties",
    }
    for seed in range(20):
        with failure_note(f"seed {seed}"):
            rng = random.Random(seed)
            # Small bodies reach the threshold of appends first, and large ones the
            # threshold of bytes.
            largest = rng.choice([64, _HAND_OFF_BYTES // 16])
            _HandOff.phases = [
                [
                    rng.choice(
                        [("append", rng.randrange(largest))] * 6
                        + [("flush", 0), ("memo", i)]
                    )
                    for i in range(rng.randrange(3 * _HAND_OFF_APPENDS))
                ]
                for _ in range(2)
            ]
            handed: list[list[WorkflowCommand]] = []
            instance = _new_instance(
                _HandOffWorkflow,
                temporalio.streams.StreamConfig([MemoryStreamStore()]),
                submit_stream_commands=lambda commands: handed.append(list(commands)),
            )
            jobs = [WorkflowActivationJob(initialize_workflow=InitializeWorkflow())]
            for timer, phase in enumerate(_HandOff.phases, 1):
                completion = await _activate(instance, *jobs, replaying=replaying)
                jobs = [WorkflowActivationJob(fire_timer=FireTimer(seq=timer))]
                # Each activation counts from zero.
                steps: list[list[str]] = [[]]
                appends = size = 0
                for operation, body in phase:
                    steps[-1].append(names[operation])
                    if operation != "append" or replaying:
                        continue
                    appends += 1
                    size += to_payload(bytes(body)).ByteSize()
                    if appends >= _HAND_OFF_APPENDS or size >= _HAND_OFF_BYTES:
                        steps.append([])
                        appends = size = 0
                *handed_off, rest = steps
                memo = names["memo"]
                # Core gets each Stream command once, in call order, and the completion
                # keeps each other command.
                assert [
                    [str(command.WhichOneof("variant")) for command in commands]
                    for commands in handed
                ] == [[kind for kind in step if kind != memo] for step in handed_off]
                assert [
                    str(command.WhichOneof("variant"))
                    for command in completion.successful.commands
                ] == [
                    *(kind for step in handed_off for kind in step if kind == memo),
                    *rest,
                    "start_timer",
                ]
                handed.clear()


async def test_appends_that_reach_1_mib_exactly_hand_off_at_the_last_one() -> None:
    # A body of this size makes a Payload of 256 KiB.
    body = 262114
    payload = temporalio.converter.PayloadConverter.default.to_payload(bytes(body))
    assert payload.ByteSize() * 4 == _HAND_OFF_BYTES
    _HandOff.phases = [[("append", body)] * 4 + [("append", 0)]]
    handed: list[list[WorkflowCommand]] = []
    instance = _new_instance(
        _HandOffWorkflow,
        temporalio.streams.StreamConfig([MemoryStreamStore()]),
        submit_stream_commands=lambda commands: handed.append(list(commands)),
    )
    completion = await _activate(
        instance, WorkflowActivationJob(initialize_workflow=InitializeWorkflow())
    )
    assert [len(commands) for commands in handed] == [4]
    assert [
        command.WhichOneof("variant") for command in completion.successful.commands
    ] == ["append_to_stream", "start_timer"]


@workflow.defn
class _FlushAfterCancelWorkflow:
    @workflow.run
    async def run(self) -> list[Any]:
        stream = temporalio.streams.workflow.get_stream(ModelRef[int](id="s"))
        stream.append(1)
        outcomes: list[Any] = []
        try:
            outcomes.append((await stream.flush()).last_offset)
        except asyncio.CancelledError:
            outcomes.append("cancelled")
        try:
            outcomes.append((await stream.flush()).last_offset)
        except StreamError as err:
            outcomes.append(err.reason)
        return outcomes


@pytest.mark.parametrize("cancel_first", [False, True])
async def test_a_cancel_in_the_activation_of_a_refusal_leaves_it_to_the_next_flush(
    cancel_first: bool,
) -> None:
    instance = _new_instance(
        _FlushAfterCancelWorkflow,
        temporalio.streams.StreamConfig([MemoryStreamStore(name="a")]),
    )
    await _activate(
        instance, WorkflowActivationJob(initialize_workflow=InitializeWorkflow())
    )
    refused = _Call("flush", "s", refusal=_REFUSALS[0])
    cancel = WorkflowActivationJob(cancel_workflow=CancelWorkflow())
    # Python applies every job of an activation before the cancelled caller runs.
    jobs = [cancel, _resolve_call(refused, 1)]
    await _activate(instance, *(jobs if cancel_first else reversed(jobs)))
    completion = await _activate(instance, _resolve_call(_Call("flush", "s"), 2))
    [command] = completion.successful.commands
    payload = command.complete_workflow_execution.result
    assert temporalio.converter.PayloadConverter.default.from_payload(payload) == [
        "cancelled",
        _REFUSALS[0],
    ]


@workflow.defn
class _OneCallWorkflow:
    @workflow.run
    async def run(self) -> None:
        [[call]] = _Script.phases
        await _ScriptWorkflow()._call({}, call)


@pytest.mark.parametrize("replaying", [False, True])
@pytest.mark.parametrize("workflow_errors", [False, True])
@pytest.mark.parametrize(
    ("operation", "failure"),
    [
        (op, failure)
        for op in ("create", "describe")
        for failure in ("outage", "timeout", "unserved")
    ]
    + [
        (op, failure)
        for op in ("create", "append", "describe")
        for failure in ("selector", "selector failure", "no config")
    ],
)
async def test_a_call_that_no_store_served_fails_the_task_or_the_workflow_by_its_failure_types(
    operation: str, failure: str, workflow_errors: bool, replaying: bool
) -> None:
    store = MemoryStreamStore(name="a")

    def selector(
        _context: temporalio.streams.StreamSelectContext,
    ) -> temporalio.streams.StreamStore:
        if failure == "selector":
            raise LookupError("The selector has no Store for this Stream")
        # A Temporal failure of the selector fails the Workflow, as it does when
        # Workflow code raises it.
        if failure == "selector failure":
            raise ApplicationError("The selector has no Store for this Stream")
        return store

    call = _Call(
        operation,
        "s",
        bodies=[1],
        refusal=_UNAVAILABLE if failure == "outage" else None,
        timeout=failure == "timeout",
        unserved=failure == "unserved",
    )
    _Script.phases = [[call]]
    instance = _new_instance(
        _OneCallWorkflow,
        None
        if failure == "no config"
        else temporalio.streams.StreamConfig([store], store_selector=selector),
        failure_exception_types=[Exception] if workflow_errors else [],
    )
    completion = await _activate(
        instance,
        WorkflowActivationJob(initialize_workflow=InitializeWorkflow()),
        replaying=replaying,
    )
    if failure in ("outage", "timeout", "unserved"):
        assert len(completion.successful.commands) == 1
        completion = await _activate(
            instance, _resolve_call(call, 1), replaying=replaying
        )
    if workflow_errors or failure == "selector failure":
        [command] = completion.successful.commands
        raised = command.fail_workflow_execution.failure
    else:
        raised = completion.failed.failure
    if failure == "no config":
        assert raised.message.startswith("Worker or Replayer has no stream_config")
    elif failure.startswith("selector"):
        assert raised.message == "The selector has no Store for this Stream"
    else:
        name = "CreateStream" if operation == "create" else "DescribeStream"
        assert raised.message.startswith(
            f"The Stream Store 'a' didn't serve the {name} call: "
        )
    assert (
        await _activate(
            instance, WorkflowActivationJob(remove_from_cache=RemoveFromCache())
        )
    ).HasField("successful")
