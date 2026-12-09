from __future__ import annotations

import asyncio
import dataclasses
import uuid
from collections.abc import Sequence
from datetime import timedelta
from types import SimpleNamespace
from typing import Any, cast

import nexusrpc
import pytest
from google.protobuf.descriptor import FieldDescriptor
from google.protobuf.message import Message

import temporalio.api.common.v1
import temporalio.api.enums.v1
import temporalio.api.failure.v1
import temporalio.api.workflowservice.v1.request_response_pb2 as workflowservice_pb2
import temporalio.common
import temporalio.converter
import temporalio.exceptions
import temporalio.nexus.system as nexus_system
import temporalio.nexus.system.workflow_service as workflow_service
import temporalio.nexus.system.workflow_service.models as workflow_service_models
from temporalio import workflow
from temporalio.bridge._visitor import PayloadVisitor
from temporalio.bridge._visitor_functions import VisitorFunctions
from temporalio.bridge.proto.workflow_completion.workflow_completion_pb2 import (
    WorkflowActivationCompletion,
)
from temporalio.client import Client
from temporalio.converter import (
    CompositePayloadConverter,
    DefaultFailureConverter,
    DefaultPayloadConverter,
    EncodingPayloadConverter,
    ExternalStorage,
    JSONPlainPayloadConverter,
    PayloadCodec,
    PayloadConverter,
    SerializationContext,
    StorageDriver,
    StorageDriverSelectContext,
    StorageDriverWorkflowInfo,
    WithSerializationContext,
    WorkflowSerializationContext,
)
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import (
    Interceptor,
    Replayer,
    StartNexusOperationInput,
    Worker,
    WorkflowInboundInterceptor,
    WorkflowInterceptorClassInput,
    WorkflowOutboundInterceptor,
)
from temporalio.worker._command_aware_visitor import CommandInfo
from temporalio.worker._nexus import _NexusPayloadSerializer
from temporalio.worker._workflow_instance import (
    UnsandboxedWorkflowRunner,
    _WorkflowInstanceImpl,
)
from tests.test_extstore import InMemoryTestDriver

interceptor_traces: list[tuple[str, object]] = []
SYSTEM_NEXUS_PAYLOAD_METADATA_KEY = "__temporal_system_payload"


@dataclasses.dataclass(frozen=True)
class _FailureTransferValue:
    error: BaseException


class _FailureTransferValueConverter(
    temporalio.converter.TransferTypeConverter[
        _FailureTransferValue, temporalio.api.failure.v1.Failure
    ]
):
    transfer_type = temporalio.api.failure.v1.Failure

    def to_transfer_type(
        self, value: _FailureTransferValue
    ) -> temporalio.api.failure.v1.Failure:
        failure = temporalio.api.failure.v1.Failure()
        nexus_system._current_user_failure_converter().to_failure(
            value.error,
            nexus_system._current_user_payload_converter(),
            failure,
        )
        return failure

    def from_transfer_type(
        self,
        value: temporalio.api.failure.v1.Failure,
        type_hint: type[_FailureTransferValue],
    ) -> _FailureTransferValue:
        assert type_hint is _FailureTransferValue
        return _FailureTransferValue(
            nexus_system._current_user_failure_converter().from_failure(
                value,
                nexus_system._current_user_payload_converter(),
            )
        )


temporalio.converter.transfer_type_convertible(_FailureTransferValueConverter)(
    _FailureTransferValue
)


class _TrackingFailureConverter(temporalio.converter.DefaultFailureConverter):
    def __init__(
        self, expected_payload_converter: temporalio.converter.PayloadConverter
    ) -> None:
        super().__init__()
        self.expected_payload_converter = expected_payload_converter
        self.to_failure_calls = 0
        self.from_failure_calls = 0

    def to_failure(
        self,
        exception: BaseException,
        payload_converter: temporalio.converter.PayloadConverter,
        failure: temporalio.api.failure.v1.Failure,
    ) -> None:
        assert payload_converter is self.expected_payload_converter
        self.to_failure_calls += 1
        super().to_failure(exception, payload_converter, failure)

    def from_failure(
        self,
        failure: temporalio.api.failure.v1.Failure,
        payload_converter: temporalio.converter.PayloadConverter,
    ) -> BaseException:
        assert payload_converter is self.expected_payload_converter
        self.from_failure_calls += 1
        return super().from_failure(failure, payload_converter)


@workflow.defn
class ExternalHandleSignalWithStartWorkflowCaller:
    @workflow.run
    async def run(self, task_queue: str | None) -> str:
        started_handle = await workflow.signal_with_start_workflow(
            "test-workflow",
            "workflow-input",
            id="system-nexus-workflow-id",
            task_queue=task_queue,
            signal="test-signal",
            signal_args=["signal-input"],
            memo={"memo-key": "memo-value"},
            static_summary="summary-value",
            static_details="details-value",
        )
        return started_handle.id


def test_signal_with_start_serialization_context() -> None:
    request = workflow_service_models.SignalWithStartWorkflowRequest(
        workflow="test-workflow",
        id="target-workflow-id",
        task_queue="target-task-queue",
        signal="test-signal",
        namespace="target-namespace",
        id_reuse_policy=temporalio.common.WorkflowIDReusePolicy.ALLOW_DUPLICATE,
    )
    operation_info = workflow_service.__nexus_operation_registry__[
        (
            "temporal.api.workflowservice.v1.WorkflowService",
            "SignalWithStartWorkflowExecution",
        )
    ]

    assert operation_info.serialization_context is not None
    context = nexus_system._get_serialization_context(
        "temporal.api.workflowservice.v1.WorkflowService",
        "SignalWithStartWorkflowExecution",
        request,
    )
    assert isinstance(context, WorkflowSerializationContext)
    assert context.namespace == "target-namespace"
    assert context.workflow_id == "target-workflow-id"


