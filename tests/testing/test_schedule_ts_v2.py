"""Tests for schedule time skipping via the V2 test env."""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from time import monotonic
from typing import Any

import pytest

import temporalio.api.common.v1
from temporalio import workflow
from temporalio.api.enums.v1 import event_type_pb2 as _event_type
from temporalio.client import (
    Client,
    Schedule,
    ScheduleActionExecutionStartWorkflow,
    ScheduleActionStartWorkflow,
    ScheduleHandle,
    ScheduleIntervalSpec,
    ScheduleSpec,
    WorkflowHandle,
)
from temporalio.testing import (
    FastForwardConfig,
    FastForwardInterruptedError,
    TimeSkippingConfig,
    WorkflowEnvironment,
)
from tests.helpers import assert_eventually, new_worker
from tests.helpers.time_skipping import assert_time_was_skipped


@workflow.defn
class ScheduleTargetWorkflow:
    """Returns immediately; exists so a schedule has something to start."""

    @workflow.run
    async def run(self) -> str:
        return "done"


async def create_hourly_schedule(
    client: Client,
    task_queue: str,
    *,
    workflow_run: Any = ScheduleTargetWorkflow.run,
    time_skipping_config: TimeSkippingConfig | None = None,
) -> ScheduleHandle:
    """Create a schedule that fires once an hour."""
    return await client.create_schedule(
        "sched-" + str(uuid.uuid4()),
        Schedule(
            action=ScheduleActionStartWorkflow(
                workflow_run,
                id="swf-" + str(uuid.uuid4()),
                task_queue=task_queue,
                execution_timeout=timedelta(hours=24),
                task_timeout=timedelta(seconds=1),
            ),
            spec=ScheduleSpec(
                intervals=[ScheduleIntervalSpec(every=timedelta(hours=1))]
            ),
        ),
        time_skipping_config=time_skipping_config,
    )


async def assert_schedule_actions(
    handle: ScheduleHandle, minimum: int, message: str
) -> None:
    """Wait for the schedule to record at least ``minimum`` actions."""

    async def check() -> None:
        desc = await handle.describe()
        assert desc.info.num_actions >= minimum, (
            f"{message}: expected >= {minimum}, got {desc.info.num_actions}"
        )

    await assert_eventually(check, timeout=timedelta(seconds=15))


async def test_fast_forward_schedule_requires_positive_duration(
    ts_schedule_env: WorkflowEnvironment,
) -> None:
    """A schedule has no end to skip to, so zero and negative durations are rejected."""
    task_queue = "tq-" + str(uuid.uuid4())
    handle = await create_hourly_schedule(ts_schedule_env.client, task_queue)
    try:
        for bad in (timedelta(), timedelta(seconds=-1), 0.0):
            with pytest.raises(ValueError) as err:
                await ts_schedule_env.fast_forward_schedule(handle, bad)
            assert "must be positive" in str(err.value)
    finally:
        await handle.delete()


async def test_schedule_time_skipping_info_none_when_never_enabled(
    ts_schedule_env: WorkflowEnvironment,
) -> None:
    """A schedule that has never had time skipping reports no info."""
    task_queue = "tq-" + str(uuid.uuid4())
    handle = await create_hourly_schedule(ts_schedule_env.client, task_queue)
    try:
        assert await ts_schedule_env.get_schedule_time_skipping_info(handle) is None
    finally:
        await handle.delete()


async def test_fast_forward_schedule_fires_actions(
    ts_schedule_env: WorkflowEnvironment,
) -> None:
    """A 3h fast-forward fires at least 3 hourly actions, in seconds of wall time."""
    task_queue = "tq-" + str(uuid.uuid4())
    async with new_worker(
        ts_schedule_env.client, ScheduleTargetWorkflow, task_queue=task_queue
    ):
        handle = await create_hourly_schedule(ts_schedule_env.client, task_queue)
        try:
            wall_start = monotonic()
            assert await ts_schedule_env.fast_forward_schedule(
                handle, timedelta(hours=3)
            )
            await assert_schedule_actions(
                handle, 3, "expected 3 actions after a 3h fast-forward"
            )
            elapsed = monotonic() - wall_start
            assert elapsed < 60, (
                f"3h of schedule fires took {elapsed}s wall time; "
                "time skipping did not engage"
            )
        finally:
            await handle.delete()


