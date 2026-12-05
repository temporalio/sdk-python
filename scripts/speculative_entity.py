"""Run a long-lived entity on the speculative execution prototype Server."""

import argparse
import asyncio
from dataclasses import dataclass
from datetime import timedelta

from temporalio import activity, workflow
from temporalio.client import Client
from temporalio.common import WorkflowIDConflictPolicy
from temporalio.worker import Worker

PAYLOAD_PADDING = "x" * 2048


@dataclass
class EntityState:
    iterations: int = 0
    total: int = 0


@dataclass
class AddStepInput:
    total: int
    step: int
    padding: str


@dataclass
class AddStepOutput:
    total: int
    padding: str


@activity.defn
async def add_step_with_payload(value: AddStepInput) -> AddStepOutput:
    return AddStepOutput(value.total + value.step, PAYLOAD_PADDING)


@workflow.defn
class SpeculativeEntityWithPayloads:
    @workflow.run
    async def run(self, state: EntityState) -> None:
        iterations, total = state.iterations, state.total
        for _ in range(10):
            for step in (1, 2, 3):
                result = await workflow.execute_activity(
                    add_step_with_payload,
                    AddStepInput(total, step, PAYLOAD_PADDING),
                    start_to_close_timeout=timedelta(seconds=5),
                    try_execute_locally=True,
                )
                total = result.total
            iterations += 1
            await workflow.sleep(20, try_execute_locally=True)
        workflow.continue_as_new(EntityState(iterations, total))


async def main(address: str, namespace: str, workflow_id: str) -> None:
    client = await Client.connect(address, namespace=namespace)
    task_queue = f"{workflow_id}-queue"
    async with Worker(
        client,
        task_queue=task_queue,
        workflows=[SpeculativeEntityWithPayloads],
        activities=[add_step_with_payload],
        use_workflow_task_lease=True,
        max_workflow_task_lease_duration=timedelta(minutes=4),
    ):
        handle = await client.start_workflow(
            SpeculativeEntityWithPayloads.run,
            EntityState(),
            id=workflow_id,
            id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
            task_queue=task_queue,
            task_timeout=timedelta(seconds=5),
        )
        print(
            f"Watching {handle.id}; first run: {handle.first_execution_run_id}",
            flush=True,
        )
        await handle.result()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--address", default="127.0.0.1:7233")
    parser.add_argument("--namespace", default="default")
    parser.add_argument("--workflow-id", default="speculative-entity-2kb")
    args = parser.parse_args()
    try:
        asyncio.run(main(args.address, args.namespace, args.workflow_id))
    except KeyboardInterrupt:
        pass
