"""V2 equivalents of testing/test_workflow.py"""

import uuid
from datetime import timedelta
from time import monotonic

from temporalio.testing import WorkflowEnvironment
from tests.helpers import new_worker
from tests.helpers.time_skipping import (
    assert_time_was_not_skipped,
    assert_time_was_skipped,
)
from tests.testing.test_workflow import (
    SleepWorkflow,
    assert_timestamp_from_now,
)

import pytest
import temporalio.converter
import temporalio.worker

def make_sleep_workflow_history_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(workflows=[SleepWorkflow])



@pytest.mark.export_history(replay_factory=make_sleep_workflow_history_replayer)
async def test_workflow_env_time_skipping_basic_v2(ts_env: WorkflowEnvironment):
    """Time-skip a very long sleep."""
    async with new_worker(ts_env.client, SleepWorkflow) as worker:
        handle = await ts_env.client.start_workflow(
            SleepWorkflow.run,
            100000.0,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        result = await handle.result()
        assert result["message"] == "all done"
        assert_timestamp_from_now(await ts_env.get_current_time(handle), 100000)
        await assert_time_was_skipped(handle)


@pytest.mark.export_history(replay_factory=make_sleep_workflow_history_replayer)
async def test_workflow_env_time_skipping_manual_v2(ts_env: WorkflowEnvironment):
    """Start a very long sleep, then fast forward the first 1000s."""
    async with new_worker(ts_env.client, SleepWorkflow) as worker:
        with ts_env.with_time_skipping_disabled():
            handle = await ts_env.client.start_workflow(
                SleepWorkflow.run,
                100000.0,
                id=f"workflow-{uuid.uuid4()}",
                task_queue=worker.task_queue,
            )

        assert_timestamp_from_now(await ts_env.get_current_time(handle), 0, max_delta=1)

        assert await ts_env.fast_forward(handle, timedelta(seconds=1000))
        assert_timestamp_from_now(await ts_env.get_current_time(handle), 1000)
        await assert_time_was_skipped(handle)

        await handle.cancel()


@pytest.mark.export_history(replay_factory=make_sleep_workflow_history_replayer)
async def test_workflow_env_time_skipping_disabled_v2(ts_env: WorkflowEnvironment):
    """With and without per-workflow auto-skip."""
    async with new_worker(ts_env.client, SleepWorkflow) as worker:
        # With time-skipping.
        start = monotonic()
        ts_on_handle = await ts_env.client.start_workflow(
            SleepWorkflow.run,
            3.0,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        ts_on_result = await ts_on_handle.result()
        assert ts_on_result["message"] == "all done"
        assert monotonic() - start < 2.5
        await assert_time_was_skipped(ts_on_handle)

        # Without time-skipping.
        start = monotonic()
        with ts_env.with_time_skipping_disabled():
            handle = await ts_env.client.start_workflow(
                SleepWorkflow.run,
                3.0,
                id=f"workflow-{uuid.uuid4()}",
                task_queue=worker.task_queue,
            )
        ts_off_result = await handle.result()
        assert ts_off_result["message"] == "all done"
        assert monotonic() - start > 2.5
        await assert_time_was_not_skipped(handle)


@pytest.mark.export_history(replay_factory=make_sleep_workflow_history_replayer)
async def test_workflow_env_time_skipping_basic_via_update_v2(
    ts_env: WorkflowEnvironment,
):
    """Start a very long sleep with time skipping off, then enable it
    and run to completion."""
    async with new_worker(ts_env.client, SleepWorkflow) as worker:
        with ts_env.with_time_skipping_disabled():
            handle = await ts_env.client.start_workflow(
                SleepWorkflow.run,
                100000.0,
                id=f"workflow-{uuid.uuid4()}",
                task_queue=worker.task_queue,
            )

        assert not await ts_env.fast_forward(handle, None)
        result = await handle.result()
        assert result["message"] == "all done"
        assert_timestamp_from_now(await ts_env.get_current_time(handle), 100000)
        await assert_time_was_skipped(handle)