def test_signal_with_start_storage_target() -> None:
    request = workflow_service_models.SignalWithStartWorkflowRequest(
        workflow=ExternalHandleSignalWithStartWorkflowCaller.run,
        id="target-workflow-id",
        task_queue="target-task-queue",
        signal="test-signal",
        id_reuse_policy=temporalio.common.WorkflowIDReusePolicy.ALLOW_DUPLICATE,
        namespace="target-namespace",
        id_reuse_policy=temporalio.common.WorkflowIDReusePolicy.ALLOW_DUPLICATE,
    )
    operation_info = workflow_service.__nexus_operation_registry__[
        (
            "temporal.api.workflowservice.v1.WorkflowService",
            "SignalWithStartWorkflowExecution",
        )
    ]

    assert operation_info.storage_target is not None
    target = nexus_system._get_storage_target(
        "temporal.api.workflowservice.v1.WorkflowService",
        "SignalWithStartWorkflowExecution",
        request,
    )
    assert target == StorageDriverWorkflowInfo(
        namespace="target-namespace",
        id="target-workflow-id",
        type="ExternalHandleSignalWithStartWorkflowCaller",
    )
    assert operation_info.storage_target(request) == target
    assert nexus_system._get_storage_target("unknown", "unknown", request) is None


@pytest.mark.parametrize(
    "endpoint, operation, destination",
    [
        (
            nexus_system.TEMPORAL_SYSTEM_ENDPOINT,
            "SignalWithStartWorkflowExecution",
            True,
        ),
        ("ordinary-nexus-endpoint", "SignalWithStartWorkflowExecution", False),
        (nexus_system.TEMPORAL_SYSTEM_ENDPOINT, "unknown-operation", False),
    ],
)
def test_system_nexus_store_context(
    endpoint: str, operation: str, destination: bool
) -> None:
    request = workflow_service_models.SignalWithStartWorkflowRequest(
        workflow="TargetWorkflow",
        id="target-id",
        task_queue="target-queue",
        signal="append",
        id_reuse_policy=temporalio.common.WorkflowIDReusePolicy.ALLOW_DUPLICATE,
        namespace="target-namespace",
    )
    instance = SimpleNamespace(
        _info=SimpleNamespace(
            namespace="worker-namespace",
            workflow_id="caller-id",
            workflow_type="CallerWorkflow",
            run_id="caller-run",
        ),
        _pending_nexus_operations={
            7: SimpleNamespace(
                _input=SimpleNamespace(
                    endpoint=endpoint,
                    service="temporal.api.workflowservice.v1.WorkflowService",
                    operation_name=operation,
                    input=request,
                )
            )
        },
    )
    context = _WorkflowInstanceImpl.get_external_store_context(
        cast(_WorkflowInstanceImpl, cast(object, instance)),
        CommandInfo(
            temporalio.api.enums.v1.CommandType.COMMAND_TYPE_SCHEDULE_NEXUS_OPERATION,
            7,
        ),
    )
    assert context.namespace == "worker-namespace"
    assert context.target == (
        StorageDriverWorkflowInfo(
            namespace="target-namespace", id="target-id", type="TargetWorkflow"
        )
        if destination
        else StorageDriverWorkflowInfo(
            namespace="worker-namespace",
            id="caller-id",
            type="CallerWorkflow",
            run_id="caller-run",
        )
    )


class RejectOuterSystemNexusCodec(PayloadCodec):
    def __init__(self) -> None:
        self.encode_count = 0
        self.decode_count = 0

    async def encode(
        self, payloads: Sequence[temporalio.api.common.v1.Payload]
    ) -> list[temporalio.api.common.v1.Payload]:
        encoded: list[temporalio.api.common.v1.Payload] = []
        for payload in payloads:
            if (
                payload.metadata.get("encoding") == b"binary/protobuf"
                and payload.metadata.get("messageType")
                == b"temporal.api.workflowservice.v1.SignalWithStartWorkflowExecutionRequest"
            ):
                raise RuntimeError(
                    "outer system nexus envelope should not be codec encoded"
                )
            self.encode_count += 1
            encoded.append(
                temporalio.api.common.v1.Payload(
                    metadata={**payload.metadata, "test-codec": b"true"},
                    data=payload.data,
                )
            )
        return encoded

    async def decode(
        self, payloads: Sequence[temporalio.api.common.v1.Payload]
    ) -> list[temporalio.api.common.v1.Payload]:
        decoded: list[temporalio.api.common.v1.Payload] = []
        for payload in payloads:
            if (
                payload.metadata.get("encoding") == b"binary/protobuf"
                and payload.metadata.get("messageType")
                == b"temporal.api.workflowservice.v1.SignalWithStartWorkflowExecutionRequest"
            ):
                raise RuntimeError(
                    "outer system nexus envelope should not be codec decoded"
                )
            self.decode_count += 1
            decoded.append(payload)
        return decoded


