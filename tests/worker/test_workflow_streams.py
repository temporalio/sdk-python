"""Tests of the Stream calls of one Workflow instance, with no server."""

import asyncio
import collections
import dataclasses
import gc
import random
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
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
from temporalio._workflow_context import _WorkflowLogicFlag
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
from temporalio.api.stream.v1 import StreamErrorDetails, StreamRecord
from temporalio.api.streamservice.v1 import DescribeStreamResponse
from temporalio.bridge.proto.activity_result import (
    ActivityResolution,
)
from temporalio.bridge.proto.activity_result import Success as ActivitySuccess
from temporalio.bridge.proto.workflow_activation import (
    FireTimer,
    InitializeWorkflow,
    RemoveFromCache,
    ResolveActivity,
    ResolveStreamRead,
    StreamFlushed,
    StreamRecords,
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
    data_converter: temporalio.converter.DataConverter = temporalio.converter.DataConverter.default,
) -> _WorkflowInstanceImpl:
    defn = workflow._Definition.must_from_class(workflow_class)
    start_time = datetime(2026, 1, 1, tzinfo=timezone.utc)
    instance = temporalio.worker.UnsandboxedWorkflowRunner().create_instance(
        temporalio.worker.WorkflowInstanceDetails(
            payload_converter_factory=data_converter._new_payload_converter,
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
    # As on a Worker, run the activation on a separate thread to keep
    # Workflow tasks outside the caller's task.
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
            WorkflowActivationJob(
                resolve_stream_read=ResolveStreamRead(
                    seq=1,
                    records=StreamRecords(
                        records=[StreamRecord(body=wrapped(body)) for body in bodies]
                    ),
                )
            ),
        ]
    )
    calls.clear()
    await temporalio.bridge.worker.decode_activation(
        activation,
        command_aware,
        decode_headers=True,
        storage_concurrency_limit=1,
        context_free_data_converter=converter,
    )
    activity, read = activation.jobs
    records = read.resolve_stream_read.records.records
    assert [record.body for record in records] == bodies
    assert activity.resolve_activity.result.completed.result == result
    assert driver._retrieve_calls == 1
    assert calls == [("decode", context, 1)] * 2 + [("decode", None, 1)] * 2


_REFUSAL = StreamErrorReason.STREAM_ERROR_REASON_NOT_FOUND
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

    def start_read_records(self, request: Any, item_type: Any = None) -> Any:
        _Script.intercepted.append(("read", request))
        return super().start_read_records(request, item_type)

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


async def test_create_reports_an_existing_stream_as_not_created() -> None:
    for replaying in (False, True):
        instance = _new_instance(
            _ReuseStreamWorkflow,
            temporalio.streams.StreamConfig([MemoryStreamStore(name="b")]),
        )
        completion = await _activate(
            instance,
            WorkflowActivationJob(initialize_workflow=InitializeWorkflow()),
            replaying=replaying,
        )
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
            _Call("describe", "refused", "a", refusal=_REFUSAL),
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
        _REFUSAL,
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


@workflow.defn
class _UnusedReadWorkflow:
    @workflow.run
    async def run(self) -> None:
        stream = temporalio.streams.workflow.get_stream(ModelRef[int](id="s"))
        stream.read()
        bad: list[dict[str, Any]] = [{"after_offset": bytes(1025)}, {"max_records": -1}]
        for arguments in bad:
            with pytest.raises(StreamError) as raised:
                await anext(stream.read(**arguments))
            assert (
                raised.value.reason
                == StreamErrorReason.STREAM_ERROR_REASON_INVALID_ARGUMENT
            )


async def test_a_read_with_no_valid_anext_reaches_only_the_interceptors() -> None:
    _Script.intercepted = []
    instance = _new_instance(
        _UnusedReadWorkflow,
        temporalio.streams.StreamConfig([MemoryStreamStore(name="a")]),
        [_RecordingInbound],
    )
    completion = await _activate(
        instance, WorkflowActivationJob(initialize_workflow=InitializeWorkflow())
    )
    assert [operation for operation, _ in _Script.intercepted] == ["read"] * 3
    [command] = completion.successful.commands
    assert command.HasField("complete_workflow_execution")
    # A run without subscriptions omits the field from completions.
    assert not completion.successful.HasField("awaited_subscriptions")


@workflow.defn
class _RetryReadWorkflow:
    @workflow.run
    async def run(self) -> None:
        ref = ModelRef[int](id="orders")
        records = temporalio.streams.workflow.get_stream(ref).read()
        await anext(records)
        with pytest.raises(StreamError):
            await anext(records)
        ref.id = "returns"
        await anext(records)


