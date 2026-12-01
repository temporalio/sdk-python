"""Tests of the Stream calls of one Workflow instance, with no server."""

import asyncio
import dataclasses
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from google.protobuf.message import Message

import temporalio.api.common.v1
import temporalio.bridge.worker
import temporalio.common
import temporalio.converter
import temporalio.converter._extstore
import temporalio.nexus.system
import temporalio.worker
from temporalio import workflow
from temporalio.api.common.v1 import ActivityType, Payload
from temporalio.api.enums.v1 import RetryState, StreamErrorReason, TimeoutType
from temporalio.api.failure.v1 import (
    ActivityFailureInfo,
    ApplicationFailureInfo,
    Failure,
    TimeoutFailureInfo,
)
from temporalio.api.sdk.v1 import (
    CreateStreamRequest,
    CreateStreamResponse,
    DescribeStreamRequest,
    StreamRef,
)
from temporalio.api.sdk.v1.external_storage_pb2 import ExternalStorageReference
from temporalio.api.stream.v1 import StreamRecord
from temporalio.api.streamservice.v1 import DescribeStreamResponse
from temporalio.bridge.proto.activity_result import (
    ActivityResolution,
)
from temporalio.bridge.proto.activity_result import Success as ActivitySuccess
from temporalio.bridge.proto.workflow_activation import (
    InitializeWorkflow,
    RemoveFromCache,
    ResolveActivity,
    ResolveStreamAppend,
    ResolveStreamRead,
    StreamAppended,
    StreamPage,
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
from temporalio.client import StreamConfig, StreamSelectContext, StreamStore
from temporalio.converter import (
    ExternalStorage,
    WorkflowSerializationContext,
)
from temporalio.exceptions import ApplicationError, StreamError
from temporalio.nexus.system.stream_service import StreamRef as ModelRef
from temporalio.nexus.system.stream_service.models import (
    CreateStreamResult,
    StreamIdConflictPolicy,
)
from temporalio.testing import MemoryStreamStore
from temporalio.worker._workflow import _CommandAwareDataConverter
from temporalio.worker._workflow_instance import (
    _WorkflowInstanceImpl,
)
from tests.helpers.streams import (
    CodecCall,
    ContextCodec,
    core_failure,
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
    stream_config: StreamConfig | None = None,
    interceptor_classes: Sequence[
        type[temporalio.worker.WorkflowInboundInterceptor]
    ] = (),
    failure_exception_types: Sequence[type[BaseException]] = (),
) -> _WorkflowInstanceImpl:
    defn = workflow._Definition.must_from_class(workflow_class)
    start_time = datetime(2026, 1, 1, tzinfo=timezone.utc)
    instance = temporalio.worker.UnsandboxedWorkflowRunner().create_instance(
        temporalio.worker.WorkflowInstanceDetails(
            payload_converter_factory=temporalio.converter.DefaultPayloadConverter,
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
            extern_functions={"__temporal_stream_config": lambda: stream_config},
            disable_eager_activity_execution=False,
            worker_level_failure_exception_types=failure_exception_types,
            patch_activation_callback=None,
            last_completion_result=temporalio.api.common.v1.Payloads(),
            last_failure=None,
        )
    )
    assert isinstance(instance, _WorkflowInstanceImpl)
    return instance


async def _activate(
    instance: _WorkflowInstanceImpl,
    *jobs: WorkflowActivationJob,
    replaying: bool = False,
    flags: Sequence[int] = (),
) -> WorkflowActivationCompletion:
    # A Worker runs an activation in another thread too, so that the tasks of the
    # Workflow don't run inside the task of the caller.
    activation = WorkflowActivation(
        run_id="run", jobs=jobs, is_replaying=replaying, available_internal_flags=flags
    )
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
        completion, command_aware, encode_headers=True, storage_concurrency_limit=1
    )
    append, complete = completion.successful.commands
    assert list(append.append_to_stream.bodies) == [wrapped(body) for body in bodies]
    stored = complete.complete_workflow_execution.result
    assert stored.metadata["messageType"] == reference.metadata["messageType"]
    assert driver._store_calls == 1
    assert calls == [("encode", None, 1)] * 2 + [("encode", context, 1)]

    # A writer with no codec can write a claim of a payload in this Worker's storage, and
    # a body that has the mark of a system Nexus envelope.
    claim = Payload()
    claim.CopyFrom(stored)
    claim.metadata[temporalio.converter._extstore._REFERENCE_MARKER_KEY] = b"true"
    envelope = to_payload("envelope")
    envelope.metadata[temporalio.nexus.system._SYSTEM_PAYLOAD_METADATA_KEY] = b"true"
    failure = Failure(
        message="A later attempt has written to the Stream",
        application_failure_info=ApplicationFailureInfo(
            type="stream_fenced",
            details=temporalio.api.common.v1.Payloads(payloads=[wrapped(result)]),
        ),
    )
    records = [*append.append_to_stream.bodies, claim, envelope]
    activation = WorkflowActivation(
        jobs=[
            WorkflowActivationJob(
                resolve_stream_read=ResolveStreamRead(
                    seq=1,
                    page=StreamPage(
                        records=[
                            StreamRecord(body=body, offset=bytes([at + 1]))
                            for at, body in enumerate(records)
                        ]
                    ),
                )
            ),
            WorkflowActivationJob(
                resolve_stream_read=ResolveStreamRead(seq=2, failed=failure)
            ),
            WorkflowActivationJob(
                resolve_stream_append=ResolveStreamAppend(seq=1, failed=failure)
            ),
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
    read, failed_read, appended, activity = activation.jobs
    assert [record.body for record in read.resolve_stream_read.page.records] == [
        *bodies,
        claim,
        envelope,
    ]
    assert failed_read.resolve_stream_read.failed == failure
    assert appended.resolve_stream_append.failed == failure
    assert activity.resolve_activity.result.completed.result == result
    assert driver._retrieve_calls == 1
    assert calls == [("decode", None, 1)] * 4 + [("decode", context, 1)]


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
    late_cancels = False
    intercepted: list[tuple[str, Any]] = []
    local_activities: list[str] = []


@workflow.defn
class _ScriptWorkflow:
    @workflow.run
    async def run(self) -> None:
        streams: dict[str, Any] = {}
        for phase in _Script.phases:
            tasks = [asyncio.ensure_future(self._call(streams, call)) for call in phase]
            # Each task makes its call in its first step, and the task of the call runs
            # one step later.
            await asyncio.sleep(0)
            if _Script.late_cancels:
                await asyncio.sleep(0)
            for call, task in zip(phase, tasks):
                if call.cancel:
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _call(self, streams: dict[str, Any], call: _Call) -> None:
        try:
            if call.operation == "create":
                stream = await workflow.create_stream(
                    id=call.stream, store=call.store, body_type=int
                )
                streams[call.stream] = stream
                call.outcome = (stream.ref.store, stream.created)
                return
            stream = streams.get(call.stream) or workflow.get_stream(
                ModelRef[int](id=call.stream, store=call.store)
            )
            if call.operation == "append":
                appended = await stream.append(*call.bodies)
                call.outcome = (appended.first_offset, appended.last_offset)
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

    async def start_append_records(self, request: Any) -> Any:
        _Script.intercepted.append(("append", request))
        return await super().start_append_records(request)

    async def start_describe_stream(self, request: Any) -> Any:
        _Script.intercepted.append(("describe", request))
        return await super().start_describe_stream(request)


def _resolve_call(
    call: _Call, seq: int, *, created: bool = True
) -> WorkflowActivationJob:
    converter = temporalio.converter.DefaultPayloadConverter()
    job = WorkflowActivationJob()
    if call.operation == "append":
        job.resolve_stream_append.seq = seq
        if call.refusal is not None:
            job.resolve_stream_append.failed.CopyFrom(core_failure(call.refusal))
        else:
            job.resolve_stream_append.appended.CopyFrom(
                StreamAppended(
                    first_offset=b"first%d" % seq, last_offset=b"last%d" % seq
                )
            )
        return job

    job.resolve_activity.seq = seq
    job.resolve_activity.is_local = True
    result = job.resolve_activity.result
    if call.cancel:
        result.cancelled.failure.canceled_failure_info.SetInParent()
    elif call.refusal is not None:
        result.failed.failure.CopyFrom(core_failure(call.refusal))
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
                ref=StreamRef(id=call.stream, store="b"), created=created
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
        stream = await workflow.create_stream(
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
        answer = asyncio.get_running_loop().create_future()
        answer.set_result(CreateStreamResult(ref=request.stream_ref, created=False))
        return answer

    if intercepted:
        monkeypatch.setattr(_RecordingOutbound, "start_create_stream", existing)
    for replaying in (False, True):
        instance = _new_instance(
            _ReuseStreamWorkflow,
            StreamConfig([MemoryStreamStore(name="b")]),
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


@pytest.mark.parametrize("replaying", [False, True])
@pytest.mark.parametrize("late_cancels", [False, True])
async def test_stream_calls_keep_their_results_when_jobs_arrive_in_reverse_order(
    replaying: bool, late_cancels: bool
) -> None:
    a, b = MemoryStreamStore(name="a"), MemoryStreamStore(name="b")
    selects: list[StreamSelectContext] = []

    def selector(context: StreamSelectContext) -> StreamStore:
        selects.append(context)
        return a

    phases = [
        [
            _Call("create", "created"),
            _Call("append", "appended", "a", [1, 2]),
            _Call("describe", "described", "a"),
        ],
        [
            _Call("append", "created", bodies=[3]),
            _Call("create", "cancelled", cancel=True),
            _Call("append", "cancelled-append", "a", [4], cancel=True),
            _Call("describe", "refused", "a", refusal=_REFUSALS[0]),
        ],
    ]
    _Script.phases, _Script.intercepted, _Script.local_activities = phases, [], []
    _Script.late_cancels = late_cancels
    instance = _new_instance(
        _ScriptWorkflow,
        StreamConfig([a, b], store_selector=selector),
        [_RecordingInbound],
    )
    converter = temporalio.converter.DefaultPayloadConverter()
    jobs = [WorkflowActivationJob(initialize_workflow=InitializeWorkflow())]
    seqs = {"append": 0, "activity": 0}
    for phase in phases:
        completion = await _activate(instance, *jobs, replaying=replaying)
        commands = completion.successful.commands
        jobs = []
        cancelled: list[int] = []
        for call, command in zip(phase, commands[: len(phase)], strict=True):
            kind = "append" if call.operation == "append" else "activity"
            seqs[kind] += 1
            seq = seqs[kind]
            if kind == "append":
                assert command.append_to_stream.seq == seq
                assert command.append_to_stream.stream == StreamRef(
                    id=call.stream, store="b" if call.stream == "created" else "a"
                )
                assert converter.from_payloads(command.append_to_stream.bodies) == list(
                    call.bodies
                )
            else:
                activity = command.schedule_local_activity
                assert activity.seq == seq and activity.activity_type == _STORE_CALL
                operation, store, raw, request_id = converter.from_payloads(
                    activity.arguments
                )
                assert operation == (
                    "CreateStream" if call.operation == "create" else "DescribeStream"
                )
                assert store == "a"
                assert request_id == (
                    "first-run" if call.operation == "create" else None
                )
                if call.operation == "create":
                    assert CreateStreamRequest.FromString(raw).stream_ref == StreamRef(
                        id=call.stream
                    )
                else:
                    assert DescribeStreamRequest.FromString(raw).ref == StreamRef(
                        id=call.stream, store="a"
                    )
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
        (b"first1", b"last1"),
        b"last2",
        (b"first2", b"last2"),
        "cancelled",
        "cancelled",
        _REFUSALS[0],
    ]
    assert not instance._streams._appends
    assert selects == [
        StreamSelectContext(id=id, namespace="ns") for id in ("created", "cancelled")
    ]
    assert [operation for operation, _ in _Script.intercepted] == [
        call.operation for call in calls
    ]
    assert _Script.local_activities == [_STORE_CALL] * 4
    for operation, request in _Script.intercepted:
        if operation == "create":
            assert request.stream_ref.store is None
    assert (
        await _activate(
            instance, WorkflowActivationJob(remove_from_cache=RemoveFromCache())
        )
    ).HasField("successful")


@pytest.mark.parametrize("replaying", [False, True])
@pytest.mark.parametrize(
    ("operation", "failure"),
    [
        (op, failure)
        for op in ("create", "describe")
        for failure in ("outage", "timeout", "unserved")
    ]
    + [(op, "selector") for op in ("create", "append", "describe")],
)
async def test_store_failures_fail_the_task_even_when_workflow_errors_are_enabled(
    operation: str, failure: str, replaying: bool
) -> None:
    store = MemoryStreamStore(name="a")

    def selector(_context: StreamSelectContext) -> StreamStore:
        if failure == "selector":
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
    _Script.phases, _Script.late_cancels = [[call]], False
    instance = _new_instance(
        _ScriptWorkflow,
        StreamConfig([store], store_selector=selector),
        failure_exception_types=[Exception],
    )
    completion = await _activate(
        instance,
        WorkflowActivationJob(initialize_workflow=InitializeWorkflow()),
        replaying=replaying,
    )
    if failure != "selector":
        assert len(completion.successful.commands) == 1
        completion = await _activate(
            instance, _resolve_call(call, 1), replaying=replaying
        )
    assert completion.HasField("failed")
    assert (
        await _activate(
            instance, WorkflowActivationJob(remove_from_cache=RemoveFromCache())
        )
    ).HasField("successful")
