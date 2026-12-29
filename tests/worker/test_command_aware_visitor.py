"""Test that CommandAwarePayloadVisitor handles all commands with seq fields that have payloads."""

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any, cast

import temporalio.api.common.v1
import temporalio.api.failure.v1
import temporalio.converter
from temporalio.api.common.v1 import Payload
from temporalio.api.sdk.v1 import EventGroupMarker, UserMetadata
from temporalio.bridge._visitor import PayloadVisitor
from temporalio.bridge._visitor_functions import PayloadSequence, VisitorFunctions
from temporalio.bridge.proto.workflow_activation import workflow_activation_pb2
from temporalio.bridge.proto.workflow_commands import workflow_commands_pb2
from temporalio.bridge.proto.workflow_completion import workflow_completion_pb2
from temporalio.converter import (
    StorageDriverNexusInfo,
    StorageDriverWorkflowInfo,
    WorkflowSerializationContext,
)
from temporalio.nexus.system import TEMPORAL_SYSTEM_ENDPOINT
from temporalio.worker._command_aware_visitor import (
    CommandAwarePayloadVisitor,
    current_command_info,
)
from temporalio.worker._workflow_instance import _WorkflowInstanceImpl


def test_command_aware_visitor_has_methods_for_all_seq_protos_with_payloads():
    """Verify CommandAwarePayloadVisitor has methods for all protos with seq fields that have payloads.

    We only override methods when the base class has a visitor method (i.e., there are payloads to visit).
    Commands without payloads don't need overrides since there's nothing to visit.
    """
    # Find all protos with seq
    command_protos = list(_get_workflow_command_protos_with_seq())
    job_protos = list(_get_workflow_activation_job_protos_with_seq())
    assert command_protos, "Should find workflow commands with seq"
    assert job_protos, "Should find workflow activation jobs with seq"

    # Check workflow commands - only ones with payloads need overrides
    commands_missing = []
    commands_with_payloads = []
    for proto_class in command_protos:
        method_name = f"_visit_coresdk_workflow_commands_{proto_class.__name__}"
        # Only check if base class has this visitor (meaning there are payloads)
        if hasattr(PayloadVisitor, method_name):
            commands_with_payloads.append(proto_class.__name__)
            # Check if CommandAwarePayloadVisitor has its own override (not just inherited)
            if method_name not in CommandAwarePayloadVisitor.__dict__:
                commands_missing.append(proto_class.__name__)

    # Check workflow activation jobs - only ones with payloads need overrides
    jobs_missing = []
    jobs_with_payloads = []
    for proto_class in job_protos:
        method_name = f"_visit_coresdk_workflow_activation_{proto_class.__name__}"
        # Only check if base class has this visitor (meaning there are payloads)
        if hasattr(PayloadVisitor, method_name):
            jobs_with_payloads.append(proto_class.__name__)
            # Check if CommandAwarePayloadVisitor has its own override (not just inherited)
            if method_name not in CommandAwarePayloadVisitor.__dict__:
                jobs_missing.append(proto_class.__name__)

    errors = []
    if commands_missing:
        errors.append(
            f"Missing visitor methods for commands with seq and payloads: {commands_missing}\n"
            f"Add methods to CommandAwarePayloadVisitor for these commands."
        )
    if jobs_missing:
        errors.append(
            f"Missing visitor methods for activation jobs with seq and payloads: {jobs_missing}\n"
            f"Add methods to CommandAwarePayloadVisitor for these jobs."
        )

    assert not errors, "\n".join(errors)

    # Verify we found the expected commands/jobs with payloads
    assert len(commands_with_payloads) > 0, "Should find commands with payloads"
    assert len(jobs_with_payloads) > 0, "Should find activation jobs with payloads"

    # Sanity check: we should have fewer overrides than total protos with seq
    # (because some don't have payloads)
    assert len(commands_with_payloads) < len(command_protos), (
        "Should have some commands without payloads"
    )
    # All activation jobs have payloads except FireTimer and ResolveStreamFlush
    assert len(jobs_with_payloads) == len(job_protos) - 2, (
        "Should have exactly two activation jobs without payloads "
        "(FireTimer and ResolveStreamFlush)"
    )


async def test_command_aware_visitor_leaves_out_record_bodies():
    recorder = await _visit(
        _workflow_instance(),
        _command(
            b"append-summary",
            append_to_stream=workflow_commands_pb2.AppendToStream(
                seq=1, bodies=[Payload(data=b"body")]
            ),
        ),
    )
    assert recorder.targets.keys() == {b"append-summary"}

    activation = workflow_activation_pb2.WorkflowActivation()
    read = activation.jobs.add().resolve_stream_read
    read.records.records.add(body=Payload(data=b"body"))
    recorder = _ContextRecorder(_workflow_instance())
    await CommandAwarePayloadVisitor().visit(recorder, activation)
    assert not recorder.targets


