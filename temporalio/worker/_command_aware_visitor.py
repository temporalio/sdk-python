"""Visitor that sets command context during payload traversal."""

import contextvars
import dataclasses
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Literal

from temporalio.api.enums.v1.command_type_pb2 import CommandType
from temporalio.api.sdk.v1 import EventGroupMarker, UserMetadata
from temporalio.bridge._visitor import PayloadVisitor
from temporalio.bridge._visitor_functions import VisitorFunctions
from temporalio.bridge.proto.workflow_activation.workflow_activation_pb2 import (
    ResolveActivity,
    ResolveChildWorkflowExecution,
    ResolveChildWorkflowExecutionStart,
    ResolveNexusOperation,
    ResolveNexusOperationStart,
    ResolveRequestCancelExternalWorkflow,
    ResolveSignalExternalWorkflow,
    ResolveStreamRead,
)
from temporalio.bridge.proto.workflow_commands.workflow_commands_pb2 import (
    AppendToStream,
    CancelWorkflowExecution,
    CompleteWorkflowExecution,
    ContinueAsNewWorkflowExecution,
    FailWorkflowExecution,
    ScheduleActivity,
    ScheduleLocalActivity,
    ScheduleNexusOperation,
    SignalExternalWorkflowExecution,
    StartChildWorkflowExecution,
    UpdateResponse,
    WorkflowCommand,
)


@dataclass(frozen=True)
class CommandInfo:
    """Information identifying a specific command instance."""

    command_type: CommandType.ValueType
    command_seq: int
    update_protocol_instance_id: str | None = None
    command_field: Literal["user_metadata", "event_group_markers"] | None = None
    """The field of the workflow command itself that holds the payloads, or None
    when they are in the command's attributes."""


current_command_info: contextvars.ContextVar[CommandInfo | None] = (
    contextvars.ContextVar("current_command_info", default=None)
)


