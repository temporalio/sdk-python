import asyncio
import uuid
from contextlib import suppress
from datetime import timedelta

import pytest

from temporalio import activity, workflow
from temporalio.api.enums.v1 import EventType
from temporalio.api.workflowservice.v1 import (
    DescribeNamespaceRequest,
    GetSystemInfoRequest,
)
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker


@activity.defn
async def speculative_echo(value: str) -> str:
    return value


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


async def require_lease_support(env: WorkflowEnvironment) -> None:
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


@pytest.mark.requires_local_server
async def test_speculative_execution_options(env: WorkflowEnvironment):
    await require_lease_support(env)
    client = env.client
    task_queue = str(uuid.uuid4())
    handle = await client.start_workflow(
        SpeculativeExecutionWorkflow.run,
        "original input",
        id=str(uuid.uuid4()),
        task_queue=task_queue,
        task_timeout=timedelta(seconds=2),
    )
    async with Worker(
        client,
        task_queue=task_queue,
        workflows=[SpeculativeExecutionWorkflow],
        activities=[speculative_echo],
        use_workflow_task_lease=True,
        omit_completed_speculative_activity_inputs=True,
    ):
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


@workflow.defn
class SignalCheckpointWorkflow:
    def __init__(self) -> None:
        self.received: list[int] = []

    @workflow.signal
    def wake(self, number: int) -> None:
        self.received.append(number)

    @workflow.run
    async def run(self, rounds: int) -> list[int]:
        for number in range(rounds):
            await workflow.execute_activity(
                "lease_signal_probe",
                args=["ready", number],
                start_to_close_timeout=timedelta(seconds=5),
                try_execute_locally=True,
            )
            timer = asyncio.create_task(workflow.sleep(20, try_execute_locally=True))
            await workflow.wait_condition(lambda: len(self.received) > number)
            timer.cancel()
            with suppress(asyncio.CancelledError):
                await timer
            await workflow.execute_activity(
                "lease_signal_probe",
                args=["ack", self.received[number]],
                start_to_close_timeout=timedelta(seconds=5),
            )
        return self.received


@pytest.mark.requires_local_server
async def test_signals_checkpoint_leased_workflow_tasks(env: WorkflowEnvironment):
    await require_lease_support(env)
    client = env.client
    loop = asyncio.get_running_loop()
    observations: asyncio.Queue[tuple[str, int, float]] = asyncio.Queue()

    @activity.defn
    async def lease_signal_probe(phase: str, number: int) -> None:
        observations.put_nowait((phase, number, loop.time()))

    task_queue = str(uuid.uuid4())
    task_timeout = timedelta(seconds=2)
    rounds = 3
    handle = await client.start_workflow(
        SignalCheckpointWorkflow.run,
        rounds,
        id=str(uuid.uuid4()),
        task_queue=task_queue,
        task_timeout=task_timeout,
    )
    interrupted_tasks = []
    async with Worker(
        client,
        task_queue=task_queue,
        workflows=[SignalCheckpointWorkflow],
        activities=[lease_signal_probe],
        use_workflow_task_lease=True,
        max_workflow_task_lease_duration=timedelta(seconds=30),
    ):
        for number in range(rounds):
            phase, ready_number, _ = await asyncio.wait_for(observations.get(), 10)
            assert (phase, ready_number) == ("ready", number)
            # Send after the original timeout, so ordinary timeout handling cannot
            # account for the checkpoint we expect to follow the signal.
            await asyncio.sleep(task_timeout.total_seconds() + 0.25)
            before = (await handle.fetch_history()).events
            started = before[-1]
            assert started.event_type == EventType.EVENT_TYPE_WORKFLOW_TASK_STARTED
            interrupted_tasks.append(started.event_id)

            sent_at = loop.time()
            await handle.signal(SignalCheckpointWorkflow.wake, number)
            accepted_at = loop.time()
            phase, ack_number, ack_at = await asyncio.wait_for(observations.get(), 5)
            assert (phase, ack_number) == ("ack", number)
            print(
                f"Signal {number + 1}: RPC {1000 * (accepted_at - sent_at):.1f} ms, "
                f"workflow ack (via Activity) {1000 * (ack_at - sent_at):.1f} ms"
            )
        assert await asyncio.wait_for(handle.result(), 10) == list(range(rounds))
        history = await handle.fetch_history()

    events = history.events
    assert not any(
        event.event_type
        in (
            EventType.EVENT_TYPE_WORKFLOW_TASK_TIMED_OUT,
            EventType.EVENT_TYPE_WORKFLOW_TASK_FAILED,
            EventType.EVENT_TYPE_TIMER_FIRED,
        )
        for event in events
    )
    signals = [
        event
        for event in events
        if event.event_type == EventType.EVENT_TYPE_WORKFLOW_EXECUTION_SIGNALED
    ]
    completions = {
        event.workflow_task_completed_event_attributes.started_event_id: event
        for event in events
        if event.event_type == EventType.EVENT_TYPE_WORKFLOW_TASK_COMPLETED
    }
    assert len(signals) == rounds
    for started_id, signal in zip(interrupted_tasks, signals, strict=True):
        checkpoint = completions[started_id]
        assert checkpoint.event_id < signal.event_id
        assert any(
            event.event_type == EventType.EVENT_TYPE_TIMER_STARTED
            for event in events
            if started_id < event.event_id < checkpoint.event_id
        )

    await Replayer(workflows=[SignalCheckpointWorkflow]).replay_workflow(history)
