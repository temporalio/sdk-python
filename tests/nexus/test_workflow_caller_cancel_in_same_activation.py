import uuid
from datetime import timedelta

import nexusrpc.handler
import pytest

from temporalio import nexus, workflow
from temporalio._workflow_context import _WorkflowLogicFlag
from temporalio.api.enums.v1 import EventType
from temporalio.client import Client, WorkflowFailureError
from temporalio.exceptions import CancelledError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker
from tests.helpers import assert_event_subsequence, new_worker
from tests.helpers.nexus import make_nexus_endpoint_name
from tests.worker.test_workflow import CustomWorkflowRunner, WaitForCancelWorkflow

# Cloud CI's namespace credentials cannot manage Nexus endpoints.
# See https://github.com/temporalio/sdk-python/issues/1704.
pytestmark = pytest.mark.requires_local_server


@nexusrpc.handler.service_handler
class WaitForCancelService:
    @nexus.workflow_run_operation
    async def wait_for_cancel(
        self, ctx: nexus.WorkflowRunOperationContext, workflow_id: str
    ) -> nexus.WorkflowHandle[None]:
        return await ctx.start_workflow(WaitForCancelWorkflow.run, id=workflow_id)


@workflow.defn
class CompleteOnSignalOperationWorkflow:
    def __init__(self) -> None:
        self._finish = False

    @workflow.run
    async def run(self) -> str:
        await workflow.wait_condition(lambda: self._finish)
        return "operation complete"

    @workflow.signal
    def finish(self) -> None:
        self._finish = True


@nexusrpc.handler.service_handler
class CompleteOnSignalService:
    @nexus.workflow_run_operation
    async def complete_on_signal(
        self, ctx: nexus.WorkflowRunOperationContext, workflow_id: str
    ) -> nexus.WorkflowHandle[str]:
        return await ctx.start_workflow(
            CompleteOnSignalOperationWorkflow.run, id=workflow_id
        )


def _caller_worker(
    client: Client,
    workflow_class: type,
    task_queue: str,
    runner: CustomWorkflowRunner,
    flag: _WorkflowLogicFlag | None,
) -> Worker:
    worker = new_worker(
        client,
        workflow_class,
        task_queue=task_queue,
        workflow_runner=runner,
        # Keep tasks on the normal queue, which the next worker polls.
        max_cached_workflows=0,
    )
    if flag is not None:
        worker._set_default_workflow_logic_flag(flag, enabled=True)
    return worker


@workflow.defn
class CancelAtOperationStartWorkflow:
    @workflow.run
    async def run(self, endpoint: str) -> None:
        nexus_client = workflow.create_nexus_client(
            service=WaitForCancelService, endpoint=endpoint
        )
        await nexus_client.start_operation(
            WaitForCancelService.wait_for_cancel,
            f"{workflow.info().workflow_id}-operation",
        )


@pytest.mark.parametrize(
    ("flag", "operation_cancel_requested"),
    [
        pytest.param(None, True, id="no-flag"),
        pytest.param(
            _WorkflowLogicFlag.PROCESS_WORKFLOW_ACTIVATION_JOBS_AS_SINGLE_BATCH,
            False,
            id="original-single-batch",
        ),
        pytest.param(
            _WorkflowLogicFlag.APPLY_ACTIVATION_JOBS_BEFORE_RUNNING_TASKS,
            True,
            id="batching-with-task-cancellation",
        ),
    ],
)
async def test_workflow_cancel_and_operation_start_in_same_activation(
    env: WorkflowEnvironment,
    flag: _WorkflowLogicFlag | None,
    operation_cancel_requested: bool,
) -> None:
    if env.supports_time_skipping_v1:
        pytest.skip("Nexus tests don't work with time-skipping server")

    caller_task_queue = str(uuid.uuid4())
    handler_task_queue = str(uuid.uuid4())
    endpoint = make_nexus_endpoint_name(handler_task_queue)
    await env.create_nexus_endpoint(endpoint, handler_task_queue)
    runner = CustomWorkflowRunner()

    handle = await env.client.start_workflow(
        CancelAtOperationStartWorkflow.run,
        endpoint,
        id=f"workflow-{uuid.uuid4()}",
        task_queue=caller_task_queue,
    )
    async with _caller_worker(
        env.client, CancelAtOperationStartWorkflow, caller_task_queue, runner, flag
    ):
        await assert_event_subsequence(
            handle, [EventType.EVENT_TYPE_NEXUS_OPERATION_SCHEDULED]
        )

    # The operation starts only after the caller worker stops, so the start
    # and the cancellation reach the caller in one activation.
    async with new_worker(
        env.client,
        WaitForCancelWorkflow,
        task_queue=handler_task_queue,
        nexus_service_handlers=[WaitForCancelService()],
    ):
        await assert_event_subsequence(
            handle, [EventType.EVENT_TYPE_NEXUS_OPERATION_STARTED]
        )
        await handle.cancel()
        async with _caller_worker(
            env.client, CancelAtOperationStartWorkflow, caller_task_queue, runner, flag
        ):
            with pytest.raises(WorkflowFailureError) as err:
                await handle.result()
            assert isinstance(err.value.cause, CancelledError)

    if flag is not None:
        assert any(
            flag in completion.successful.used_internal_flags
            for _, completion in runner._pairs
        )
    assert any(
        {"resolve_nexus_operation_start", "cancel_workflow"}.issubset(
            {job.WhichOneof("variant") for job in activation.jobs}
        )
        for activation, _ in runner._pairs
    )
    history = await handle.fetch_history()
    assert (
        any(
            event.event_type == EventType.EVENT_TYPE_NEXUS_OPERATION_CANCEL_REQUESTED
            for event in history.events
        )
        is operation_cancel_requested
    )
    await Replayer(workflows=[CancelAtOperationStartWorkflow]).replay_workflow(history)