@pytest.mark.parametrize("replaying", [False, True])
async def test_read_retry_keeps_its_stream_and_store(replaying: bool) -> None:
    a, b = MemoryStreamStore(name="a"), MemoryStreamStore(name="b")
    selected: list[str] = []

    def select(context: temporalio.streams.StreamSelectContext) -> MemoryStreamStore:
        selected.append(context.id)
        return a if context.id == "orders" else b

    instance = _new_instance(
        _RetryReadWorkflow,
        temporalio.streams.StreamConfig([a, b], store_selector=select),
    )
    start = WorkflowActivationJob(initialize_workflow=InitializeWorkflow())
    [first] = (
        await _activate(instance, start, replaying=replaying)
    ).successful.commands
    subscription = first.subscribe_stream
    assert (subscription.stream.id, subscription.stream.store) == ("orders", "a")
    page = WorkflowActivationJob()
    page.resolve_stream_read.seq = subscription.seq
    page.resolve_stream_read.records.records.add(
        body=temporalio.converter.PayloadConverter.default.to_payload(1),
        offset=b"1",
    )
    await _activate(instance, page, replaying=replaying)
    refused = WorkflowActivationJob()
    refused.resolve_stream_read.seq = subscription.seq
    refused.resolve_stream_read.failed.reason = _REFUSAL
    result = await _activate(instance, refused, replaying=replaying)
    [retry] = result.successful.commands
    second = retry.subscribe_stream
    assert second.stream == subscription.stream
    assert second.after_offset == b"1"
    assert selected == ["orders"]
    page.resolve_stream_read.seq = second.seq
    page.resolve_stream_read.records.records[0].offset = b"2"
    done = await _activate(instance, page, replaying=replaying)
    assert done.successful.commands[0].HasField("complete_workflow_execution")


@workflow.defn
class _ReadOnlyWorkflow:
    def __init__(self) -> None:
        stream = temporalio.streams.workflow.get_stream(ModelRef[int](id="s"))
        self.records = stream.read()

    @workflow.run
    async def run(self) -> None:
        await anext(self.records)
        await workflow.wait_condition(lambda: False)

    def _assert_read_only(self) -> None:
        for call in (self.records.__anext__, self.records.aclose):
            with pytest.raises(workflow.ReadOnlyContextError):
                # A Query handler and an Update validator can't await, so run only the
                # first step.
                next(iter(call().__await__()))

    @workflow.query
    def query(self) -> None:
        self._assert_read_only()

    @workflow.update
    async def update(self) -> int:
        return (await anext(self.records)).body

    @update.validator
    def validate_update(self) -> None:
        self._assert_read_only()


async def test_a_query_and_an_update_validator_cannot_use_an_iterator() -> None:
    instance = _new_instance(
        _ReadOnlyWorkflow, temporalio.streams.StreamConfig([MemoryStreamStore()])
    )
    await _activate(
        instance, WorkflowActivationJob(initialize_workflow=InitializeWorkflow())
    )
    page = WorkflowActivationJob()
    page.resolve_stream_read.seq = 1
    for body in range(2):
        page.resolve_stream_read.records.records.add(
            body=temporalio.converter.PayloadConverter.default.to_payload(body),
            offset=b"%d" % body,
        )
    await _activate(instance, page)

    query = WorkflowActivationJob()
    query.query_workflow.query_id = "q"
    query.query_workflow.query_type = "query"
    [answer] = (await _activate(instance, query)).successful.commands
    assert answer.respond_to_query.HasField("succeeded"), answer

    update = WorkflowActivationJob()
    update.do_update.id = update.do_update.protocol_instance_id = "u"
    update.do_update.name = "update"
    update.do_update.run_validator = True
    commands = (await _activate(instance, update)).successful.commands
    outcomes = [command.update_response.WhichOneof("response") for command in commands]
    assert outcomes == ["accepted", "completed"], commands
    # The refused calls neither took the Record nor closed the iterator.
    result = commands[1].update_response.completed
    assert temporalio.converter.PayloadConverter.default.from_payload(result) == 1


class _ReadScript:
    readers: list[list[str]] = []
    """What each reader does, in order."""