async def test_sequential_fast_forwards_on_one_schedule(
    ts_schedule_env: WorkflowEnvironment,
) -> None:
    """Two 2h fast-forwards in a row accumulate on the same schedule."""
    task_queue = "tq-" + str(uuid.uuid4())
    async with new_worker(
        ts_schedule_env.client, ScheduleTargetWorkflow, task_queue=task_queue
    ):
        handle = await create_hourly_schedule(ts_schedule_env.client, task_queue)
        try:
            assert await ts_schedule_env.fast_forward_schedule(
                handle, timedelta(hours=2)
            )
            await assert_schedule_actions(handle, 2, "after the first fast-forward")
            assert await ts_schedule_env.fast_forward_schedule(
                handle, timedelta(hours=2)
            )
            await assert_schedule_actions(handle, 4, "after the second fast-forward")
        finally:
            await handle.delete()


async def test_schedule_describe_returns_time_skipping_info(
    ts_schedule_env: WorkflowEnvironment,
) -> None:
    """Describe surfaces the completed fast-forward once time skipping has run."""
    task_queue = "tq-" + str(uuid.uuid4())
    async with new_worker(
        ts_schedule_env.client, ScheduleTargetWorkflow, task_queue=task_queue
    ):
        handle = await create_hourly_schedule(ts_schedule_env.client, task_queue)
        try:
            assert await ts_schedule_env.fast_forward_schedule(
                handle, timedelta(hours=2)
            )
            desc = await handle.describe()
            assert desc.info.time_skipping_info is not None
            info = await ts_schedule_env.get_schedule_time_skipping_info(handle)
            assert info is not None
            assert info.fast_forward_info is not None
            assert info.fast_forward_info.has_completed
            assert info.effective_config is not None
            assert not info.effective_config.enabled
            current = info.current_time
            assert current is not None
            assert current - datetime.now(timezone.utc) > timedelta(minutes=90), (
                f"expected the virtual clock well ahead of the wall clock after "
                f"a 2h fast-forward, got {current}"
            )
        finally:
            await handle.delete()


async def test_schedule_current_time_advances(
    ts_schedule_env: WorkflowEnvironment,
) -> None:
    """A fast-forward moves the schedule's virtual clock by roughly the duration."""
    task_queue = "tq-" + str(uuid.uuid4())
    async with new_worker(
        ts_schedule_env.client, ScheduleTargetWorkflow, task_queue=task_queue
    ):
        handle = await create_hourly_schedule(ts_schedule_env.client, task_queue)
        try:
            before = await ts_schedule_env.get_schedule_current_time(handle)

            assert await ts_schedule_env.fast_forward_schedule(
                handle, timedelta(hours=3)
            )
            after = await ts_schedule_env.get_schedule_current_time(handle)
            advanced = after - before
            # Both ends: a lower bound alone passes if the clock runs away.
            assert (
                timedelta(hours=2, minutes=30)
                <= advanced
                <= timedelta(hours=3, minutes=5)
            ), f"expected the virtual clock to advance about 3h, got {advanced}"
        finally:
            await handle.delete()


