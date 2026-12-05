import asyncio
import uuid
from contextlib import suppress
from datetime import timedelta

import pytest

from temporalio import activity, exceptions, workflow
from temporalio.api.enums.v1 import EventType
from temporalio.api.workflowservice.v1 import (
    DescribeNamespaceRequest,
    GetSystemInfoRequest,
)
from temporalio.client import WorkflowUpdateStage
from temporalio.common import RetryPolicy
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import (
    CustomSlotSupplier,
    FixedSizeSlotSupplier,
    Replayer,
    SlotMarkUsedContext,
    SlotPermit,
    SlotReleaseContext,
    SlotReserveContext,
    Worker,
    WorkerTuner,
)
from tests.helpers import assert_eventually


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


@workflow.defn
class DeferredCancellationWorkflow:
    def __init__(self) -> None:
        self.cancel_now = False

    @workflow.signal
    def cancel_prior_work(self) -> None:
        self.cancel_now = True

    @workflow.run
    async def run(self, cancel_activity: bool) -> str:
        prior_work: asyncio.Future
        if cancel_activity:
            prior_work = workflow.start_activity(
                speculative_echo,
                "not dispatched",
                task_queue=f"{workflow.info().task_queue}-unpolled",
                start_to_close_timeout=timedelta(minutes=2),
                cancellation_type=workflow.ActivityCancellationType.WAIT_CANCELLATION_COMPLETED,
            )
        else:
            prior_work = asyncio.create_task(workflow.sleep(120))

        await workflow.wait_condition(lambda: self.cancel_now)
        prior_work.cancel()
        # Let the canceled task issue its command before scheduling the next Activity.
        await asyncio.sleep(0)
        result = await workflow.execute_activity(
            speculative_echo,
            "speculative result",
            start_to_close_timeout=timedelta(seconds=5),
            try_execute_locally=True,
        )
        if cancel_activity:
            try:
                await prior_work
            except exceptions.ActivityError as err:
                if not isinstance(err.cause, exceptions.CancelledError):
                    raise
            else:
                raise RuntimeError("Expected server Activity cancellation")
        else:
            with suppress(asyncio.CancelledError):
                await prior_work
        return result


@pytest.mark.requires_local_server
@pytest.mark.parametrize("cancel_activity", [False, True], ids=["timer", "activity"])
@pytest.mark.parametrize("defer", [False, True], ids=["immediate", "deferred"])
async def test_speculative_work_after_server_cancellation(
    env: WorkflowEnvironment, cancel_activity: bool, defer: bool
):
    await require_lease_support(env)
    client = env.client
    task_queue = str(uuid.uuid4())
    cancel_type = (
        EventType.EVENT_TYPE_ACTIVITY_TASK_CANCEL_REQUESTED
        if cancel_activity
        else EventType.EVENT_TYPE_TIMER_CANCELED
    )
    prior_type = (
        EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED
        if cancel_activity
        else EventType.EVENT_TYPE_TIMER_STARTED
    )
    async with Worker(
        client,
        task_queue=task_queue,
        workflows=[DeferredCancellationWorkflow],
        activities=[speculative_echo],
        use_workflow_task_lease=True,
        defer_server_commands_during_speculation=defer,
    ):
        handle = await client.start_workflow(
            DeferredCancellationWorkflow.run,
            cancel_activity,
            id=str(uuid.uuid4()),
            task_queue=task_queue,
        )

        async def assert_prior_work_recorded() -> None:
            history = await handle.fetch_history()
            assert any(event.event_type == prior_type for event in history.events)

        await assert_eventually(assert_prior_work_recorded)
        await handle.signal(DeferredCancellationWorkflow.cancel_prior_work)
        assert await asyncio.wait_for(handle.result(), 15) == "speculative result"
        history = await handle.fetch_history()

    events = history.events
    prior = next(event for event in events if event.event_type == prior_type)
    canceled = next(event for event in events if event.event_type == cancel_type)
    attrs = (
        canceled.activity_task_cancel_requested_event_attributes
        if cancel_activity
        else canceled.timer_canceled_event_attributes
    )
    target_id = attrs.scheduled_event_id if cancel_activity else attrs.started_event_id
    assert target_id == prior.event_id
    if defer:
        assert [
            event.event_type
            for event in events[canceled.event_id - 2 : canceled.event_id + 4]
        ] == [
            EventType.EVENT_TYPE_WORKFLOW_TASK_STARTED,
            cancel_type,
            EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED,
            EventType.EVENT_TYPE_ACTIVITY_TASK_STARTED,
            EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED,
            EventType.EVENT_TYPE_WORKFLOW_TASK_COMPLETED,
        ]
        assert attrs.workflow_task_completed_event_id == canceled.event_id + 4
        if cancel_activity:
            terminal = next(
                event
                for event in events
                if event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_CANCELED
            )
            assert terminal.event_id > attrs.workflow_task_completed_event_id
    else:
        assert attrs.workflow_task_completed_event_id < canceled.event_id
    await Replayer(workflows=[DeferredCancellationWorkflow]).replay_workflow(history)