@workflow.defn
class _ReadScriptWorkflow:
    """Workflow with one Stream per reader. The Records of each Stream have the bodies
    1, 2, 3 and so on."""

    def __init__(self) -> None:
        self.bodies: list[list[int]] = [[] for _ in _ReadScript.readers]
        self.refusals = [0] * len(_ReadScript.readers)
        self.waits: dict[int, asyncio.Future[Any]] = {}
        self.closes: dict[int, bool] = {}
        """Whether the last interrupt of a reader also closes its iterator."""

    @workflow.run
    async def run(self) -> None:
        readers = enumerate(_ReadScript.readers)
        await asyncio.gather(*(self.read(at, calls) for at, calls in readers))

    async def read(self, at: int, calls: list[str]) -> None:
        stream = temporalio.streams.workflow.get_stream(ModelRef[int](id=f"s{at}"))
        records: Any = stream.read()
        offset = b""
        for call in calls:
            if call == "work":
                await workflow.sleep(2)
                continue
            if call == "reopen":
                await records.aclose()
                assert not records._page
                records = stream.read(after_offset=offset)
                continue
            self.waits[at] = asyncio.ensure_future(anext(records))
            try:
                record = await asyncio.wait_for(
                    self.waits[at], 3 if call == "timeout" else None
                )
                self.bodies[at].append(record.body)
                offset = record.offset
            except StreamError:
                self.refusals[at] += 1
            except asyncio.TimeoutError:
                pass
            except asyncio.CancelledError:
                if self.closes[at]:
                    await records.aclose()
                    records = stream.read(after_offset=offset)
                else:
                    # The result can arrive in the same activation as the interrupt. The
                    # sleep makes the iterator keep it until the next `anext`.
                    await workflow.sleep(1)

    @workflow.signal
    def interrupt(self, at: int, closes: bool) -> None:
        if at in self.waits:
            self.closes[at] = closes
            self.waits[at].cancel()

    @workflow.query
    def progress(self) -> int:
        return sum(map(len, self.bodies))


@dataclass
class _Subscription:
    """What Core knows about a subscription."""

    reader: int
    cursor: int
    """Last Record number delivered to this subscription."""
    backoff_ends: int = 0