async def test_set_schedule_time_skipping_config_disables(
    ts_schedule_env: WorkflowEnvironment,
) -> None:
    """Writing a disabled config flips the schedule's effective config off."""
    task_queue = "tq-" + str(uuid.uuid4())
    async with new_worker(
        ts_schedule_env.client, ScheduleTargetWorkflow, task_queue=task_queue
    ):
        handle = await create_hourly_schedule(ts_schedule_env.client, task_queue)
        try:
            # Pause first so the clock cannot advance and complete the
            # fast-forward before the disable.
            await handle.pause(note="hold for disable test")
            await ts_schedule_env.set_schedule_time_skipping_config(
                handle,
                TimeSkippingConfig(
                    enabled=True,
                    fast_forward_config=FastForwardConfig(
                        id=str(uuid.uuid4()), duration=timedelta(hours=3)
                    ),
                ),
            )
            before = await ts_schedule_env.get_schedule_time_skipping_info(handle)
            assert before is not None and before.effective_config is not None
            assert before.effective_config.enabled, (
                "the fast-forward should be in flight before it is disabled"
            )

            await ts_schedule_env.set_schedule_time_skipping_config(
                handle, TimeSkippingConfig(enabled=False)
            )
            info = await ts_schedule_env.get_schedule_time_skipping_info(handle)
            assert info is not None and info.effective_config is not None
            assert not info.effective_config.enabled
        finally:
            await handle.delete()


async def test_none_config_clears_schedule_time_skipping(
    ts_schedule_env: WorkflowEnvironment,
) -> None:
    """A None config clears the schedule's time skipping rather than leaving it alone."""
    task_queue = "tq-" + str(uuid.uuid4())
    async with new_worker(
        ts_schedule_env.client, ScheduleTargetWorkflow, task_queue=task_queue
    ):
        handle = await create_hourly_schedule(ts_schedule_env.client, task_queue)
        try:
            # Pause first so the clock cannot advance and complete the
            # fast-forward before the disable.
            await handle.pause(note="hold for clear test")
            await ts_schedule_env.set_schedule_time_skipping_config(
                handle,
                TimeSkippingConfig(
                    enabled=True,
                    fast_forward_config=FastForwardConfig(
                        id=str(uuid.uuid4()), duration=timedelta(hours=3)
                    ),
                ),
            )
            before = await ts_schedule_env.get_schedule_time_skipping_info(handle)
            assert before is not None and before.effective_config is not None
            assert before.effective_config.enabled, (
                "the fast-forward should be in flight before it is cleared"
            )

            await ts_schedule_env.set_schedule_time_skipping_config(handle, None)
            info = await ts_schedule_env.get_schedule_time_skipping_info(handle)
            assert info is not None and info.effective_config is not None
            assert not info.effective_config.enabled
        finally:
            await handle.delete()


async def test_schedule_time_skipping_config_at_create(
    ts_schedule_env: WorkflowEnvironment,
) -> None:
    task_queue = "tq-" + str(uuid.uuid4())
    async with new_worker(
        ts_schedule_env.client, ScheduleTargetWorkflow, task_queue=task_queue
    ):
        handle = await create_hourly_schedule(
            ts_schedule_env.client,
            task_queue,
            time_skipping_config=TimeSkippingConfig(
                enabled=True,
                fast_forward_config=FastForwardConfig(
                    id=str(uuid.uuid4()), duration=timedelta(hours=3)
                ),
            ),
        )
        try:
            await assert_schedule_actions(
                handle, 3, "expected the create-time fast-forward to fire actions"
            )
        finally:
            await handle.delete()


async def test_fast_forward_schedule_preserves_session_fields(
    ts_schedule_env: WorkflowEnvironment,
) -> None:
    task_queue = "tq-" + str(uuid.uuid4())
    async with new_worker(
        ts_schedule_env.client, ScheduleTargetWorkflow, task_queue=task_queue
    ):
        handle = await create_hourly_schedule(ts_schedule_env.client, task_queue)
        try:
            await handle.pause(note="hold while the session fields are set")
            await ts_schedule_env.set_schedule_time_skipping_config(
                handle,
                TimeSkippingConfig(
                    enabled=True,
                    disable_propagation=True,
                    max_session_skip_count=50,
                    fast_forward_config=FastForwardConfig(
                        id=str(uuid.uuid4()), duration=timedelta(hours=1)
                    ),
                ),
            )
            await handle.unpause(note="resume for the fast-forward")
            assert await ts_schedule_env.fast_forward_schedule(
                handle, timedelta(hours=2)
            )

            info = await ts_schedule_env.get_schedule_time_skipping_info(handle)
            assert info is not None and info.effective_config is not None
            assert info.effective_config.max_session_skip_count == 50, (
                f"expected max_session_skip_count 50, got "
                f"{info.effective_config.max_session_skip_count}"
            )
            assert info.effective_config.disable_propagation
        finally:
            await handle.delete()