class CaptureSystemNexusPayloadContextCodec(PayloadCodec, WithSerializationContext):
    def __init__(
        self,
        captured_contexts: list[SerializationContext | None],
        context: SerializationContext | None = None,
    ) -> None:
        self._captured_contexts = captured_contexts
        self._context = context

    def with_context(
        self, context: SerializationContext
    ) -> CaptureSystemNexusPayloadContextCodec:
        return CaptureSystemNexusPayloadContextCodec(self._captured_contexts, context)

    async def encode(
        self, payloads: Sequence[temporalio.api.common.v1.Payload]
    ) -> list[temporalio.api.common.v1.Payload]:
        for payload in payloads:
            if payload.data in {b'"workflow-input"', b'"signal-input"'}:
                self._captured_contexts.append(self._context)
        return list(payloads)

    async def decode(
        self, payloads: Sequence[temporalio.api.common.v1.Payload]
    ) -> list[temporalio.api.common.v1.Payload]:
        return list(payloads)


@dataclasses.dataclass
class ContextValue:
    value: str


class ContextPayloadConverter(EncodingPayloadConverter, WithSerializationContext):
    def __init__(
        self,
        contexts: list[SerializationContext | None],
        context: SerializationContext | None = None,
    ) -> None:
        self.contexts = contexts
        self.context = context

    @property
    def encoding(self) -> str:
        return "test-context"

    def with_context(self, context: SerializationContext) -> ContextPayloadConverter:
        return ContextPayloadConverter(self.contexts, context)

    def to_payload(self, value: Any) -> temporalio.api.common.v1.Payload | None:
        if not isinstance(value, ContextValue):
            return None
        self.contexts.append(self.context)
        payload = JSONPlainPayloadConverter().to_payload(value)
        assert payload is not None
        payload.metadata["encoding"] = self.encoding.encode()
        return payload

    def from_payload(
        self,
        payload: temporalio.api.common.v1.Payload,
        type_hint: type | None = None,
    ) -> Any:
        return JSONPlainPayloadConverter().from_payload(payload, type_hint)


class ContextPayloadConverterSet(CompositePayloadConverter):
    def __init__(self) -> None:
        self.contexts: list[SerializationContext | None] = []
        super().__init__(
            ContextPayloadConverter(self.contexts),
            *DefaultPayloadConverter.default_encoding_payload_converters,
        )


class ContextFailureConverter(DefaultFailureConverter, WithSerializationContext):
    def __init__(self, context: SerializationContext | None = None) -> None:
        super().__init__()
        self.context = context

    def with_context(self, context: SerializationContext) -> ContextFailureConverter:
        return ContextFailureConverter(context)


class ContextPayloadCodec(PayloadCodec, WithSerializationContext):
    def __init__(
        self,
        contexts: list[SerializationContext | None],
        context: SerializationContext | None = None,
    ) -> None:
        self.contexts = contexts
        self.context = context

    def with_context(self, context: SerializationContext) -> ContextPayloadCodec:
        return ContextPayloadCodec(self.contexts, context)

    async def encode(
        self, payloads: Sequence[temporalio.api.common.v1.Payload]
    ) -> list[temporalio.api.common.v1.Payload]:
        for payload in payloads:
            if payload.metadata.get("encoding") == b"test-context":
                self.contexts.append(self.context)
        return list(payloads)

    async def decode(
        self, payloads: Sequence[temporalio.api.common.v1.Payload]
    ) -> list[temporalio.api.common.v1.Payload]:
        return list(payloads)


@workflow.defn
class ContextSignalWithStartWorkflowCaller:
    @workflow.run
    async def run(self, task_queue: str) -> str:
        handle = await workflow.signal_with_start_workflow(
            "test-workflow",
            ContextValue("workflow-input"),
            id="system-nexus-workflow-id",
            task_queue=task_queue,
            signal="test-signal",
            signal_args=[ContextValue("signal-input")],
        )
        return handle.id


class TracingWorkflowInterceptor(Interceptor):
    def workflow_interceptor_class(
        self, input: WorkflowInterceptorClassInput
    ) -> type[WorkflowInboundInterceptor] | None:
        return _TracingWorkflowInboundInterceptor


class _TracingWorkflowInboundInterceptor(WorkflowInboundInterceptor):
    def init(self, outbound: WorkflowOutboundInterceptor) -> None:
        super().init(_TracingWorkflowOutboundInterceptor(outbound))


class _TracingWorkflowOutboundInterceptor(WorkflowOutboundInterceptor):
    async def start_signal_with_start_workflow(
        self, request: workflow_service_models.SignalWithStartWorkflowRequest
    ) -> workflow.NexusOperationHandle[
        workflow_service_models.SignalWithStartWorkflowResponse
    ]:
        request.headers = {**(request.headers or {}), "interceptor-header": "value"}
        interceptor_traces.append(
            ("workflow.start_signal_with_start_workflow", request)
        )
        return await super().start_signal_with_start_workflow(request)

    async def start_nexus_operation(
        self,
        input: StartNexusOperationInput[Any, Any],
    ) -> workflow.NexusOperationHandle[Any]:
        raise AssertionError("System Nexus must not enter ordinary Nexus interception")


def _assert_stored_payloads_include(
    driver: InMemoryTestDriver, expected_payload_data: set[bytes]
) -> None:
    stored_payload_data: set[bytes] = set()
    for stored_payload_bytes in driver._storage.values():
        stored_payload = temporalio.api.common.v1.Payload()
        stored_payload.ParseFromString(stored_payload_bytes)
        assert stored_payload.metadata["test-codec"] == b"true"
        stored_payload_data.add(stored_payload.data)
    assert expected_payload_data.issubset(stored_payload_data)


