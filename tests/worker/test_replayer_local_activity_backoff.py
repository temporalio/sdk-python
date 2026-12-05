from datetime import timedelta
from pathlib import Path

import temporalio.client
import temporalio.common
import temporalio.exceptions
import temporalio.worker
import temporalio.workflow


@temporalio.workflow.defn
class ConcurrentLocalActivityBackoffWorkflow:
    @temporalio.workflow.run
    async def run(self) -> None:
        timed_out = temporalio.workflow.start_local_activity(
            "times_out",
            start_to_close_timeout=timedelta(seconds=1),
            retry_policy=temporalio.common.RetryPolicy(maximum_attempts=1),
        )
        retrying = temporalio.workflow.start_local_activity(
            "succeeds_on_retry",
            start_to_close_timeout=timedelta(seconds=6),
            retry_policy=temporalio.common.RetryPolicy(
                initial_interval=timedelta(seconds=3), maximum_attempts=2
            ),
            local_retry_threshold=timedelta(seconds=1),
        )
        try:
            await timed_out
        except temporalio.exceptions.ActivityError:
            pass
        await retrying


async def test_replay_timeout_with_concurrent_local_activity_backoff() -> None:
    # Without Core #1843, the first LA raises a bare TimeoutError on replay,
    # so the workflow fails at the second LA's recorded backoff timer.
    path = Path(__file__).with_name("test_replayer_local_activity_backoff_history.json")
    history = temporalio.client.WorkflowHistory.from_json("test", path.read_text())
    await temporalio.worker.Replayer(
        workflows=[ConcurrentLocalActivityBackoffWorkflow]
    ).replay_workflow(history)
