import asyncio
import uuid
from datetime import timedelta

import pytest

from temporalio import activity, workflow
from temporalio.api.enums.v1 import EventType
from temporalio.api.workflowservice.v1 import (
    DescribeNamespaceRequest,
    GetSystemInfoRequest,
    ListWorkersRequest,
)
from temporalio.runtime import Runtime, TelemetryConfig
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import PollerBehaviorSimpleMaximum, Replayer, Worker
from tests.helpers import assert_eventually


@activity.defn
async def speculative_echo(value: str) -> str:
    return value


@workflow.defn
class SpeculativeExecutionWarmup:
    @workflow.run
    async def run(self) -> None:
        pass


@workflow.defn
class SpeculativeExecutionWorkflow:
    @workflow.run
    async def run(self, value: str) -> str:
        result = await workflow.execute_activity(
            speculative_echo,
            value,
            start_to_close_timeout=timedelta(seconds=5),
            try_execute_locally=True,
        )
        await workflow.sleep(3, try_execute_locally=True)
        return result


@pytest.mark.requires_local_server
async def test_speculative_execution_options(env: WorkflowEnvironment):
    capabilities = (
        await env.client.workflow_service.get_system_info(GetSystemInfoRequest())
    ).capabilities
    if not capabilities.workflow_commands_and_events:
        pytest.skip("Server does not support ordered Workflow Task completions")
    namespace_info = (
        await env.client.workflow_service.describe_namespace(
            DescribeNamespaceRequest(namespace=env.client.namespace)
        )
    ).namespace_info
    if not (
        namespace_info.capabilities.worker_heartbeats
        and namespace_info.capabilities.worker_commands
    ):
        pytest.skip("Workflow Task leases require worker heartbeats and commands")

    client = await env.connect_client(
        runtime=Runtime(
            telemetry=TelemetryConfig(),
            worker_heartbeat_interval=timedelta(seconds=1),
        )
    )
    task_queue = str(uuid.uuid4())
    async with Worker(
        client,
        task_queue=task_queue,
        workflows=[SpeculativeExecutionWarmup, SpeculativeExecutionWorkflow],
        activities=[speculative_echo],
        max_cached_workflows=0,
        workflow_task_poller_behavior=PollerBehaviorSimpleMaximum(maximum=1),
        use_workflow_task_lease=True,
        omit_completed_speculative_activity_inputs=True,
    ):

        async def assert_heartbeat() -> None:
            response = await client.workflow_service.list_workers(
                ListWorkersRequest(
                    namespace=client.namespace, query=f'TaskQueue = "{task_queue}"'
                )
            )
            assert any(
                info.worker_heartbeat.task_queue == task_queue
                for info in response.workers_info
            )

        await assert_eventually(assert_heartbeat)
        # The first long poll may have started before the worker could advertise
        # leases. Consume it before starting the Workflow under test.
        await client.execute_workflow(
            SpeculativeExecutionWarmup.run,
            id=str(uuid.uuid4()),
            task_queue=task_queue,
        )
        handle = await client.start_workflow(
            SpeculativeExecutionWorkflow.run,
            "original input",
            id=str(uuid.uuid4()),
            task_queue=task_queue,
            task_timeout=timedelta(seconds=2),
        )
        assert await asyncio.wait_for(handle.result(), timeout=15) == "original input"
        history = await handle.fetch_history()

    events = history.events
    scheduled = next(
        event
        for event in events
        if event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED
    )
    assert not scheduled.activity_task_scheduled_event_attributes.HasField("input")
    assert [
        event.event_type
        for event in events
        if event.event_type
        in (
            EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED,
            EventType.EVENT_TYPE_TIMER_FIRED,
            EventType.EVENT_TYPE_WORKFLOW_TASK_COMPLETED,
            EventType.EVENT_TYPE_WORKFLOW_TASK_TIMED_OUT,
        )
    ] == [
        EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED,
        EventType.EVENT_TYPE_TIMER_FIRED,
        EventType.EVENT_TYPE_WORKFLOW_TASK_COMPLETED,
    ]
    await Replayer(workflows=[SpeculativeExecutionWorkflow]).replay_workflow(history)