@dataclass
class _ReadCore:
    """Model of Core delivering read results to a run in random order."""

    rng: random.Random
    instance: _WorkflowInstanceImpl
    flags: list[int]
    now: int = 0
    """The Workflow time in milliseconds."""
    subscriptions: dict[int, _Subscription] = field(default_factory=dict)
    awaited: set[int] = field(default_factory=set)
    timers: dict[int, int] = field(default_factory=dict)
    """When each Timer ends."""
    refused: list[int] = field(default_factory=list)
    seen: collections.Counter[str] = field(default_factory=collections.Counter)
    activations: list[tuple[WorkflowActivation, WorkflowActivationCompletion]] = field(
        default_factory=list
    )
    completed: bool = False

    async def activate(self, *jobs: WorkflowActivationJob) -> Success:
        activation = WorkflowActivation(
            run_id="run", jobs=jobs, available_internal_flags=self.flags
        )
        activation.timestamp.FromMilliseconds(self.now)
        completion = await asyncio.to_thread(self.instance.activate, activation)
        assert completion.HasField("successful"), completion
        copy = WorkflowActivationCompletion()
        copy.CopyFrom(completion)
        self.activations.append((activation, copy))
        return completion.successful

    async def step(self, *jobs: WorkflowActivationJob) -> None:
        """Run an activation, and check its completion against the rules of a read."""
        success = await self.activate(*jobs)
        bodies = self.instance._object.bodies
        for command in success.commands:
            match command.WhichOneof("variant"):
                case "subscribe_stream":
                    subscribe = command.subscribe_stream
                    reader = int(subscribe.stream.id[1:])
                    # A new subscription must resume immediately after the
                    # Records already consumed by this reader.
                    cursor = int.from_bytes(subscribe.after_offset, "big")
                    assert cursor == len(bodies[reader])
                    self.subscriptions[subscribe.seq] = _Subscription(reader, cursor)
                # A Signal can run before a refusal or Timer job of the same activation.
                # So Workflow code can cancel a subscription that already ended.
                case "cancel_stream_subscription":
                    closed = command.cancel_stream_subscription.seq
                    self.subscriptions.pop(closed, None)
                    self.seen["closed"] += 1
                case "start_timer":
                    after = command.start_timer.start_to_fire_timeout.ToTimedelta()
                    ends = self.now + round(after.total_seconds() * 1000)
                    self.timers[command.start_timer.seq] = ends
                case "cancel_timer":
                    self.timers.pop(command.cancel_timer.seq, None)
                case "complete_workflow_execution":
                    self.completed = True
                case other:
                    raise AssertionError(other)
        readers = [open.reader for open in self.subscriptions.values()]
        assert len(readers) == len(set(readers))
        assert success.HasField("awaited_subscriptions")
        self.awaited = set(success.awaited_subscriptions.seqs)
        for seq in self.awaited:
            subscription = self.subscriptions[seq]
            assert subscription.cursor == len(bodies[subscription.reader])
            assert self.now >= subscription.backoff_ends
        for got in bodies:
            assert got == list(range(1, len(got) + 1))

    def result(self, seq: int) -> WorkflowActivationJob:
        """Return the next page, a backoff or a refusal of a subscription."""
        job = WorkflowActivationJob()
        read, subscription = job.resolve_stream_read, self.subscriptions[seq]
        read.seq = seq
        kind = self.rng.choice(["records", "records", "backoff", "failed"])
        self.seen[kind] += 1
        if kind == "records":
            converter = temporalio.converter.PayloadConverter.default
            for _ in range(self.rng.randrange(1, 4)):
                subscription.cursor += 1
                read.records.records.add(
                    body=converter.to_payload(subscription.cursor),
                    offset=subscription.cursor.to_bytes(8, "big"),
                )
        elif kind == "backoff":
            length = self.rng.randrange(1, 8000)
            read.backoff.backoff_duration.FromMilliseconds(length)
            subscription.backoff_ends = self.now + length
        else:
            read.failed.reason = _REFUSAL
            self.refused.append(self.subscriptions.pop(seq).reader)
        return job

    def next_jobs(self) -> list[WorkflowActivationJob]:
        """Return a nonempty random batch of jobs in Core delivery order."""
        jobs: list[WorkflowActivationJob] = []
        while not jobs:
            if self.timers and self.rng.random() < 0.4:
                self.now = max(self.now, min(self.timers.values()))
                due = [seq for seq, at in self.timers.items() if at <= self.now]
                for seq in due:
                    del self.timers[seq]
                    jobs.append(WorkflowActivationJob(fire_timer=FireTimer(seq=seq)))
            else:
                # Stop at the next Timer, because it would fire before the read result.
                until = min(self.timers.values(), default=self.now + 2000)
                self.now = self.rng.randint(self.now, max(self.now, until))
            if self.rng.random() < 0.15:
                signal = WorkflowActivationJob()
                signal.signal_workflow.signal_name = "interrupt"
                reader = self.rng.randrange(len(_ReadScript.readers))
                signal.signal_workflow.input.extend(
                    temporalio.converter.PayloadConverter.default.to_payloads(
                        [reader, self.rng.random() < 0.5]
                    )
                )
                jobs.insert(0, signal)
            for seq in sorted(self.awaited):
                if self.rng.random() < 0.4:
                    jobs.append(self.result(seq))
        return jobs


async def _read_script(rng: random.Random) -> collections.Counter[str]:
    _ReadScript.readers = [
        ["next"]
        + rng.choices(["next", "timeout", "work", "reopen"], [6, 4, 2, 1], k=15)
        for _ in range(rng.randrange(1, 4))
    ]
    config = temporalio.streams.StreamConfig([MemoryStreamStore()])
    single_batch = _WorkflowLogicFlag.PROCESS_WORKFLOW_ACTIVATION_JOBS_AS_SINGLE_BATCH
    core = _ReadCore(
        rng,
        _new_instance(_ReadScriptWorkflow, config),
        rng.choice([[], [single_batch]]),
    )
    await core.step(WorkflowActivationJob(initialize_workflow=InitializeWorkflow()))
    while not core.completed:
        if rng.random() < 0.1:
            query = WorkflowActivationJob()
            query.query_workflow.query_id = "q"
            query.query_workflow.query_type = "progress"
            answer = await core.activate(query)
            assert not answer.HasField("awaited_subscriptions")
        await core.step(*core.next_jobs())
    refusals = [core.refused.count(at) for at in range(len(_ReadScript.readers))]
    for got, sent in zip(core.instance._object.refusals, refusals):
        # Cancellation or timeout can prevent the reader from seeing a refusal.
        assert got <= sent
    replay = _new_instance(_ReadScriptWorkflow, config)
    for activation, completion in core.activations:
        activation.is_replaying = True
        assert await asyncio.to_thread(replay.activate, activation) == completion
    return core.seen