async def test_fast_forward_schedule_raises_when_replaced(
    ts_schedule_env: WorkflowEnvironment,
) -> None:
    """A fast-forward that a later one replaces can never complete, so it raises."""
    task_queue = "tq-" + str(uuid.uuid4())
    async with new_worker(
        ts_schedule_env.client, ScheduleTargetWorkflow, task_queue=task_queue
    ):
        handle = await create_hourly_schedule(ts_schedule_env.client, task_queue)
        pending: asyncio.Task[bool] | None = None
        try:
            # Paused, so the clock cannot advance and complete the first
            # fast-forward before the replacement lands.
            await handle.pause(note="hold for the replacement")
            pending = asyncio.ensure_future(
                ts_schedule_env.fast_forward_schedule(handle, timedelta(hours=3))
            )
            await _wait_for_fast_forward(ts_schedule_env, handle)
            replacement_id = str(uuid.uuid4())
            await ts_schedule_env.set_schedule_time_skipping_config(
                handle,
                TimeSkippingConfig(
                    enabled=True,
                    fast_forward_config=FastForwardConfig(
                        id=replacement_id, duration=timedelta(hours=9)
                    ),
                ),
            )
            with pytest.raises(RuntimeError) as err:
                await pending
            assert "was replaced by" in str(err.value)
            assert replacement_id in str(err.value)

            info = await ts_schedule_env.get_schedule_time_skipping_info(handle)
            assert info is not None and info.fast_forward_info is not None
            assert info.fast_forward_info.id == replacement_id, (
                "the replacement should be the schedule's current fast-forward"
            )
        finally:
            if pending is not None:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
            await handle.delete()


async def test_fast_forward_schedule_returns_false_when_disabled(
    ts_schedule_env: WorkflowEnvironment,
) -> None:
    """Disabling time skipping stops a pending fast-forward, which is an outcome."""
    task_queue = "tq-" + str(uuid.uuid4())
    async with new_worker(
        ts_schedule_env.client, ScheduleTargetWorkflow, task_queue=task_queue
    ):
        handle = await create_hourly_schedule(ts_schedule_env.client, task_queue)
        pending: asyncio.Task[bool] | None = None
        try:
            await handle.pause(note="hold for the disable")
            pending = asyncio.ensure_future(
                ts_schedule_env.fast_forward_schedule(handle, timedelta(hours=3))
            )
            await _wait_for_fast_forward(ts_schedule_env, handle)
            await ts_schedule_env.set_schedule_time_skipping_config(
                handle, TimeSkippingConfig(enabled=False)
            )
            assert await pending is False
        finally:
            if pending is not None:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
            await handle.delete()


async def test_poll_schedule_fast_forward_requires_an_id(
    ts_schedule_env: WorkflowEnvironment,
) -> None:
    """Polling for no fast-forward is a mistake in the call, not something to wait out."""
    task_queue = "tq-" + str(uuid.uuid4())
    handle = await create_hourly_schedule(ts_schedule_env.client, task_queue)
    try:
        with pytest.raises(ValueError) as err:
            await ts_schedule_env.poll_schedule_fast_forward(handle, "")
        assert "fast_forward_id" in str(err.value)
    finally:
        await handle.delete()


