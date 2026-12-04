# Speculative execution and Workflow Task leases

This is an experimental prototype. The `klassenq/speculative-execution` branch is available in
[Server](https://github.com/temporalio/temporal/tree/klassenq/speculative-execution),
[API](https://github.com/temporalio/api/tree/klassenq/speculative-execution),
[Rust Core](https://github.com/temporalio/sdk-rust/tree/klassenq/speculative-execution),
and [Python SDK](https://github.com/temporalio/sdk-python/tree/klassenq/speculative-execution).

- **Speculative commands:** An ordinary Activity or Timer marked `try_execute_locally=True` can run on the worker before the Workflow Task commits. A short sequence can avoid extra dispatches and Workflow Tasks. At a checkpoint the worker reports the commands and results in order for replay; unfinished work can hand off to the Server. This is separate from the marker-based Local Activity API. Speculative work isn't durable until the checkpoint commits.
- **Workflow Task leases:** `Worker(..., use_workflow_task_lease=True)` requests a lease backed by worker heartbeats. The worker only uses it when the Server grants it on the current Workflow Task. A lease lets the task run past its ordinary timeout, subject to the Server cap. Without a grant, Core uses the normal timeout and Workflow Task heartbeating as needed. Set `max_workflow_task_lease_duration` or `max_workflow_task_lease_events` to checkpoint sooner.

## Try it from Python

1. Start a matching Server using the [local SQLite instructions](https://github.com/temporalio/temporal/blob/klassenq/speculative-execution/docs/development/speculative-activities-and-timers.md#run-a-local-server-for-python). A stock Server can run the Workflow, but won't exercise this prototype.
2. Install [uv](https://docs.astral.sh/uv/), [Rust via rustup](https://rustup.rs/), a native C/C++ toolchain, and `protoc`. Clone the Python SDK with its pinned Core submodule and install it from source:

   ```sh
   git clone --branch klassenq/speculative-execution --recurse-submodules \
     https://github.com/temporalio/sdk-python.git
   cd sdk-python
   rustup toolchain install 1.100 --profile minimal
   uv sync --locked --no-dev --python 3.11
   RUSTUP_TOOLCHAIN=1.100 VIRTUAL_ENV="$PWD/.venv" \
     uvx --from 'maturin==1.15.0' maturin develop --uv
   ```

   `uv sync` installs the Python dependencies; Maturin builds and installs the native bridge.

3. Save this as `demo.py` in the SDK checkout and run `uv run --no-sync python demo.py`:

   ```python
   import asyncio
   from datetime import timedelta
   from uuid import uuid4

   from temporalio import activity, workflow
   from temporalio.api.enums.v1 import EventType
   from temporalio.client import Client
   from temporalio.runtime import Runtime, TelemetryConfig
   from temporalio.worker import PollerBehaviorSimpleMaximum, Worker


   @activity.defn
   async def greet(name: str) -> str:
       return f"Hello, {name}!"


   @workflow.defn
   class Greeting:
       @workflow.run
       async def run(self, name: str) -> str:
           result = await workflow.execute_activity(
               greet,
               name,
               start_to_close_timeout=timedelta(seconds=5),
               try_execute_locally=True,
           )
           await workflow.sleep(3, try_execute_locally=True)
           return result


   async def main() -> None:
       runtime = Runtime(
           telemetry=TelemetryConfig(),
           worker_heartbeat_interval=timedelta(seconds=1),
       )
       client = await Client.connect("127.0.0.1:7233", runtime=runtime)
       queue = f"speculative-demo-{uuid4()}"
       async with Worker(
           client,
           task_queue=queue,
           workflows=[Greeting],
           activities=[greet],
           max_cached_workflows=0,
           workflow_task_poller_behavior=PollerBehaviorSimpleMaximum(maximum=1),
           use_workflow_task_lease=True,
           max_workflow_task_lease_duration=timedelta(seconds=10),
       ):
           # The first run gives the worker time to register its heartbeat.
           for _ in range(2):
               handle = await client.start_workflow(
                   Greeting.run,
                   "Temporal",
                   id=str(uuid4()),
                   task_queue=queue,
                   task_timeout=timedelta(seconds=2),
               )
               print(await handle.result())
               history = await handle.fetch_history()
               completions = sum(
                   event.event_type == EventType.EVENT_TYPE_WORKFLOW_TASK_COMPLETED
                   for event in history.events
               )
               print(f"Workflow Tasks completed: {completions}")


   if __name__ == "__main__":
       asyncio.run(main())
   ```

When the lease is granted and both commands run speculatively, the Workflow completes in one
Workflow Task even though the three-second Timer exceeds the two-second task timeout. Early polls
can be unleased while the worker registers. Speculation is a hint, so handoff and additional
Workflow Tasks are valid.

## Use the SDK in an existing Python project

From your project's root, add the branch as a direct Git dependency. `uv` fetches the pinned
Core submodule and builds the native bridge; you don't need a separate SDK checkout. Install
Rust 1.100, the native build tools, and `protoc` as above before running this command:

```sh
RUSTUP_TOOLCHAIN=1.100 uv add \
  'temporalio @ git+https://github.com/temporalio/sdk-python.git@klassenq/speculative-execution'
```

Commit `pyproject.toml` and `uv.lock` so teammates install the same SDK commit. Use a commit SHA
instead of the branch name if you want the pin to stay fixed even when regenerating the lockfile.
Connect your app to the matching Server and set `use_workflow_task_lease=True` on its worker and
`try_execute_locally=True` on the Activities or Timers you want to run speculatively.

Use a dedicated task queue for the prototype. All workers and replayers serving these histories
need to understand the ordered history format. The optional worker setting
`omit_completed_speculative_activity_inputs=True` saves RPC and history bytes when an Activity's
schedule and terminal outcome commit together. Leave it off if those inputs are needed for audit
or debugging.