def _assert_signal_with_start_workflow_interceptor_trace(task_queue: str) -> None:
    assert len(interceptor_traces) == 1
    trace_name, trace_value = interceptor_traces.pop(0)
    assert trace_name == "workflow.start_signal_with_start_workflow"
    request = cast(workflow_service_models.SignalWithStartWorkflowRequest, trace_value)
    assert request.id == "system-nexus-workflow-id"
    assert request.signal == "test-signal"
    assert request.workflow == "test-workflow"
    assert request.task_queue == task_queue
    assert request.headers == {"interceptor-header": "value"}


class _MarkingPayloadVisitor(VisitorFunctions):
    def __init__(self) -> None:
        self.visited_payload_count = 0
        self.system_envelope_count = 0

    async def visit_payload(self, payload: temporalio.api.common.v1.Payload) -> None:
        self.visited_payload_count += 1
        payload.metadata["visited"] = b"true"

    async def visit_payloads(
        self, payloads: Sequence[temporalio.api.common.v1.Payload]
    ) -> None:
        for payload in payloads:
            await self.visit_payload(payload)

    async def visit_system_nexus_envelope(
        self, payload: temporalio.api.common.v1.Payload
    ) -> None:
        _ = payload
        self.system_envelope_count += 1


def _new_schedule_nexus_completion(
    endpoint: str, payload: temporalio.api.common.v1.Payload
) -> WorkflowActivationCompletion:
    completion = WorkflowActivationCompletion()
    command = completion.successful.commands.add()
    schedule = command.schedule_nexus_operation
    schedule.seq = 1
    schedule.endpoint = endpoint
    schedule.service = "not-a-registered-system-service"
    schedule.operation = "NotARegisteredSystemOperation"
    schedule.input.CopyFrom(payload)
    return completion


def _new_system_nexus_request_payload() -> temporalio.api.common.v1.Payload:
    data_converter = temporalio.converter.default()
    nested_payload = data_converter.payload_converter.to_payload("workflow-input")
    assert nested_payload is not None
    request = workflowservice_pb2.SignalWithStartWorkflowExecutionRequest()
    request.input.payloads.add().CopyFrom(nested_payload)
    payload = nexus_system._get_payload_converter(
        data_converter.payload_converter,
        data_converter.failure_converter,
    ).to_payload(request)
    assert payload is not None
    return payload


def _new_unmarked_system_nexus_request_payload() -> temporalio.api.common.v1.Payload:
    payload = _new_system_nexus_request_payload()
    del payload.metadata[SYSTEM_NEXUS_PAYLOAD_METADATA_KEY]
    return payload


@pytest.mark.parametrize(
    "versioning_override",
    [
        None,
        temporalio.common.PinnedVersioningOverride(
            temporalio.common.WorkerDeploymentVersion("deployment", "build")
        ),
        temporalio.common.AutoUpgradeVersioningOverride(),
        temporalio.common.OneTimeVersioningOverride(
            temporalio.common.WorkerDeploymentVersion("deployment", "build")
        ),
    ],
    ids=["absent", "pinned", "auto-upgrade", "one-time"],
)
async def test_nexus_payload_serializer_decodes_system_input(
    versioning_override: temporalio.common.VersioningOverride | None,
) -> None:
    """A marked system request is decoded into its generated Nexus model."""
    data_converter = temporalio.converter.default()
    request = workflow_service_models.SignalWithStartWorkflowRequest(
        workflow="test-workflow",
        args=["workflow-input"],
        id="target-workflow-id",
        task_queue="target-task-queue",
        signal="test-signal",
        namespace="target-namespace",
        id_reuse_policy=temporalio.common.WorkflowIDReusePolicy.ALLOW_DUPLICATE,
        headers={"test-header": "header-value"},
        versioning_override=versioning_override,
    )
    payload = nexus_system._get_payload_converter(
        data_converter.payload_converter,
        data_converter.failure_converter,
    ).to_payload(request)
    assert payload is not None
    assert payload.metadata[SYSTEM_NEXUS_PAYLOAD_METADATA_KEY] == b"true"
    assert payload.metadata["encoding"] == b"binary/protobuf"

    decoded = await _NexusPayloadSerializer(
        data_converter=data_converter,
        payload=payload,
    ).deserialize(
        nexusrpc.Content(headers={}, data=b""),
        as_type=workflow_service_models.SignalWithStartWorkflowRequest,
    )

    assert decoded == request


async def test_nexus_payload_serializer_codec_skips_outer_envelope() -> None:
    """The codec decodes nested user payloads but not the outer system envelope."""
    codec = RejectOuterSystemNexusCodec()
    data_converter = dataclasses.replace(
        temporalio.converter.default(),
        payload_codec=codec,
    )
    request = workflow_service_models.SignalWithStartWorkflowRequest(
        workflow="test-workflow",
        args=["workflow-input"],
        id="target-workflow-id",
        task_queue="target-task-queue",
        signal="test-signal",
        namespace="target-namespace",
        id_reuse_policy=temporalio.common.WorkflowIDReusePolicy.ALLOW_DUPLICATE,
    )
    payload = nexus_system._get_payload_converter(
        data_converter.payload_converter,
        data_converter.failure_converter,
    ).to_payload(request)
    assert payload is not None

    decoded = await _NexusPayloadSerializer(
        data_converter=data_converter,
        payload=payload,
    ).deserialize(
        nexusrpc.Content(headers={}, data=b""),
        as_type=workflow_service_models.SignalWithStartWorkflowRequest,
    )

    assert codec.decode_count == 1
    assert codec.encode_count == 0
    assert decoded == request


