"""Tests for schedule time skipping via the V2 test env."""

import asyncio
import uuid
from datetime import timedelta
from time import monotonic

import pytest

from temporalio import workflow
from temporalio.client import (
    Client,
    Schedule,
    ScheduleActionStartWorkflow,
    ScheduleHandle,
    ScheduleIntervalSpec,
    ScheduleSpec,
)
from temporalio.testing import TimeSkippingConfig, WorkflowEnvironment
from temporalio.testing._timeskipping import FastForwardConfig
from tests.helpers import assert_eventually, new_worker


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
    time_skipping_config: TimeSkippingConfig | None = None,
) -> ScheduleHandle:
    """Create a schedule that fires once an hour."""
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
            spec=ScheduleSpec(
                intervals=[ScheduleIntervalSpec(every=timedelta(hours=1))]
            ),
        ),
        time_skipping_config=time_skipping_config._to_proto()
        if time_skipping_config
        else None,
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
            assert elapsed < 30, (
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
            # A bounded fast-forward switches skipping off when it reaches its
            # target, so the record of it is what survives, not an enabled flag.
            assert info.fast_forward_info.has_completed
            assert not info.effective_config.enabled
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
            assert advanced >= timedelta(hours=2, minutes=30), (
                f"expected the virtual clock to advance about 3h, got {advanced}"
            )
        finally:
            await handle.delete()


async def test_set_schedule_time_skipping_config_disables(
    ts_schedule_env: WorkflowEnvironment,
) -> None:
    """Disabling time skipping stops a pending fast-forward without raising."""
    task_queue = "tq-" + str(uuid.uuid4())
    async with new_worker(
        ts_schedule_env.client, ScheduleTargetWorkflow, task_queue=task_queue
    ):
        handle = await create_hourly_schedule(ts_schedule_env.client, task_queue)
        try:
            # Pause first so the clock cannot advance and complete the
            # fast-forward before the disable lands.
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
            await ts_schedule_env.set_schedule_time_skipping_config(
                handle, TimeSkippingConfig(enabled=False)
            )
            info = await ts_schedule_env.get_schedule_time_skipping_info(handle)
            assert info is not None
            assert not info.effective_config.enabled
        finally:
            await handle.delete()


async def test_nil_config_clears_schedule_time_skipping(
    ts_schedule_env: WorkflowEnvironment,
) -> None:
    """A None config clears the schedule's time skipping rather than leaving it alone."""
    task_queue = "tq-" + str(uuid.uuid4())
    async with new_worker(
        ts_schedule_env.client, ScheduleTargetWorkflow, task_queue=task_queue
    ):
        handle = await create_hourly_schedule(ts_schedule_env.client, task_queue)
        try:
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
            await ts_schedule_env.set_schedule_time_skipping_config(handle, None)
            info = await ts_schedule_env.get_schedule_time_skipping_info(handle)
            assert info is not None
            assert not info.effective_config.enabled
        finally:
            await handle.delete()


async def test_schedule_time_skipping_config_at_create(
    ts_schedule_env: WorkflowEnvironment,
) -> None:
    """A config passed to create_schedule rides the schedule's initial patch."""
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
    """A fast-forward carries over the session fields a write would reset."""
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
            assert info is not None
            # 50 rather than 0: a reset shows the server default, not an empty
            # field, so only a distinctive value proves the carry-over happened.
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
            assert info is not None
            assert info.fast_forward_info.fast_forward_id == replacement_id, (
                "the replacement should be the schedule's current fast-forward"
            )
        finally:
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
            await handle.delete()


async def _wait_for_fast_forward(
    ts_schedule_env: WorkflowEnvironment, handle: ScheduleHandle
) -> None:
    """Wait until the schedule has a fast-forward recorded on the server."""

    async def check() -> None:
        info = await ts_schedule_env.get_schedule_time_skipping_info(handle)
        assert info is not None and info.HasField("fast_forward_info"), (
            "expected the fast-forward to reach the server"
        )

    await assert_eventually(check, timeout=timedelta(seconds=15))