def _get_workflow_command_protos_with_seq() -> Iterator[type[Any]]:
    """Get concrete classes of all workflow command protos with a seq field."""
    for descriptor in workflow_commands_pb2.DESCRIPTOR.message_types_by_name.values():
        if "seq" in descriptor.fields_by_name:
            yield getattr(descriptor, "_concrete_class")


def _get_workflow_activation_job_protos_with_seq() -> Iterator[type[Any]]:
    """Get concrete classes of all workflow activation job protos with a seq field."""
    for descriptor in workflow_activation_pb2.DESCRIPTOR.message_types_by_name.values():
        if "seq" in descriptor.fields_by_name:
            yield getattr(descriptor, "_concrete_class")


class _ContextRecorder(VisitorFunctions):
    """Records the storage target and serialization context of each payload, keyed by its data."""

    def __init__(self, instance: _WorkflowInstanceImpl) -> None:
        self._instance = instance
        self.targets: dict[bytes, Any] = {}
        self.contexts: dict[bytes, Any] = {}

    async def visit_payload(self, payload: Payload) -> None:
        info = current_command_info.get()
        self.targets[payload.data] = _WorkflowInstanceImpl.get_external_store_context(
            self._instance, info
        ).target
        if not payload.data.startswith(b"system-"):
            self.contexts[payload.data] = (
                _WorkflowInstanceImpl.get_serialization_context(self._instance, info)
            )

    async def visit_payloads(self, payloads: PayloadSequence) -> None:
        for payload in payloads:
            await self.visit_payload(payload)


def _workflow_instance(**overrides: Any) -> _WorkflowInstanceImpl:
    def input(**fields: Any) -> SimpleNamespace:
        return SimpleNamespace(_input=SimpleNamespace(**fields))

    instance = SimpleNamespace(
        _info=SimpleNamespace(
            namespace="caller-namespace",
            workflow_id="caller-id",
            run_id="caller-run",
            workflow_type="CallerWorkflow",
            parent=None,
            continued_run_id=None,
        ),
        _pending_activities={},
        _pending_child_workflows={
            3: input(id="child-id", workflow="ChildWorkflow"),
        },
        _pending_external_signals={4: (None, "signaled-id")},
        _pending_nexus_operations={
            1: input(
                endpoint="my-endpoint", service="MyService", operation_name="my_op"
            ),
            2: input(
                endpoint=TEMPORAL_SYSTEM_ENDPOINT,
                service="UntargetedService",
                operation_name="untargeted_op",
                input=None,
            ),
            5: input(
                endpoint=TEMPORAL_SYSTEM_ENDPOINT,
                service="temporal.api.workflowservice.v1.WorkflowService",
                operation_name="SignalWithStartWorkflowExecution",
                input=SimpleNamespace(
                    namespace="destination-namespace",
                    id="destination-id",
                    workflow="DestinationWorkflow",
                ),
            ),
        },
        _nexus_serialization_context=None,
        _nexus_update_contexts={},
    )
    for name, value in overrides.items():
        setattr(instance, name, value)
    return cast(_WorkflowInstanceImpl, cast(object, instance))


def _command(summary: bytes, **variant: Any) -> workflow_commands_pb2.WorkflowCommand:
    return workflow_commands_pb2.WorkflowCommand(
        user_metadata=UserMetadata(summary=Payload(data=summary)), **variant
    )


async def _visit(
    instance: _WorkflowInstanceImpl,
    *commands: workflow_commands_pb2.WorkflowCommand,
) -> _ContextRecorder:
    completion = workflow_completion_pb2.WorkflowActivationCompletion()
    completion.successful.commands.extend(commands)
    recorder = _ContextRecorder(instance)
    await CommandAwarePayloadVisitor().visit(recorder, completion)
    return recorder