async def test_nexus_payload_serializer_uses_user_converter() -> None:
    """An unmarked Nexus input continues to use the configured user converter."""
    data_converter = temporalio.converter.default()
    payload = data_converter.payload_converter.to_payload("ordinary-input")
    assert payload is not None
    assert SYSTEM_NEXUS_PAYLOAD_METADATA_KEY not in payload.metadata

    decoded = await _NexusPayloadSerializer(
        data_converter=data_converter,
        payload=payload,
    ).deserialize(
        nexusrpc.Content(headers={}, data=b""),
        as_type=str,
    )

    assert decoded == "ordinary-input"


async def test_schedule_marked_system_nexus_payload_ignores_endpoint() -> None:
    completion = _new_schedule_nexus_completion(
        "not-the-system-endpoint",
        _new_system_nexus_request_payload(),
    )
    visitor = _MarkingPayloadVisitor()

    await PayloadVisitor().visit(visitor, completion)

    schedule = completion.successful.commands[0].schedule_nexus_operation
    data_converter = temporalio.converter.default()
    decoded = nexus_system._get_payload_converter(
        data_converter.payload_converter,
        data_converter.failure_converter,
    ).from_payload(schedule.input)
    assert isinstance(
        decoded, workflowservice_pb2.SignalWithStartWorkflowExecutionRequest
    )
    assert decoded.input.payloads[0].metadata["visited"] == b"true"
    assert "visited" not in schedule.input.metadata
    assert visitor.visited_payload_count == 1
    assert visitor.system_envelope_count == 1


async def test_schedule_unmarked_system_nexus_payload_visits_input_as_regular_payload() -> (
    None
):
    completion = _new_schedule_nexus_completion(
        nexus_system.TEMPORAL_SYSTEM_ENDPOINT,
        _new_unmarked_system_nexus_request_payload(),
    )
    visitor = _MarkingPayloadVisitor()

    await PayloadVisitor().visit(visitor, completion)

    schedule = completion.successful.commands[0].schedule_nexus_operation
    assert schedule.input.metadata["visited"] == b"true"
    data_converter = temporalio.converter.default()
    decoded = nexus_system._get_payload_converter(
        data_converter.payload_converter,
        data_converter.failure_converter,
    ).from_payload(schedule.input)
    assert isinstance(
        decoded, workflowservice_pb2.SignalWithStartWorkflowExecutionRequest
    )
    assert "visited" not in decoded.input.payloads[0].metadata
    assert visitor.visited_payload_count == 1
    assert visitor.system_envelope_count == 0


def _build_proto_sample(message_type: type[Message]) -> Message:
    message = message_type()
    _populate_proto_sample(message)
    return message


def _populate_proto_sample(message: Message, *, path: str = "value") -> None:
    seen_oneofs: set[str] = set()
    for raw_field in message.DESCRIPTOR.fields:
        field = cast(FieldDescriptor, raw_field)
        if field.containing_oneof is not None:
            if field.containing_oneof.name in seen_oneofs:
                continue
            seen_oneofs.add(field.containing_oneof.name)
        if _field_is_repeated(field):
            if (
                field.message_type is not None
                and field.message_type.GetOptions().map_entry
            ):
                _populate_proto_map_entry(message, field, path=path)
            elif field.cpp_type == FieldDescriptor.CPPTYPE_MESSAGE:
                _populate_proto_sample(
                    getattr(message, field.name).add(),
                    path=f"{path}.{field.name}[0]",
                )
            else:
                getattr(message, field.name).append(
                    _proto_scalar_sample(field, path=f"{path}.{field.name}[0]")
                )
        elif field.cpp_type == FieldDescriptor.CPPTYPE_MESSAGE:
            _populate_proto_sample(
                getattr(message, field.name),
                path=f"{path}.{field.name}",
            )
        else:
            setattr(
                message,
                field.name,
                _proto_scalar_sample(field, path=f"{path}.{field.name}"),
            )


def _populate_proto_map_entry(
    message: Message,
    field: FieldDescriptor,
    *,
    path: str,
) -> None:
    message_type = field.message_type
    assert message_type is not None
    key_field = message_type.fields_by_name["key"]
    value_field = message_type.fields_by_name["value"]
    key = _proto_scalar_sample(key_field, path=f"{path}.{field.name}.key")
    container = getattr(message, field.name)
    if value_field.cpp_type == FieldDescriptor.CPPTYPE_MESSAGE:
        _populate_proto_sample(
            container[key],
            path=f"{path}.{field.name}[{key!r}]",
        )
    else:
        container[key] = _proto_scalar_sample(
            value_field,
            path=f"{path}.{field.name}[{key!r}]",
        )


def _proto_scalar_sample(field: FieldDescriptor, *, path: str) -> Any:
    if field.type == FieldDescriptor.TYPE_BYTES:
        return b"test"
    if field.cpp_type == FieldDescriptor.CPPTYPE_STRING:
        return f"{path}-value"
    if field.cpp_type == FieldDescriptor.CPPTYPE_BOOL:
        return True
    if field.cpp_type in (
        FieldDescriptor.CPPTYPE_INT32,
        FieldDescriptor.CPPTYPE_INT64,
        FieldDescriptor.CPPTYPE_UINT32,
        FieldDescriptor.CPPTYPE_UINT64,
    ):
        return 1
    if field.cpp_type in (
        FieldDescriptor.CPPTYPE_FLOAT,
        FieldDescriptor.CPPTYPE_DOUBLE,
    ):
        return 1.5
    if field.cpp_type == FieldDescriptor.CPPTYPE_ENUM:
        enum_type = field.enum_type
        assert enum_type is not None
        for enum_value in enum_type.values:
            if enum_value.number != 0:
                return enum_value.number
        return enum_type.values[0].number
    raise TypeError(f"Unhandled proto scalar sample at {path}: {field!r}")