@workflow.defn
class SpeculativeActivityTimerRace:
    @workflow.run
    async def run(self, scenario: str) -> str:
        delay = {"timer": 1, "timer-during-retry": 2, "unleased": 4}.get(scenario, 15)
        timer = asyncio.create_task(
            workflow.sleep(
                delay,
                try_execute_locally=scenario != "server-timer",
            )
        )
        if scenario in ("timer", "timer-during-retry"):
            # Exercise a start order opposite to the Activity-wins case.
            await asyncio.sleep(0)
        act = workflow.start_activity(
            "race_activity",
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=RetryPolicy(initial_interval=timedelta(seconds=15)),
            cancellation_type=workflow.ActivityCancellationType.WAIT_CANCELLATION_COMPLETED,
            try_execute_locally=True,
        )
        done, _ = await workflow.wait([act, timer], return_when=asyncio.FIRST_COMPLETED)
        if act in done:
            timer.cancel()
            with suppress(asyncio.CancelledError):
                await timer
            return "activity"
        act.cancel()
        try:
            await act
        except exceptions.ActivityError as err:
            if not isinstance(err.cause, exceptions.CancelledError):
                raise
        return "timer"

    @workflow.query
    def progress(self) -> str:
        return "waiting"


@pytest.mark.requires_local_server
@pytest.mark.parametrize(
    "scenario",
    [
        "activity",
        "timer",
        "unleased",
        "checkpoint",
        "server-timer",
        "timer-during-retry",
    ],
)
async def test_speculative_activity_timer_race(
    env: WorkflowEnvironment, scenario: str
) -> None:
    await require_lease_support(env)
    started = asyncio.Event()
    release = asyncio.Event()
    attempts = 0
    timer_wins = scenario in ("timer", "timer-during-retry")

    @activity.defn
    async def race_activity() -> None:
        nonlocal attempts
        attempts += 1
        started.set()
        if scenario == "timer-during-retry":
            raise exceptions.ApplicationError("Retryable Activity failure")
        await release.wait()

    queue = str(uuid.uuid4())
    async with (
        asyncio.timeout(20),
        Worker(
            env.client,
            task_queue=queue,
            workflows=[SpeculativeActivityTimerRace],
            activities=[race_activity],
            use_workflow_task_lease=scenario != "unleased",
        ),
    ):
        handle = await env.client.start_workflow(
            SpeculativeActivityTimerRace.run,
            scenario,
            id=str(uuid.uuid4()),
            task_queue=queue,
            task_timeout=timedelta(seconds=10),
        )
        await started.wait()
        if scenario == "checkpoint":
            before = {
                event.event_type for event in (await handle.fetch_history()).events
            }
            assert EventType.EVENT_TYPE_TIMER_STARTED not in before
            assert EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED not in before
            assert (
                await handle.query(SpeculativeActivityTimerRace.progress) == "waiting"
            )
            committed = {
                event.event_type for event in (await handle.fetch_history()).events
            }
            assert EventType.EVENT_TYPE_WORKFLOW_TASK_COMPLETED in committed
            assert EventType.EVENT_TYPE_TIMER_STARTED in committed
            assert EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED in committed
            assert EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED not in committed
            assert EventType.EVENT_TYPE_TIMER_FIRED not in committed
        if not timer_wins:
            release.set()
        assert await handle.result() == ("timer" if timer_wins else "activity")
        history = await handle.fetch_history()

    assert attempts == 1
    events = {event.event_type: event for event in history.events}
    scheduled = events[EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED]
    timer_started = events[EventType.EVENT_TYPE_TIMER_STARTED]
    checkpoint = scheduled.activity_task_scheduled_event_attributes.workflow_task_completed_event_id
    task = history.events[checkpoint - 1]
    assert task.event_type == EventType.EVENT_TYPE_WORKFLOW_TASK_COMPLETED
    task_started = task.workflow_task_completed_event_attributes.started_event_id
    assert (
        timer_started.timer_started_event_attributes.workflow_task_completed_event_id
        == checkpoint
    )
    if timer_wins:
        fired = events[EventType.EVENT_TYPE_TIMER_FIRED]
        cancel = events[EventType.EVENT_TYPE_ACTIVITY_TASK_CANCEL_REQUESTED]
        canceled = events[EventType.EVENT_TYPE_ACTIVITY_TASK_CANCELED]
        assert (
            task_started
            < timer_started.event_id
            < scheduled.event_id
            < fired.event_id
            < checkpoint
        )
        if scenario == "timer-during-retry":
            assert checkpoint < cancel.event_id < canceled.event_id
            assert EventType.EVENT_TYPE_ACTIVITY_TASK_STARTED not in events
        else:
            assert fired.event_id < cancel.event_id < canceled.event_id < checkpoint
        assert (
            fired.timer_fired_event_attributes.started_event_id
            == timer_started.event_id
        )
        assert (
            cancel.activity_task_cancel_requested_event_attributes.scheduled_event_id
            == scheduled.event_id
        )
        assert (
            canceled.activity_task_canceled_event_attributes.latest_cancel_requested_event_id
            == cancel.event_id
        )
    else:
        completed = events[EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED]
        canceled = events[EventType.EVENT_TYPE_TIMER_CANCELED]
        assert (
            task_started
            < scheduled.event_id
            < timer_started.event_id
            < completed.event_id
        )
        assert (
            canceled.timer_canceled_event_attributes.started_event_id
            == timer_started.event_id
        )
        assert EventType.EVENT_TYPE_TIMER_FIRED not in events
        if scenario in ("activity", "unleased"):
            assert completed.event_id < checkpoint
        else:
            assert checkpoint < completed.event_id
    await Replayer(workflows=[SpeculativeActivityTimerRace]).replay_workflow(history)