class CommandAwarePayloadVisitor(PayloadVisitor):
    """Payload visitor that sets command context during traversal.

    Override methods are explicitly defined for workflow commands and
    activation jobs that have both a 'seq' field and payloads to visit.
    """

    def __init__(
        self,
        *,
        skip_search_attributes: bool = False,
        skip_headers: bool = False,
        concurrency_limit: int = 1,
    ) -> None:
        """Creates a new command-aware payload visitor.

        Args:
            skip_search_attributes: If True, search attributes are not visited.
            skip_headers: If True, headers are not visited.
            concurrency_limit: Maximum number of payload visits that may run
                concurrently during a single call to visit(). Defaults to 1.
        """
        super().__init__(
            skip_search_attributes=skip_search_attributes,
            skip_headers=skip_headers,
            concurrency_limit=concurrency_limit,
        )

    # The Worker runs the codec on Record bodies in a separate step, with no
    # serialization context and no external storage, so this visitor leaves them out.
    async def _visit_coresdk_workflow_commands_AppendToStream(
        self, fs: VisitorFunctions, o: AppendToStream
    ) -> None:
        pass

    async def _visit_coresdk_workflow_activation_ResolveStreamRead(
        self, fs: VisitorFunctions, o: ResolveStreamRead
    ) -> None:
        pass

    # Workflow commands with payloads
    async def _visit_coresdk_workflow_commands_CompleteWorkflowExecution(
        self, fs: VisitorFunctions, o: CompleteWorkflowExecution
    ) -> None:
        with current_command(CommandType.COMMAND_TYPE_COMPLETE_WORKFLOW_EXECUTION, 0):
            await super()._visit_coresdk_workflow_commands_CompleteWorkflowExecution(
                fs, o
            )

    async def _visit_coresdk_workflow_commands_FailWorkflowExecution(
        self, fs: VisitorFunctions, o: FailWorkflowExecution
    ) -> None:
        with current_command(CommandType.COMMAND_TYPE_FAIL_WORKFLOW_EXECUTION, 0):
            await super()._visit_coresdk_workflow_commands_FailWorkflowExecution(fs, o)

    async def _visit_coresdk_workflow_commands_CancelWorkflowExecution(
        self, fs: VisitorFunctions, o: CancelWorkflowExecution
    ) -> None:
        with current_command(CommandType.COMMAND_TYPE_CANCEL_WORKFLOW_EXECUTION, 0):
            await super()._visit_coresdk_workflow_commands_CancelWorkflowExecution(
                fs, o
            )

    async def _visit_coresdk_workflow_commands_ContinueAsNewWorkflowExecution(
        self, fs: VisitorFunctions, o: ContinueAsNewWorkflowExecution
    ) -> None:
        with current_command(
            CommandType.COMMAND_TYPE_CONTINUE_AS_NEW_WORKFLOW_EXECUTION, 0
        ):
            await (
                super()._visit_coresdk_workflow_commands_ContinueAsNewWorkflowExecution(
                    fs, o
                )
            )

    async def _visit_coresdk_workflow_commands_ScheduleActivity(
        self, fs: VisitorFunctions, o: ScheduleActivity
    ) -> None:
        with current_command(CommandType.COMMAND_TYPE_SCHEDULE_ACTIVITY_TASK, o.seq):
            await super()._visit_coresdk_workflow_commands_ScheduleActivity(fs, o)

    async def _visit_coresdk_workflow_commands_ScheduleLocalActivity(
        self, fs: VisitorFunctions, o: ScheduleLocalActivity
    ) -> None:
        with current_command(CommandType.COMMAND_TYPE_SCHEDULE_ACTIVITY_TASK, o.seq):
            await super()._visit_coresdk_workflow_commands_ScheduleLocalActivity(fs, o)

    async def _visit_coresdk_workflow_commands_StartChildWorkflowExecution(
        self, fs: VisitorFunctions, o: StartChildWorkflowExecution
    ) -> None:
        with current_command(
            CommandType.COMMAND_TYPE_START_CHILD_WORKFLOW_EXECUTION, o.seq
        ):
            await super()._visit_coresdk_workflow_commands_StartChildWorkflowExecution(
                fs, o
            )

    async def _visit_coresdk_workflow_commands_SignalExternalWorkflowExecution(
        self, fs: VisitorFunctions, o: SignalExternalWorkflowExecution
    ) -> None:
        with current_command(
            CommandType.COMMAND_TYPE_SIGNAL_EXTERNAL_WORKFLOW_EXECUTION, o.seq
        ):
            await super()._visit_coresdk_workflow_commands_SignalExternalWorkflowExecution(
                fs, o
            )

    async def _visit_coresdk_workflow_commands_ScheduleNexusOperation(
        self, fs: VisitorFunctions, o: ScheduleNexusOperation
    ) -> None:
        with current_command(CommandType.COMMAND_TYPE_SCHEDULE_NEXUS_OPERATION, o.seq):
            await super()._visit_coresdk_workflow_commands_ScheduleNexusOperation(fs, o)

    async def _visit_coresdk_workflow_commands_UpdateResponse(
        self, fs: VisitorFunctions, o: UpdateResponse
    ) -> None:
        # Updates have no sequence number, so they're identified by protocol instance ID
        with current_command(
            CommandType.COMMAND_TYPE_PROTOCOL_MESSAGE,
            0,
            update_protocol_instance_id=o.protocol_instance_id,
        ):
            await super()._visit_coresdk_workflow_commands_UpdateResponse(fs, o)

    async def _visit_coresdk_workflow_commands_WorkflowCommand(
        self, fs: VisitorFunctions, o: WorkflowCommand
    ) -> None:
        if o.HasField("schedule_nexus_operation"):
            command_type = CommandType.COMMAND_TYPE_SCHEDULE_NEXUS_OPERATION
            command_seq = o.schedule_nexus_operation.seq
        elif o.HasField("start_child_workflow_execution"):
            command_type = CommandType.COMMAND_TYPE_START_CHILD_WORKFLOW_EXECUTION
            command_seq = o.start_child_workflow_execution.seq
        else:
            await super()._visit_coresdk_workflow_commands_WorkflowCommand(fs, o)
            return
        with current_command(command_type, command_seq):
            await super()._visit_coresdk_workflow_commands_WorkflowCommand(fs, o)

    async def _visit_temporal_api_sdk_v1_UserMetadata(
        self, fs: VisitorFunctions, o: UserMetadata
    ) -> None:
        with _command_field("user_metadata"):
            await super()._visit_temporal_api_sdk_v1_UserMetadata(fs, o)

    async def _visit_temporal_api_sdk_v1_EventGroupMarker(
        self, fs: VisitorFunctions, o: EventGroupMarker
    ) -> None:
        with _command_field("event_group_markers"):
            await super()._visit_temporal_api_sdk_v1_EventGroupMarker(fs, o)

    # Workflow activation jobs with payloads
    async def _visit_coresdk_workflow_activation_ResolveActivity(
        self, fs: VisitorFunctions, o: ResolveActivity
    ) -> None:
        with current_command(CommandType.COMMAND_TYPE_SCHEDULE_ACTIVITY_TASK, o.seq):
            await super()._visit_coresdk_workflow_activation_ResolveActivity(fs, o)

    async def _visit_coresdk_workflow_activation_ResolveChildWorkflowExecutionStart(
        self, fs: VisitorFunctions, o: ResolveChildWorkflowExecutionStart
    ) -> None:
        with current_command(
            CommandType.COMMAND_TYPE_START_CHILD_WORKFLOW_EXECUTION, o.seq
        ):
            await super()._visit_coresdk_workflow_activation_ResolveChildWorkflowExecutionStart(
                fs, o
            )

    async def _visit_coresdk_workflow_activation_ResolveChildWorkflowExecution(
        self, fs: VisitorFunctions, o: ResolveChildWorkflowExecution
    ) -> None:
        with current_command(
            CommandType.COMMAND_TYPE_START_CHILD_WORKFLOW_EXECUTION, o.seq
        ):
            await super()._visit_coresdk_workflow_activation_ResolveChildWorkflowExecution(
                fs, o
            )

    async def _visit_coresdk_workflow_activation_ResolveSignalExternalWorkflow(
        self, fs: VisitorFunctions, o: ResolveSignalExternalWorkflow
    ) -> None:
        with current_command(
            CommandType.COMMAND_TYPE_SIGNAL_EXTERNAL_WORKFLOW_EXECUTION, o.seq
        ):
            await super()._visit_coresdk_workflow_activation_ResolveSignalExternalWorkflow(
                fs, o
            )

    async def _visit_coresdk_workflow_activation_ResolveRequestCancelExternalWorkflow(
        self, fs: VisitorFunctions, o: ResolveRequestCancelExternalWorkflow
    ) -> None:
        with current_command(
            CommandType.COMMAND_TYPE_REQUEST_CANCEL_EXTERNAL_WORKFLOW_EXECUTION, o.seq
        ):
            await super()._visit_coresdk_workflow_activation_ResolveRequestCancelExternalWorkflow(
                fs, o
            )

    async def _visit_coresdk_workflow_activation_ResolveNexusOperationStart(
        self, fs: VisitorFunctions, o: ResolveNexusOperationStart
    ) -> None:
        with current_command(CommandType.COMMAND_TYPE_SCHEDULE_NEXUS_OPERATION, o.seq):
            await super()._visit_coresdk_workflow_activation_ResolveNexusOperationStart(
                fs, o
            )

    async def _visit_coresdk_workflow_activation_ResolveNexusOperation(
        self, fs: VisitorFunctions, o: ResolveNexusOperation
    ) -> None:
        with current_command(CommandType.COMMAND_TYPE_SCHEDULE_NEXUS_OPERATION, o.seq):
            await super()._visit_coresdk_workflow_activation_ResolveNexusOperation(
                fs, o
            )


@contextmanager
def current_command(
    command_type: CommandType.ValueType,
    command_seq: int,
    *,
    update_protocol_instance_id: str | None = None,
) -> Iterator[None]:
    """Context manager for setting command info."""
    token = current_command_info.set(
        CommandInfo(
            command_type=command_type,
            command_seq=command_seq,
            update_protocol_instance_id=update_protocol_instance_id,
        )
    )
    try:
        yield
    finally:
        if token:
            current_command_info.reset(token)


@contextmanager
def _command_field(
    field: Literal["user_metadata", "event_group_markers"],
) -> Iterator[None]:
    info = current_command_info.get()
    if info is None:
        yield
        return
    token = current_command_info.set(dataclasses.replace(info, command_field=field))
    try:
        yield
    finally:
        current_command_info.reset(token)
