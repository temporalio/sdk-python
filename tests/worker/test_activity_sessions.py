"""Activity session tests.

Scope tests observe resolved placement on ``StartActivityInput.session_options``
with an interceptor that then clears it, so they need no session worker.
"""

import asyncio
import uuid
from datetime import timedelta

from temporalio import activity, workflow
from temporalio.client import Client
from temporalio.common import (
    ActivitySessionOptions,
    UseWorkflowSession,
)
from temporalio.worker import (
    Interceptor,
    StartActivityInput,
    WorkflowInboundInterceptor,
    WorkflowInterceptorClassInput,
    WorkflowOutboundInterceptor,
)
from tests.helpers import (
    new_worker,
)

IN_SESSION = ActivitySessionOptions(placement=UseWorkflowSession())

# Resolved session options per workflow ID and activity label
resolved_session_options: dict[str, dict[str, ActivitySessionOptions | None]] = {}


@activity.defn
async def session_test_activity(label: str) -> str:
    return label


class RecordSessionInterceptor(Interceptor):
    def workflow_interceptor_class(
        self, input: WorkflowInterceptorClassInput
    ) -> type[WorkflowInboundInterceptor] | None:
        return RecordSessionInboundInterceptor


class RecordSessionInboundInterceptor(WorkflowInboundInterceptor):
    def init(self, outbound: WorkflowOutboundInterceptor) -> None:
        super().init(RecordSessionOutboundInterceptor(outbound))


class RecordSessionOutboundInterceptor(WorkflowOutboundInterceptor):
    def start_activity(self, input: StartActivityInput) -> workflow.ActivityHandle:
        resolved_session_options.setdefault(workflow.info().workflow_id, {})[
            input.args[0]
        ] = input.session_options
        input.session_options = None
        return super().start_activity(input)


async def run_labeled(label: str, task_queue: str | None = None) -> None:
    await workflow.execute_activity(
        session_test_activity,
        label,
        task_queue=task_queue,
        start_to_close_timeout=timedelta(seconds=30),
    )


@workflow.defn
class SessionScopeWorkflow:
    def __init__(self) -> None:
        self._release_task = asyncio.Event()
        self._handlers_done = 0

    @workflow.run
    async def run(self, other_task_queue: str) -> None:
        with workflow.activity_session(IN_SESSION):
            await run_labeled("in_scope")
            await run_labeled(
                "in_scope_explicit_same_queue", workflow.info().task_queue
            )
            await run_labeled("in_scope_other_queue", other_task_queue)
            # A distinct but equal instance, so the test can tell which scope won
            with workflow.activity_session(
                ActivitySessionOptions(placement=UseWorkflowSession())
            ):
                await run_labeled("nested_scope")
            await run_labeled("after_nested_scope")
            task = asyncio.create_task(self._run_after_release())
        await run_labeled("after_scope")
        self._release_task.set()
        await task
        await workflow.wait_condition(lambda: self._handlers_done == 4)

    async def _run_after_release(self) -> None:
        await self._release_task.wait()
        await run_labeled("task_created_in_scope")

    @workflow.signal
    async def unscoped_signal(self) -> None:
        await run_labeled("unscoped_signal")
        self._handlers_done += 1

    @workflow.signal
    async def scoped_signal(self) -> None:
        with workflow.activity_session(IN_SESSION):
            await run_labeled("scoped_signal")
        self._handlers_done += 1

    @workflow.update
    async def unscoped_update(self) -> None:
        await run_labeled("unscoped_update")
        self._handlers_done += 1

    @workflow.update
    async def scoped_update(self) -> None:
        with workflow.activity_session(IN_SESSION):
            await run_labeled("scoped_update")
        self._handlers_done += 1


async def test_activity_session_scope_resolution(client: Client) -> None:
    other_task_queue = f"other-{uuid.uuid4()}"
    async with (
        new_worker(
            client,
            SessionScopeWorkflow,
            activities=[session_test_activity],
            interceptors=[RecordSessionInterceptor()],
        ) as worker,
        new_worker(
            client,
            activities=[session_test_activity],
            task_queue=other_task_queue,
        ),
    ):
        handle = await client.start_workflow(
            SessionScopeWorkflow.run,
            other_task_queue,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        await handle.signal(SessionScopeWorkflow.unscoped_signal)
        await handle.signal(SessionScopeWorkflow.scoped_signal)
        await handle.execute_update(SessionScopeWorkflow.unscoped_update)
        await handle.execute_update(SessionScopeWorkflow.scoped_update)
        await handle.result()

    resolved = resolved_session_options.pop(handle.id)
    assert resolved == {
        "in_scope": IN_SESSION,
        "in_scope_explicit_same_queue": IN_SESSION,
        "in_scope_other_queue": None,
        "nested_scope": IN_SESSION,
        "after_nested_scope": IN_SESSION,
        "after_scope": None,
        "task_created_in_scope": IN_SESSION,
        "unscoped_signal": None,
        "scoped_signal": IN_SESSION,
        "unscoped_update": None,
        "scoped_update": IN_SESSION,
    }
    # The innermost scope wins, and the outer scope is restored after it
    assert resolved["nested_scope"] is not resolved["in_scope"]
    assert resolved["after_nested_scope"] is resolved["in_scope"]