@workflow.defn
class SpeculativeBatchWithoutEnoughSlots:
    @workflow.run
    async def run(self) -> list[str]:
        timer = asyncio.create_task(workflow.sleep(1, try_execute_locally=True))
        await asyncio.sleep(0)
        activities = [
            workflow.start_activity(
                speculative_echo,
                value,
                start_to_close_timeout=timedelta(seconds=10),
                try_execute_locally=True,
            )
            for value in ("first", "second")
        ]
        await timer
        return [await act for act in activities]


@pytest.mark.requires_local_server
async def test_mixed_speculative_batch_releases_partial_slot_reservation(
    env: WorkflowEnvironment,
) -> None:
    await require_lease_support(env)
    speculative_permit = SlotPermit()
    speculative_releases: list[SlotReleaseContext] = []

    class OneSpeculativeSlot(CustomSlotSupplier):
        reserved = False

        async def reserve_slot(self, ctx: SlotReserveContext) -> SlotPermit:
            return SlotPermit()

        def try_reserve_slot(self, ctx: SlotReserveContext) -> SlotPermit | None:
            if self.reserved:
                return None
            self.reserved = True
            return speculative_permit

        def mark_slot_used(self, ctx: SlotMarkUsedContext) -> None:
            pass

        def release_slot(self, ctx: SlotReleaseContext) -> None:
            if ctx.permit is speculative_permit:
                speculative_releases.append(ctx)

    fixed = FixedSizeSlotSupplier(2)
    queue = str(uuid.uuid4())
    async with (
        asyncio.timeout(20),
        Worker(
            env.client,
            task_queue=queue,
            workflows=[SpeculativeBatchWithoutEnoughSlots],
            activities=[speculative_echo],
            tuner=WorkerTuner.create_composite(
                workflow_supplier=fixed,
                activity_supplier=OneSpeculativeSlot(),
                local_activity_supplier=fixed,
                nexus_supplier=fixed,
            ),
            use_workflow_task_lease=True,
        ),
    ):
        handle = await env.client.start_workflow(
            SpeculativeBatchWithoutEnoughSlots.run,
            id=str(uuid.uuid4()),
            task_queue=queue,
        )
        assert await handle.result() == ["first", "second"]
        history = await handle.fetch_history()
    assert len(speculative_releases) == 1 and speculative_releases[0].slot_info is None
    checkpoint = next(
        e.event_id
        for e in history.events
        if e.event_type == EventType.EVENT_TYPE_WORKFLOW_TASK_COMPLETED
    )
    results = [
        e.event_id
        for e in history.events
        if e.event_type
        in (
            EventType.EVENT_TYPE_TIMER_FIRED,
            EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED,
        )
    ]
    assert len(results) == 3 and all(checkpoint < event_id for event_id in results)
    await Replayer(workflows=[SpeculativeBatchWithoutEnoughSlots]).replay_workflow(
        history
    )