@workflow.defn
class CancelAtOperationCompletionWorkflow:
    @workflow.run
    async def run(self, endpoint: str) -> str:
        nexus_client = workflow.create_nexus_client(
            service=CompleteOnSignalService, endpoint=endpoint
        )
        handle = await nexus_client.start_operation(
            CompleteOnSignalService.complete_on_signal,
            f"{workflow.info().workflow_id}-operation",
        )
        return await handle


@pytest.mark.parametrize(
    "flag",
    [
        pytest.param(None, id="no-flag"),
        pytest.param(
            _WorkflowLogicFlag.PROCESS_WORKFLOW_ACTIVATION_JOBS_AS_SINGLE_BATCH,
            id="original-single-batch",
        ),
        pytest.param(
            _WorkflowLogicFlag.APPLY_ACTIVATION_JOBS_BEFORE_RUNNING_TASKS,
            id="batching-with-task-cancellation",
        ),
    ],
)
async def test_workflow_cancel_and_operation_completion_in_same_activation(
    env: WorkflowEnvironment, flag: _WorkflowLogicFlag | None
) -> None:
    if env.supports_time_skipping_v1:
        pytest.skip("Nexus tests don't work with time-skipping server")

    caller_task_queue = str(uuid.uuid4())
    handler_task_queue = str(uuid.uuid4())
    endpoint = make_nexus_endpoint_name(handler_task_queue)
    await env.create_nexus_endpoint(endpoint, handler_task_queue)
    runner = CustomWorkflowRunner()

    async with new_worker(
        env.client,
        CompleteOnSignalOperationWorkflow,
        task_queue=handler_task_queue,
        nexus_service_handlers=[CompleteOnSignalService()],
    ):
        handle = await env.client.start_workflow(
            CancelAtOperationCompletionWorkflow.run,
            endpoint,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=caller_task_queue,
        )
        async with _caller_worker(
            env.client,
            CancelAtOperationCompletionWorkflow,
            caller_task_queue,
            runner,
            flag,
        ):
            # The caller must wait for the result, not for the start.
            await assert_event_subsequence(
                handle,
                [
                    EventType.EVENT_TYPE_NEXUS_OPERATION_STARTED,
                    EventType.EVENT_TYPE_WORKFLOW_TASK_COMPLETED,
                ],
            )

        # The operation completes while no caller worker runs, so the result
        # and the cancellation reach the caller in one activation.
        await env.client.get_workflow_handle(f"{handle.id}-operation").signal(
            CompleteOnSignalOperationWorkflow.finish
        )
        # A server callback delivers the completion to the caller.
        await assert_event_subsequence(
            handle,
            [EventType.EVENT_TYPE_NEXUS_OPERATION_COMPLETED],
            timeout=timedelta(seconds=10),
        )
        await handle.cancel()
        async with _caller_worker(
            env.client,
            CancelAtOperationCompletionWorkflow,
            caller_task_queue,
            runner,
            flag,
        ):
            if flag is None:
                # Legacy cancellation handling lets the completed operation win.
                assert await handle.result() == "operation complete"
            else:
                with pytest.raises(WorkflowFailureError) as err:
                    await handle.result()
                assert isinstance(err.value.cause, CancelledError)

    if flag is not None:
        assert any(
            flag in completion.successful.used_internal_flags
            for _, completion in runner._pairs
        )
    assert any(
        {"resolve_nexus_operation", "cancel_workflow"}.issubset(
            {job.WhichOneof("variant") for job in activation.jobs}
        )
        for activation, _ in runner._pairs
    )
    await Replayer(workflows=[CancelAtOperationCompletionWorkflow]).replay_workflow(
        await handle.fetch_history()
    )