def _field_is_repeated(field: FieldDescriptor) -> bool:
    is_repeated = getattr(field, "is_repeated", None)
    if is_repeated is not None:
        return bool(is_repeated)
    return getattr(field, "label") == FieldDescriptor.LABEL_REPEATED


@pytest.mark.parametrize(
    "message_type",
    [
        workflowservice_pb2.SignalWithStartWorkflowExecutionRequest,
        workflowservice_pb2.SignalWithStartWorkflowExecutionResponse,
    ],
)
def test_system_nexus_proto_roundtrip(message_type: type[Message]) -> None:
    data_converter = temporalio.converter.default()
    payload_converter = nexus_system._get_payload_converter(
        data_converter.payload_converter,
        data_converter.failure_converter,
    )
    proto_value = _build_proto_sample(message_type)
    payload = payload_converter.to_payload(proto_value)
    assert payload is not None
    assert payload.metadata["encoding"] == b"binary/protobuf"
    assert payload.metadata["messageType"] == message_type.DESCRIPTOR.full_name.encode()
    assert payload.metadata[SYSTEM_NEXUS_PAYLOAD_METADATA_KEY] == b"true"
    roundtripped = payload_converter.from_payload(payload, message_type)
    assert isinstance(roundtripped, message_type)
    assert roundtripped == proto_value


def test_system_nexus_uses_user_failure_converter() -> None:
    payload_converter = temporalio.converter.default().payload_converter
    failure_converter = _TrackingFailureConverter(payload_converter)
    system_converter = nexus_system._get_payload_converter(
        payload_converter, failure_converter
    )

    payload = system_converter.to_payload(
        _FailureTransferValue(RuntimeError("test failure"))
    )
    converted = system_converter.from_payload(payload, _FailureTransferValue)

    assert isinstance(converted, _FailureTransferValue)
    assert isinstance(converted.error, temporalio.exceptions.ApplicationError)
    assert converted.error.message == "test failure"
    assert converted.error.type == "RuntimeError"
    assert failure_converter.to_failure_calls == 1
    assert failure_converter.from_failure_calls == 1
    with pytest.raises(RuntimeError, match="converter context is not active"):
        nexus_system._current_user_payload_converter()
    with pytest.raises(RuntimeError, match="converter context is not active"):
        nexus_system._current_user_failure_converter()


def test_system_nexus_payload_converter_restores_user_context_on_failure() -> None:
    outer_data_converter = temporalio.converter.default()
    outer_converters = nexus_system._SystemNexusUserConverters(
        outer_data_converter.payload_converter,
        outer_data_converter.failure_converter,
    )
    inner_data_converter = temporalio.converter.DataConverter()

    class RaisingFailureConverter(temporalio.converter.DefaultFailureConverter):
        def to_failure(
            self,
            exception: BaseException,
            payload_converter: temporalio.converter.PayloadConverter,
            failure: temporalio.api.failure.v1.Failure,
        ) -> None:
            assert payload_converter is inner_data_converter.payload_converter
            raise ValueError("conversion failed")

    inner_system_converter = nexus_system._get_payload_converter(
        inner_data_converter.payload_converter,
        RaisingFailureConverter(),
    )

    with nexus_system._user_converter_context(outer_converters):
        assert nexus_system._current_user_converters() is outer_converters
        with pytest.raises(ValueError, match="conversion failed"):
            inner_system_converter.to_payload(
                _FailureTransferValue(RuntimeError("test failure"))
            )
        assert nexus_system._current_user_converters() is outer_converters

    with pytest.raises(RuntimeError, match="converter context is not active"):
        nexus_system._current_user_converters()


class StorageTargetWorkflow:
    def __init__(self) -> None:
        self.signals: list[str] = []

    @workflow.run
    async def run(self, value: str) -> list[str]:
        await workflow.wait_condition(lambda: len(self.signals) == 2)
        return [value, *self.signals]

    @workflow.signal
    def append(self, value: str) -> None:
        self.signals.append(value)


@workflow.defn
class StorageTargetWorkflowA(StorageTargetWorkflow):
    @workflow.run
    async def run(self, value: str) -> list[str]:
        return await super().run(value)


@workflow.defn
class StorageTargetWorkflowB(StorageTargetWorkflow):
    @workflow.run
    async def run(self, value: str) -> list[str]:
        return await super().run(value)


@workflow.defn
class ConcurrentStorageTargetCaller:
    @workflow.run
    async def run(self, target_ids: list[str]) -> None:
        for signal_number in range(2):
            await asyncio.gather(
                workflow.signal_with_start_workflow(
                    StorageTargetWorkflowA.run,
                    "start-0",
                    id=target_ids[0],
                    task_queue=workflow.info().task_queue,
                    signal="append",
                    signal_args=[f"signal-0-{signal_number}"],
                ),
                workflow.signal_with_start_workflow(
                    StorageTargetWorkflowB.run,
                    "start-1",
                    id=target_ids[1],
                    task_queue=workflow.info().task_queue,
                    signal="append",
                    signal_args=[f"signal-1-{signal_number}"],
                ),
            )