@workflow.defn
class DeferredUpdateWorkflow:
    def __init__(self) -> None:
        self.updated = False

    @workflow.run
    async def run(self) -> str:
        await workflow.wait_condition(lambda: self.updated)
        return await workflow.execute_activity(
            "update_probe",
            "second",
            start_to_close_timeout=timedelta(seconds=30),
            try_execute_locally=True,
        )

    @workflow.update
    async def apply(self) -> str:
        result = await workflow.execute_activity(
            "update_probe",
            "first",
            start_to_close_timeout=timedelta(seconds=30),
            try_execute_locally=True,
        )
        self.updated = True
        return result


@pytest.mark.requires_local_server
@pytest.mark.parametrize("mode", ["immediate", "deferred", "budget", "unleased"])
async def test_speculative_work_with_update_responses(
    env: WorkflowEnvironment, mode: str
) -> None:
    await require_lease_support(env)
    started = {name: asyncio.Event() for name in ("first", "second")}
    release = {name: asyncio.Event() for name in started}

    @activity.defn
    async def update_probe(name: str) -> str:
        started[name].set()
        await release[name].wait()
        return name

    task_queue = str(uuid.uuid4())
    deferred = mode in ("deferred", "unleased")
    accepted_type = EventType.EVENT_TYPE_WORKFLOW_EXECUTION_UPDATE_ACCEPTED
    completed_type = EventType.EVENT_TYPE_WORKFLOW_EXECUTION_UPDATE_COMPLETED
    async with (
        asyncio.timeout(25),
        Worker(
            env.client,
            task_queue=task_queue,
            workflows=[DeferredUpdateWorkflow],
            activities=[update_probe],
            use_workflow_task_lease=mode != "unleased",
            defer_server_commands_during_speculation=mode != "immediate",
            speculative_update_checkpoint_timeout=(
                None if deferred else timedelta(seconds=2)
            ),
        ),
    ):
        handle = await env.client.start_workflow(
            DeferredUpdateWorkflow.run, id=str(uuid.uuid4()), task_queue=task_queue
        )
        async with asyncio.TaskGroup() as group:
            accepted = group.create_task(
                handle.start_update(
                    DeferredUpdateWorkflow.apply,
                    wait_for_stage=WorkflowUpdateStage.ACCEPTED,
                )
            )
            await started["first"].wait()
            if deferred:
                assert accepted_type not in {
                    event.event_type for event in (await handle.fetch_history()).events
                }
            else:
                await accepted
            release["first"].set()
            await started["second"].wait()
            if deferred:
                types = [
                    event.event_type for event in (await handle.fetch_history()).events
                ]
                assert accepted_type not in types
                assert completed_type not in types
            release["second"].set()
            assert await (await accepted).result() == "first"
        assert await handle.result() == "second"
        history = await handle.fetch_history()

    events = history.events
    accepted_event = next(e for e in events if e.event_type == accepted_type)
    completed_event = next(e for e in events if e.event_type == completed_type)
    assert (
        completed_event.workflow_execution_update_completed_event_attributes.accepted_event_id
        == accepted_event.event_id
    )
    first, second = [
        e
        for e in events
        if e.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED
    ]
    first_schedule = events[
        first.activity_task_completed_event_attributes.scheduled_event_id - 1
    ]
    checkpoint = first_schedule.activity_task_scheduled_event_attributes.workflow_task_completed_event_id
    if deferred:
        assert (
            accepted_event.event_id
            < first.event_id
            < completed_event.event_id
            < second.event_id
            < checkpoint
        )
    elif mode == "budget":
        assert accepted_event.event_id < checkpoint < first.event_id
    else:
        assert checkpoint < accepted_event.event_id < first.event_id
    await Replayer(workflows=[DeferredUpdateWorkflow]).replay_workflow(history)
