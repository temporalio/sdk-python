import asyncio
from datetime import timedelta
from uuid import uuid4

import pytest

import temporalio.activity
import temporalio.client
import temporalio.worker
import temporalio.workflow
from temporalio.api.enums.v1 import EventType
from temporalio.api.workflowservice.v1 import DescribeNamespaceRequest


@temporalio.activity.defn
async def increment(value: int) -> int:
    return value + 1


@temporalio.workflow.defn(
    local_execution=temporalio.workflow.LocalExecutionOptions(
        max_local_execution_time=timedelta(seconds=1),
        omit_completed_activity_inputs=True,
    )
)
class LocalExecutionChain:
    @temporalio.workflow.run
    async def run(self, requires_regular_workflow_task: bool) -> int:
        timeout = timedelta(seconds=10)
        value = await temporalio.workflow.execute_activity(
            increment,
            0,
            start_to_close_timeout=timeout,
            allow_local_execution=True,
        )
        await temporalio.workflow.sleep(0.01, allow_local_execution=True)
        for _ in range(2):
            value = await temporalio.workflow.execute_activity(
                increment, value, start_to_close_timeout=timeout
            )
        if requires_regular_workflow_task:
            temporalio.workflow.patched("continuation-fallback")
        return value


@pytest.mark.parametrize(
    ("completion_with_start", "requires_regular_workflow_task", "continuations"),
    [(True, False, 2), (True, True, 1), (False, False, 0)],
    ids=["both-features", "fallback", "worker-opt-out"],
)
async def test_local_execution_with_activity_completion_with_start(
    client: temporalio.client.Client,
    env_type: str,
    completion_with_start: bool,
    requires_regular_workflow_task: bool,
    continuations: int,
) -> None:
    if env_type in ("time-skipping", "time-skipping-v1"):
        pytest.skip(
            "Requires a Temporal server with both Local Execution features enabled"
        )
    namespace = await client.workflow_service.describe_namespace(
        DescribeNamespaceRequest(namespace=client.namespace)
    )
    if not namespace.namespace_info.capabilities.activity_completion_with_start:
        pytest.skip(
            "Requires a Temporal server with both Local Execution features enabled"
        )

    task_queue = f"local-execution-{uuid4()}"
    async with temporalio.worker.Worker(
        client,
        task_queue=task_queue,
        workflows=[LocalExecutionChain],
        activities=[increment],
        activity_completion_with_start=completion_with_start,
    ):
        async with asyncio.timeout(30):
            handle = await client.start_workflow(
                LocalExecutionChain.run,
                requires_regular_workflow_task,
                id=task_queue,
                task_queue=task_queue,
            )
            assert await handle.result() == 3

    history = await handle.fetch_history()
    by_id = {event.event_id: event for event in history.events}
    local_results = [
        by_id[event_id].event_type
        for event in history.events
        if event.HasField("workflow_task_completed_event_attributes")
        for activation in event.workflow_task_completed_event_attributes.sdk_metadata.local_execution_activations
        for event_id in activation.event_ids
    ]
    assert local_results == [
        EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED,
        EventType.EVENT_TYPE_TIMER_FIRED,
    ]

    schedules = [
        event.activity_task_scheduled_event_attributes
        for event in history.events
        if event.HasField("activity_task_scheduled_event_attributes")
    ]
    assert [activity.HasField("input") for activity in schedules] == [False, True, True]

    # Every polled task in this test is offered Local Execution. Tasks written
    # by the combined commit are not, because they already used CompletionWithStart.
    starts = [
        event.workflow_task_started_event_attributes
        for event in history.events
        if event.HasField("workflow_task_started_event_attributes")
    ]
    assert len(starts) == 3
    assert sum(not task.local_timers_and_activities for task in starts) == continuations

    async with asyncio.timeout(30):
        await temporalio.worker.Replayer(
            workflows=[LocalExecutionChain]
        ).replay_workflow(history)