@pytest.mark.requires_local_server
async def test_system_nexus_storage_routes_concurrent_destinations(
    env: WorkflowEnvironment,
) -> None:
    if env.supports_time_skipping_v1:
        pytest.skip("Nexus tests don't work with the Java test server")

    target_ids = [str(uuid.uuid4()), str(uuid.uuid4())]
    target_types = ["StorageTargetWorkflowA", "StorageTargetWorkflowB"]
    drivers = [InMemoryTestDriver(f"target-{index}") for index in range(2)]
    caller_driver = InMemoryTestDriver("caller")
    selections: list[
        tuple[StorageDriverSelectContext, temporalio.api.common.v1.Payload, str]
    ] = []

    def selector(
        context: StorageDriverSelectContext, payload: temporalio.api.common.v1.Payload
    ) -> StorageDriver:
        driver = caller_driver
        if isinstance(context.target, StorageDriverWorkflowInfo):
            for target_id, target_driver in zip(target_ids, drivers):
                if context.target.id == target_id:
                    driver = target_driver
                    break
        selections.append((context, payload, driver.name()))
        return driver

    data_converter = dataclasses.replace(
        temporalio.converter.default(),
        payload_codec=RejectOuterSystemNexusCodec(),
        external_storage=ExternalStorage(
            drivers=[caller_driver, *drivers],
            driver_selector=selector,
            payload_size_threshold=1,
        ),
    )
    client_config = env.client.config()
    client_config["data_converter"] = data_converter
    client = Client(**client_config)
    task_queue = str(uuid.uuid4())
    workflows = [
        ConcurrentStorageTargetCaller,
        StorageTargetWorkflowA,
        StorageTargetWorkflowB,
    ]
    async with Worker(
        client,
        task_queue=task_queue,
        workflows=workflows,
        workflow_runner=UnsandboxedWorkflowRunner(),
    ):
        caller = await client.start_workflow(
            ConcurrentStorageTargetCaller.run,
            target_ids,
            id=str(uuid.uuid4()),
            task_queue=task_queue,
            execution_timeout=timedelta(seconds=30),
        )
        await caller.result()
        for index, target_id in enumerate(target_ids):
            assert await client.get_workflow_handle(target_id).result() == [
                f"start-{index}",
                f"signal-{index}-0",
                f"signal-{index}-1",
            ]
        histories = [
            await caller.fetch_history(),
            *[
                await client.get_workflow_handle(target_id).fetch_history()
                for target_id in target_ids
            ],
        ]

    for index, (target_id, target_type, driver) in enumerate(
        zip(target_ids, target_types, drivers)
    ):
        expected_payloads = {
            f'"start-{index}"'.encode(),
            f'"signal-{index}-0"'.encode(),
            f'"signal-{index}-1"'.encode(),
        }
        routed = [
            (context, name)
            for context, payload, name in selections
            if payload.data in expected_payloads
        ]
        assert len(routed) == 4
        for context, name in routed:
            assert context.namespace == client.namespace
            assert context.target == StorageDriverWorkflowInfo(
                namespace=client.namespace,
                id=target_id,
                type=target_type,
            )
            assert name == driver.name()
        _assert_stored_payloads_include(driver, expected_payloads)
        for store_context in driver._store_contexts:
            assert store_context.namespace == client.namespace
            assert isinstance(store_context.target, StorageDriverWorkflowInfo)
            assert store_context.target.namespace == client.namespace
            assert store_context.target.id == target_id
            assert store_context.target.type == target_type
        assert driver._retrieve_calls > 0

    assert caller_driver._store_calls > 0
    assert all(
        isinstance(context.target, StorageDriverWorkflowInfo)
        and context.target.id == caller.id
        for context in caller_driver._store_contexts
    )
    retrieve_calls = [driver._retrieve_calls for driver in drivers]
    replayer = Replayer(
        workflows=workflows,
        data_converter=data_converter,
        workflow_runner=UnsandboxedWorkflowRunner(),
    )
    for history in histories:
        await replayer.replay_workflow(history)
    assert all(
        driver._retrieve_calls > previous
        for driver, previous in zip(drivers, retrieve_calls)
    )


# Cloud namespaces created by CI do not have the System Nexus dynamic config.
@pytest.mark.requires_local_server
@pytest.mark.parametrize("use_default_task_queue", [False, True])
async def test_external_workflow_handle_signal_with_start_workflow_uses_system_nexus(
    env: WorkflowEnvironment,
    use_default_task_queue: bool,
):
    if env.supports_time_skipping_v1:
        pytest.skip("Nexus tests don't work with the Java test server")

    codec = RejectOuterSystemNexusCodec()
    interceptor_traces.clear()
    driver = InMemoryTestDriver()
    caller_config = env.client.config()
    caller_config["data_converter"] = dataclasses.replace(
        temporalio.converter.default(),
        payload_codec=codec,
        external_storage=ExternalStorage(
            drivers=[driver],
            payload_size_threshold=1,
        ),
    )
    caller_client = Client(**caller_config)
    caller_task_queue = str(uuid.uuid4())
    handler_task_queue = str(uuid.uuid4())

    caller_worker = Worker(
        caller_client,
        task_queue=caller_task_queue,
        workflows=[ExternalHandleSignalWithStartWorkflowCaller],
        workflow_runner=UnsandboxedWorkflowRunner(),
        interceptors=[TracingWorkflowInterceptor()],
    )

    async with caller_worker:
        result = await caller_client.execute_workflow(
            ExternalHandleSignalWithStartWorkflowCaller.run,
            args=[None if use_default_task_queue else handler_task_queue],
            id=str(uuid.uuid4()),
            task_queue=caller_task_queue,
            execution_timeout=timedelta(seconds=5),
        )

    assert result == "system-nexus-workflow-id"
    assert codec.encode_count >= 5
    _assert_stored_payloads_include(
        driver,
        {
            b'"workflow-input"',
            b'"signal-input"',
            b'"memo-value"',
            b'"summary-value"',
            b'"details-value"',
        },
    )
    _assert_signal_with_start_workflow_interceptor_trace(
        caller_task_queue if use_default_task_queue else handler_task_queue
    )


