from __future__ import annotations

import uuid

import pytest

from temporalio import workflow
from temporalio.client import Client
from temporalio.worker import Replayer, Worker


@workflow.defn
class ExportChild:
    @workflow.run
    async def run(self) -> str:
        return "child"


@workflow.defn
class ExportParent:
    @workflow.run
    async def run(self, attempt: int) -> str:
        if attempt == 0:
            assert (
                await workflow.execute_child_workflow(
                    ExportChild.run, id=f"{workflow.info().workflow_id}-child"
                )
                == "child"
            )
            workflow.continue_as_new(1)
        return "done"


def make_export_replayer() -> Replayer:
    return Replayer(workflows=[ExportParent, ExportChild])


@pytest.mark.export_history(replay_factory=make_export_replayer)
async def test_export_parent_child_and_continue_as_new(client: Client) -> None:
    async with Worker(
        client,
        task_queue=str(uuid.uuid4()),
        workflows=[ExportParent, ExportChild],
    ) as worker:
        assert (
            await client.execute_workflow(
                ExportParent.run,
                0,
                id=str(uuid.uuid4()),
                task_queue=worker.task_queue,
            )
            == "done"
        )