async def test_poll_schedule_fast_forward_waits_for_another_callers_fast_forward(
    ts_schedule_env: WorkflowEnvironment,
) -> None:
    """The poll waits on a fast-forward it did not issue, which is its whole point."""
    task_queue = "tq-" + str(uuid.uuid4())
    async with new_worker(
        ts_schedule_env.client, ScheduleTargetWorkflow, task_queue=task_queue
    ):
        handle = await create_hourly_schedule(ts_schedule_env.client, task_queue)
        try:
            fast_forward_id = str(uuid.uuid4())
            await ts_schedule_env.set_schedule_time_skipping_config(
                handle,
                TimeSkippingConfig(
                    enabled=True,
                    fast_forward_config=FastForwardConfig(
                        id=fast_forward_id, duration=timedelta(hours=2)
                    ),
                ),
            )
            result = await ts_schedule_env.poll_schedule_fast_forward(
                handle, fast_forward_id
            )
            assert result.completed, (
                f"expected the fast-forward to complete, got {result}"
            )
            assert result.failed_reason == ""
            assert result.fast_forward_info is not None
            assert result.fast_forward_info.id == fast_forward_id
            await assert_schedule_actions(
                handle, 2, "expected the polled fast-forward to fire actions"
            )
        finally:
            await handle.delete()


async def test_poll_schedule_fast_forward_times_out_while_paused(
    ts_schedule_env: WorkflowEnvironment,
) -> None:
    """A paused schedule cannot advance, so the wait hits its deadline and says so."""
    task_queue = "tq-" + str(uuid.uuid4())
    async with new_worker(
        ts_schedule_env.client, ScheduleTargetWorkflow, task_queue=task_queue
    ):
        handle = await create_hourly_schedule(ts_schedule_env.client, task_queue)
        try:
            await handle.pause(note="hold so the fast-forward cannot complete")
            fast_forward_id = str(uuid.uuid4())
            await ts_schedule_env.set_schedule_time_skipping_config(
                handle,
                TimeSkippingConfig(
                    enabled=True,
                    fast_forward_config=FastForwardConfig(
                        id=fast_forward_id, duration=timedelta(hours=3)
                    ),
                ),
            )
            await _wait_for_fast_forward(ts_schedule_env, handle)
            with pytest.raises(TimeoutError) as err:
                await ts_schedule_env.poll_schedule_fast_forward(
                    handle, fast_forward_id, timeout=timedelta(seconds=2)
                )
            assert "paused=True" in str(err.value)
            assert fast_forward_id in str(err.value)
        finally:
            await handle.delete()


async def test_poll_schedule_fast_forward_reports_skipping_never_took_effect(
    ts_schedule_env: WorkflowEnvironment,
) -> None:
    """A schedule that reports no time skipping is diagnosed, not silently False.

    This handles the case of a server that pre-dates time skipping; it fakes it
    by not starting any fast forward, and waiting on a dummy fast forward ID.
    """
    task_queue = "tq-" + str(uuid.uuid4())
    async with new_worker(
        ts_schedule_env.client, ScheduleTargetWorkflow, task_queue=task_queue
    ):
        handle = await create_hourly_schedule(ts_schedule_env.client, task_queue)
        try:
            assert await ts_schedule_env.get_schedule_time_skipping_info(handle) is None
            with pytest.raises(TimeoutError) as err:
                await ts_schedule_env.poll_schedule_fast_forward(
                    handle, str(uuid.uuid4()), timeout=timedelta(seconds=2)
                )
            assert "never reported fast-forward" in str(err.value)
            assert "reports no time skipping at all" in str(err.value)
        finally:
            await handle.delete()


async def test_poll_schedule_fast_forward_detects_bad_fast_forward_id(
    ts_schedule_env: WorkflowEnvironment,
) -> None:
    task_queue = "tq-" + str(uuid.uuid4())
    async with new_worker(
        ts_schedule_env.client, ScheduleTargetWorkflow, task_queue=task_queue
    ):
        handle = await create_hourly_schedule(ts_schedule_env.client, task_queue)
        try:
            await handle.pause(note="hold so the fast-forward stays current")
            current_id = str(uuid.uuid4())
            await ts_schedule_env.set_schedule_time_skipping_config(
                handle,
                TimeSkippingConfig(
                    enabled=True,
                    fast_forward_config=FastForwardConfig(
                        id=current_id, duration=timedelta(hours=3)
                    ),
                ),
            )
            await _wait_for_fast_forward(ts_schedule_env, handle)
            with pytest.raises(TimeoutError) as err:
                await ts_schedule_env.poll_schedule_fast_forward(
                    handle, str(uuid.uuid4()), timeout=timedelta(seconds=2)
                )
            assert current_id in str(err.value)
            assert "check the ID" in str(err.value)
        finally:
            await handle.delete()