# Cloud namespaces created by CI do not have the System Nexus dynamic config.
@pytest.mark.requires_local_server
async def test_signal_with_start_uses_target_workflow_serialization_context(
    env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if env.supports_time_skipping_v1:
        pytest.skip("Nexus tests don't work with the Java test server")

    captured_contexts: list[SerializationContext | None] = []
    system_payload_converter_wrap_count = 0
    original_get_payload_converter = nexus_system._get_payload_converter

    def capture_get_payload_converter(
        user_payload_converter: temporalio.converter.PayloadConverter,
        user_failure_converter: temporalio.converter.FailureConverter,
    ) -> temporalio.converter.PayloadConverter:
        nonlocal system_payload_converter_wrap_count
        system_payload_converter_wrap_count += 1
        return original_get_payload_converter(
            user_payload_converter, user_failure_converter
        )

    monkeypatch.setattr(
        nexus_system, "_get_payload_converter", capture_get_payload_converter
    )
    caller_config = env.client.config()
    caller_config["data_converter"] = dataclasses.replace(
        temporalio.converter.default(),
        payload_codec=CaptureSystemNexusPayloadContextCodec(captured_contexts),
    )
    caller_client = Client(**caller_config)
    caller_task_queue = str(uuid.uuid4())
    target_workflow_id = "system-nexus-workflow-id"

    async with Worker(
        caller_client,
        task_queue=caller_task_queue,
        workflows=[ExternalHandleSignalWithStartWorkflowCaller],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ):
        result = await caller_client.execute_workflow(
            ExternalHandleSignalWithStartWorkflowCaller.run,
            args=[str(uuid.uuid4())],
            id=str(uuid.uuid4()),
            task_queue=caller_task_queue,
            execution_timeout=timedelta(seconds=5),
        )

    assert result == target_workflow_id
    assert system_payload_converter_wrap_count >= 2
    assert len(captured_contexts) >= 2
    assert all(
        isinstance(context, WorkflowSerializationContext)
        and context.workflow_id == target_workflow_id
        for context in captured_contexts
    )


@pytest.mark.requires_local_server
@pytest.mark.parametrize("use_operation_context", [True, False])
async def test_signal_with_start_uses_operation_context_for_converter_and_codec(
    env: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
    use_operation_context: bool,
) -> None:
    if env.supports_time_skipping_v1:
        pytest.skip("Nexus tests don't work with the Java test server")

    failure_converter_contexts: list[SerializationContext | None] = []
    original_get_payload_converter = nexus_system._get_payload_converter

    def capture_failure_converter_context(
        internal_payload_converter: temporalio.converter.PayloadConverter,
        user_failure_converter: temporalio.converter.FailureConverter,
    ) -> temporalio.converter.PayloadConverter:
        assert isinstance(user_failure_converter, ContextFailureConverter)
        failure_converter_contexts.append(user_failure_converter.context)
        return original_get_payload_converter(
            internal_payload_converter, user_failure_converter
        )

    monkeypatch.setattr(
        nexus_system,
        "_get_payload_converter",
        capture_failure_converter_context,
    )
    if not use_operation_context:
        monkeypatch.setattr(
            nexus_system,
            "_get_serialization_context",
            lambda _service, _operation, _request: None,
        )

    codec_contexts: list[SerializationContext | None] = []
    payload_converter = ContextPayloadConverterSet()
    caller_config = env.client.config()
    caller_config["data_converter"] = dataclasses.replace(
        temporalio.converter.default(),
        payload_converter_class=cast(type[PayloadConverter], lambda: payload_converter),
        payload_codec=ContextPayloadCodec(codec_contexts),
        failure_converter_class=ContextFailureConverter,
    )
    caller_client = Client(**caller_config)
    caller_task_queue = str(uuid.uuid4())
    target_workflow_id = "system-nexus-workflow-id"

    async with Worker(
        caller_client,
        task_queue=caller_task_queue,
        workflows=[ContextSignalWithStartWorkflowCaller],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ):
        result = await caller_client.execute_workflow(
            ContextSignalWithStartWorkflowCaller.run,
            caller_task_queue,
            id=str(uuid.uuid4()),
            task_queue=caller_task_queue,
            execution_timeout=timedelta(seconds=5),
        )

    assert result == target_workflow_id
    assert len(payload_converter.contexts) >= 2
    assert len(codec_contexts) >= 2
    assert failure_converter_contexts
    if use_operation_context:
        assert all(
            isinstance(context, WorkflowSerializationContext)
            and context.workflow_id == target_workflow_id
            for context in payload_converter.contexts
        ), payload_converter.contexts
        assert all(
            isinstance(context, WorkflowSerializationContext)
            and context.workflow_id == target_workflow_id
            for context in codec_contexts
        ), codec_contexts
        assert all(
            isinstance(context, WorkflowSerializationContext)
            and context.workflow_id == target_workflow_id
            for context in failure_converter_contexts
        ), failure_converter_contexts
    else:
        assert all(context is None for context in payload_converter.contexts)
        assert all(context is None for context in codec_contexts)
        assert all(context is None for context in failure_converter_contexts)