async def test_workflow_command_payloads_get_their_command_storage_target():
    nexus_target = StorageDriverNexusInfo(
        endpoint="my-endpoint", service="MyService", operation="my_op"
    )
    caller = StorageDriverWorkflowInfo(
        namespace="caller-namespace",
        id="caller-id",
        run_id="caller-run",
        type="CallerWorkflow",
    )
    child = StorageDriverWorkflowInfo(
        namespace="caller-namespace", id="child-id", type="ChildWorkflow"
    )
    nexus_command = _command(
        b"nexus-summary",
        schedule_nexus_operation=workflow_commands_pb2.ScheduleNexusOperation(
            seq=1,
            endpoint="my-endpoint",
            service="MyService",
            operation="my_op",
            input=Payload(data=b"nexus-input"),
        ),
    )
    nexus_command.event_group_markers.append(
        EventGroupMarker(
            label=EventGroupMarker.Label(label=Payload(data=b"nexus-marker"))
        )
    )
    child_command = _command(
        b"child-summary",
        start_child_workflow_execution=workflow_commands_pb2.StartChildWorkflowExecution(
            seq=3,
            workflow_id="child-id",
            workflow_type="ChildWorkflow",
            input=[Payload(data=b"child-input")],
        ),
    )
    child_command.event_group_markers.append(
        EventGroupMarker(
            label=EventGroupMarker.Label(label=Payload(data=b"child-marker"))
        )
    )
    recorder = await _visit(
        _workflow_instance(),
        nexus_command,
        _command(
            b"system-summary",
            schedule_nexus_operation=workflow_commands_pb2.ScheduleNexusOperation(
                seq=2,
                endpoint=TEMPORAL_SYSTEM_ENDPOINT,
                service="UntargetedService",
                operation="untargeted_op",
                input=Payload(data=b"system-input"),
            ),
        ),
        _command(
            b"system-signal-with-start-summary",
            schedule_nexus_operation=workflow_commands_pb2.ScheduleNexusOperation(
                seq=5,
                endpoint=TEMPORAL_SYSTEM_ENDPOINT,
                service="temporal.api.workflowservice.v1.WorkflowService",
                operation="SignalWithStartWorkflowExecution",
                input=Payload(data=b"system-signal-with-start-input"),
            ),
        ),
        child_command,
        _command(
            b"signal-summary",
            signal_external_workflow_execution=workflow_commands_pb2.SignalExternalWorkflowExecution(
                seq=4, args=[Payload(data=b"signal-input")]
            ),
        ),
    )

    assert recorder.targets == {
        b"nexus-summary": caller,
        b"nexus-marker": caller,
        b"nexus-input": nexus_target,
        b"system-summary": caller,
        b"system-input": caller,
        b"system-signal-with-start-summary": caller,
        b"system-signal-with-start-input": StorageDriverWorkflowInfo(
            namespace="destination-namespace",
            id="destination-id",
            type="DestinationWorkflow",
        ),
        b"child-summary": child,
        b"child-marker": caller,
        b"child-input": child,
        b"signal-summary": caller,
        b"signal-input": StorageDriverWorkflowInfo(
            namespace="caller-namespace", id="signaled-id"
        ),
    }
    # Retargeting doesn't change how the payloads are encoded
    caller_context = WorkflowSerializationContext(
        namespace="caller-namespace", workflow_id="caller-id"
    )
    nexus_context = temporalio.converter.NexusSerializationContext(
        endpoint="my-endpoint", service="MyService", operation="my_op"
    )
    assert recorder.contexts[b"nexus-summary"] == nexus_context
    assert recorder.contexts[b"nexus-marker"] == nexus_context
    assert recorder.contexts[b"nexus-input"] == nexus_context
    assert recorder.contexts[b"child-summary"] == caller_context
    assert recorder.contexts[b"child-marker"] == caller_context
    assert recorder.contexts[b"child-input"] == WorkflowSerializationContext(
        namespace="caller-namespace", workflow_id="child-id"
    )


async def test_outcomes_returned_to_a_nexus_caller_get_the_nexus_storage_target():
    started_context = temporalio.converter.NexusSerializationContext(
        endpoint="started-endpoint", service="StartService", operation="start_op"
    )
    update_context = temporalio.converter.NexusSerializationContext(
        endpoint="update-endpoint", service="UpdateService", operation="update_op"
    )
    instance = _workflow_instance(
        _nexus_serialization_context=started_context,
        _nexus_update_contexts={"update-1": update_context},
    )

    completed = await _visit(
        instance,
        workflow_commands_pb2.WorkflowCommand(
            complete_workflow_execution=workflow_commands_pb2.CompleteWorkflowExecution(
                result=Payload(data=b"result")
            )
        ),
        workflow_commands_pb2.WorkflowCommand(
            update_response=workflow_commands_pb2.UpdateResponse(
                protocol_instance_id="update-1",
                completed=Payload(data=b"update-result"),
            )
        ),
        workflow_commands_pb2.WorkflowCommand(
            update_response=workflow_commands_pb2.UpdateResponse(
                protocol_instance_id="update-2",
                completed=Payload(data=b"other-update-result"),
            )
        ),
    )
    failed = await _visit(
        instance,
        workflow_commands_pb2.WorkflowCommand(
            fail_workflow_execution=workflow_commands_pb2.FailWorkflowExecution(
                failure=temporalio.api.failure.v1.Failure(
                    application_failure_info=temporalio.api.failure.v1.ApplicationFailureInfo(
                        details=temporalio.api.common.v1.Payloads(
                            payloads=[Payload(data=b"failure-detail")]
                        )
                    )
                )
            )
        ),
    )

    started_target = StorageDriverNexusInfo(
        endpoint="started-endpoint", service="StartService", operation="start_op"
    )
    assert completed.targets == {
        b"result": started_target,
        b"update-result": StorageDriverNexusInfo(
            endpoint="update-endpoint", service="UpdateService", operation="update_op"
        ),
        b"other-update-result": StorageDriverWorkflowInfo(
            namespace="caller-namespace",
            id="caller-id",
            run_id="caller-run",
            type="CallerWorkflow",
        ),
    }
    assert failed.targets == {b"failure-detail": started_target}