async def _wait_for_fast_forward(
    ts_schedule_env: WorkflowEnvironment, handle: ScheduleHandle
) -> None:
    """Wait until the schedule has a fast-forward recorded on the server."""

    async def check() -> None:
        info = await ts_schedule_env.get_schedule_time_skipping_info(handle)
        assert info is not None and info.fast_forward_info is not None, (
            "expected the fast-forward to reach the server"
        )

    await assert_eventually(check, timeout=timedelta(seconds=15))


@workflow.defn
class ScheduleSleepTargetWorkflow:
    """Sleeps an hour, so the action only finishes quickly if skipping propagated."""

    @workflow.run
    async def run(self) -> str:
        await workflow.sleep(timedelta(hours=1))
        return "done"


async def _started_workflow_handle(
    client: Client, handle: ScheduleHandle
) -> WorkflowHandle:
    """Wait for the schedule to start a workflow, and return a handle to it."""

    async def check() -> None:
        desc = await handle.describe()
        assert desc.info.recent_actions, "expected the schedule to start a workflow"
        result = desc.info.recent_actions[0].action
        assert isinstance(result, ScheduleActionExecutionStartWorkflow), (
            "expected the action to be a started workflow"
        )
        assert result.first_execution_run_id, (
            "expected the started workflow to be recorded"
        )

    await assert_eventually(check, timeout=timedelta(seconds=20))
    desc = await handle.describe()
    action = desc.info.recent_actions[0].action
    assert isinstance(action, ScheduleActionExecutionStartWorkflow)
    return client.get_workflow_handle(
        action.workflow_id, run_id=action.first_execution_run_id
    )


async def _started_event_propagation(
    wf_handle: WorkflowHandle,
) -> temporalio.api.common.v1.TimeSkippingStatePropagation | None:
    """Read time_skipping_state_propagation off the workflow's started event."""
    async for event in wf_handle.fetch_history_events():
        if event.event_type == _event_type.EVENT_TYPE_WORKFLOW_EXECUTION_STARTED:
            attrs = event.workflow_execution_started_event_attributes
            if attrs.HasField("time_skipping_state_propagation"):
                return attrs.time_skipping_state_propagation
            return None
    return None


async def test_schedule_propagates_time_skipping_to_workflows(
    ts_schedule_env: WorkflowEnvironment,
) -> None:
    """A time-skipped schedule's actions inherit skipping, so their sleeps are skipped."""
    task_queue = "tq-" + str(uuid.uuid4())
    async with new_worker(
        ts_schedule_env.client, ScheduleSleepTargetWorkflow, task_queue=task_queue
    ):
        handle = await create_hourly_schedule(
            ts_schedule_env.client,
            task_queue,
            workflow_run=ScheduleSleepTargetWorkflow.run,
        )
        try:
            assert await ts_schedule_env.fast_forward_schedule(
                handle, timedelta(hours=2)
            )
            wf_handle = await _started_workflow_handle(ts_schedule_env.client, handle)

            propagation = await _started_event_propagation(wf_handle)
            assert propagation is not None, (
                "the schedule's action has no time_skipping_state_propagation on "
                "its WorkflowExecutionStarted event"
            )

            info = await ts_schedule_env.get_time_skipping_info(wf_handle)
            assert info is not None and info.effective_config.enabled, (
                f"expected the action to inherit time skipping, got {info}"
            )

            await wf_handle.result()
            await assert_time_was_skipped(wf_handle)
        finally:
            await handle.delete()


