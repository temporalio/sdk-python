"""Real executions exercising archived in-memory storage objects."""

from __future__ import annotations

import uuid

import pytest

import temporalio.client
import temporalio.converter
import temporalio.worker
import temporalio.workflow
from tests.helpers import new_worker
from tests.test_extstore import InMemoryTestDriver


@temporalio.workflow.defn
class StoredEchoWorkflow:
    @temporalio.workflow.run
    async def run(self, value: str) -> str:
        assert value in ("first stored input", "second stored input")
        return value


def make_stored_echo_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[StoredEchoWorkflow],
        data_converter=temporalio.converter.DataConverter(
            external_storage=temporalio.converter.ExternalStorage(
                drivers=[InMemoryTestDriver()], payload_size_threshold=1
            )
        ),
    )


@pytest.mark.export_history(replay_factory=make_stored_echo_replayer)
@pytest.mark.parametrize("value", ["first stored input", "second stored input"])
async def test_export_stored_payload(
    client: temporalio.client.Client, value: str
) -> None:
    driver = InMemoryTestDriver()
    config = client.config()
    config["data_converter"] = temporalio.converter.DataConverter(
        external_storage=temporalio.converter.ExternalStorage(
            drivers=[driver], payload_size_threshold=1
        )
    )
    client = temporalio.client.Client(**config)
    async with new_worker(client, StoredEchoWorkflow) as worker:
        assert (
            await client.execute_workflow(
                StoredEchoWorkflow.run,
                value,
                id=f"stored-echo-{uuid.uuid4()}",
                task_queue=worker.task_queue,
            )
            == value
        )
    assert driver._store_calls > 0
    assert driver._retrieve_calls > 0