async def test_a_reader_gets_each_record_once_in_any_order_of_events() -> None:
    seen: collections.Counter[str] = collections.Counter()
    for seed in range(150):
        with failure_note(f"seed {seed}"):
            seen += await _read_script(random.Random(seed))
    assert all(seen[kind] for kind in ("records", "backoff", "failed", "closed"))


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
            # Small bodies reach the append threshold first, and large bodies reach the
            # byte threshold first.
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


@workflow.defn
class _CancelledCreateWorkflow:
    @workflow.run
    async def run(self) -> None:
        creating = asyncio.ensure_future(
            temporalio.streams.workflow.create_stream(id="s")
        )
        await workflow.sleep(1)
        creating.cancel()
        try:
            await creating
        except asyncio.CancelledError:
            # Core resolves the Local Activity as cancelled during this Timer.
            await workflow.sleep(1)


async def test_a_cancel_ends_a_running_create_before_its_local_activity_resolves() -> (
    None
):
    instance = _new_instance(
        _CancelledCreateWorkflow, temporalio.streams.StreamConfig([MemoryStreamStore()])
    )
    unread: list[Any] = []
    instance.set_exception_handler(lambda _, context: unread.append(context))
    await _activate(
        instance, WorkflowActivationJob(initialize_workflow=InitializeWorkflow())
    )
    completion = await _activate(
        instance, WorkflowActivationJob(fire_timer=FireTimer(seq=1))
    )
    # Cancellation must reach the caller in this activation. Waiting for the
    # Local Activity would turn cancellation into a Store error.
    assert [
        command.WhichOneof("variant") for command in completion.successful.commands
    ] == ["request_cancel_local_activity", "start_timer"]
    completion = await _activate(
        instance,
        _resolve_call(_Call("create", "s", cancel=True), 1),
        WorkflowActivationJob(fire_timer=FireTimer(seq=2)),
    )
    [command] = completion.successful.commands
    assert command.HasField("complete_workflow_execution")
    # Nothing awaits the cancelled Local Activity. Its futures use the Workflow instance
    # as their event loop, so an error that the SDK didn't read would reach its handler.
    del instance
    gc.collect()
    assert not unread


@workflow.defn
class _OneCallWorkflow:
    @workflow.run
    async def run(self) -> None:
        [[call]] = _Script.phases
        await _ScriptWorkflow()._call({}, call)


@pytest.mark.parametrize("operation", ["create", "describe"])
async def test_local_activity_refusal_uses_converted_details(operation: str) -> None:
    class DetailsConverter(temporalio.converter.DefaultPayloadConverter):
        def to_payloads(
            self, values: Sequence[Any]
        ) -> list[temporalio.api.common.v1.Payload]:
            if len(values) == 1 and isinstance(values[0], StreamErrorDetails):
                return [
                    temporalio.api.common.v1.Payload(
                        metadata={"encoding": b"custom/stream"},
                        data=values[0].SerializeToString(),
                    )
                ]
            return super().to_payloads(values)

        def from_payloads(
            self,
            payloads: Sequence[temporalio.api.common.v1.Payload],
            type_hints: list[type] | None = None,
        ) -> list[Any]:
            if (
                len(payloads) == 1
                and payloads[0].metadata.get("encoding") == b"custom/stream"
            ):
                return [StreamErrorDetails.FromString(payloads[0].data)]
            return super().from_payloads(payloads, type_hints)

    converter = temporalio.converter.DataConverter(
        payload_converter_class=DetailsConverter
    )
    call = _Call(operation, "s")
    _Script.phases = [[call]]
    instance = _new_instance(
        _OneCallWorkflow,
        temporalio.streams.StreamConfig([MemoryStreamStore()]),
        data_converter=converter,
    )
    start = WorkflowActivationJob(initialize_workflow=InitializeWorkflow())
    [scheduled] = (await _activate(instance, start)).successful.commands
    job = WorkflowActivationJob()
    job.resolve_activity.seq = scheduled.schedule_local_activity.seq
    job.resolve_activity.is_local = True
    converter.failure_converter.to_failure(
        StreamError("The Stream does not exist", reason=_REFUSAL),
        converter.payload_converter,
        job.resolve_activity.result.failed.failure,
    )
    completion = await _activate(instance, job)
    assert call.outcome == _REFUSAL, completion
    assert completion.successful.commands[0].HasField("complete_workflow_execution")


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
    operation: str, failure: str, workflow_errors: bool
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
        instance, WorkflowActivationJob(initialize_workflow=InitializeWorkflow())
    )
    if failure in ("outage", "timeout", "unserved"):
        assert len(completion.successful.commands) == 1
        completion = await _activate(instance, _resolve_call(call, 1))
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