async def test_schedule_with_propagation_disabled(
    ts_schedule_env: WorkflowEnvironment,
) -> None:
    """disable_propagation keeps the schedule skipping but leaves its actions alone."""
    task_queue = "tq-" + str(uuid.uuid4())
    async with new_worker(
        ts_schedule_env.client, ScheduleTargetWorkflow, task_queue=task_queue
    ):
        handle = await create_hourly_schedule(ts_schedule_env.client, task_queue)
        try:
            fast_forward_id = str(uuid.uuid4())
            await ts_schedule_env.set_schedule_time_skipping_config(
                handle,
                TimeSkippingConfig(
                    enabled=True,
                    disable_propagation=True,
                    fast_forward_config=FastForwardConfig(
                        id=fast_forward_id, duration=timedelta(hours=2)
                    ),
                ),
            )
            result = await ts_schedule_env.poll_schedule_fast_forward(
                handle, fast_forward_id
            )
            assert result.completed, "the schedule's own clock should still skip"

            wf_handle = await _started_workflow_handle(ts_schedule_env.client, handle)
            propagation = await _started_event_propagation(wf_handle)
            assert propagation is not None, "virtual start time should still propagate"

            info = await ts_schedule_env.get_time_skipping_info(wf_handle)
            assert info is not None
            assert not info.effective_config.enabled, (
                "disable_propagation was set, but the action has time skipping "
                f"enabled: {info}"
            )
        finally:
            await handle.delete()


async def create_schedule_ending_at(
    client: Client, task_queue: str, end_at: datetime
) -> ScheduleHandle:
    """A schedule ending at ``end_at`` whose spec defines no firing times at
    all."""
    return await client.create_schedule(
        "sched-" + str(uuid.uuid4()),
        Schedule(
            action=ScheduleActionStartWorkflow(
                ScheduleTargetWorkflow.run,
                id="swf-" + str(uuid.uuid4()),
                task_queue=task_queue,
                execution_timeout=timedelta(hours=24),
                task_timeout=timedelta(seconds=1),
            ),
            spec=ScheduleSpec(end_at=end_at),
        ),
    )


async def test_fast_forward_schedule_completes_when_end_at_is_after_target(
    ts_schedule_env: WorkflowEnvironment,
) -> None:
    """end_at after the target means the whole skipped span had a live
    schedule, even though nothing was scheduled inside it."""
    # No worker: a schedule with no intervals never fires an action.
    handle = await create_schedule_ending_at(
        ts_schedule_env.client,
        "tq-" + str(uuid.uuid4()),
        datetime.now(timezone.utc) + timedelta(minutes=30),
    )
    try:
        before = await ts_schedule_env.get_schedule_current_time(handle)
        assert await ts_schedule_env.fast_forward_schedule(handle, timedelta(minutes=1))
        after = await ts_schedule_env.get_schedule_current_time(handle)
        assert after - before >= timedelta(minutes=1), (
            "the virtual clock must have advanced; time skipping did not engage"
        )
    finally:
        await handle.delete()


async def test_fast_forward_schedule_interrupted_when_end_at_is_before_target(
    ts_schedule_env: WorkflowEnvironment,
) -> None:
    """end_at inside the skipped span means the rest of it ran with no
    schedule left to act."""
    # No worker: a schedule with no intervals never fires an action.
    handle = await create_schedule_ending_at(
        ts_schedule_env.client,
        "tq-" + str(uuid.uuid4()),
        datetime.now(timezone.utc) + timedelta(minutes=1),
    )
    try:
        before = await ts_schedule_env.get_schedule_current_time(handle)
        with pytest.raises(FastForwardInterruptedError) as err:
            await ts_schedule_env.fast_forward_schedule(handle, timedelta(hours=1))
        assert "end_at" in str(err.value)
        assert handle.id in str(err.value)
        after = await ts_schedule_env.get_schedule_current_time(handle)
        assert after - before >= timedelta(hours=1), (
            "the virtual clock must have advanced; time skipping did not engage"
        )
    finally:
        await handle.delete()
