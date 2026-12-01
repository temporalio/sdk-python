"""Tests of Streams with a Worker on the test server."""

import asyncio
from datetime import timedelta
from typing import Any

import pytest

from temporalio import activity, workflow
from temporalio.api.enums.v1 import EventType
from temporalio.client import Client
from temporalio.common import RetryPolicy
from temporalio.contrib.streams import current_producer
from temporalio.exceptions import ApplicationError
from temporalio.nexus.system.stream_service import (
    ProducerKindLocalActivity,
    StreamRef,
)
from temporalio.worker import (
    Replayer,
)
from tests.helpers import new_worker
from tests.helpers.streams import (
    FaultStore,
    Hold,
    stream_client,
)


@activity.defn
async def _write_local_attempt(stream_id: str, retry: bool) -> str:
    info = activity.info()
    stream = activity.client().get_stream(StreamRef[str](id=stream_id))
    await stream.append(info.activity_id)
    if retry and info.attempt == 1:
        await activity.wait_for_worker_shutdown()
        raise ApplicationError("retry after a timer")
    kind = current_producer().kind
    assert isinstance(kind, ProducerKindLocalActivity)
    return kind.value.activity_id


@workflow.defn
class _LocalProducerWorkflow:
    @workflow.run
    async def run(self, stream_id: str, schedule_after_timer: bool) -> None:
        if schedule_after_timer:
            await asyncio.sleep(0.01)
        original_id = await workflow.execute_local_activity(
            _write_local_attempt,
            args=[stream_id, True],
            start_to_close_timeout=timedelta(seconds=10),
            local_retry_threshold=timedelta(milliseconds=50),
            retry_policy=RetryPolicy(
                initial_interval=timedelta(milliseconds=250), maximum_attempts=2
            ),
        )
        await workflow.execute_local_activity(
            _write_local_attempt,
            args=[stream_id, False],
            activity_id=original_id,
            start_to_close_timeout=timedelta(seconds=10),
        )


@pytest.mark.parametrize("schedule_after_timer", [False, True])
async def test_local_activity_producers_survive_timer_retries_and_worker_restart(
    client: Client,
    schedule_after_timer: bool,
) -> None:
    store, writing = FaultStore(), Hold()
    client = stream_client(client, store)
    stream = await client.create_stream(id="local producers", body_type=str)
    store.faults["append_records"].append(writing)
    async with new_worker(
        client,
        _LocalProducerWorkflow,
        activities=[_write_local_attempt],
        identity="before restart",
        graceful_shutdown_timeout=timedelta(seconds=10),
    ) as first:
        queue = first.task_queue
        handle = await client.start_workflow(
            _LocalProducerWorkflow.run,
            args=[stream.ref.id, schedule_after_timer],
            id=queue,
            task_queue=queue,
        )
        await writing.started.wait()
        writing.release()
    async with new_worker(
        client,
        _LocalProducerWorkflow,
        activities=[_write_local_attempt],
        task_queue=queue,
        identity="after restart",
    ):
        await handle.result()
    history = await handle.fetch_history()
    await Replayer(workflows=[_LocalProducerWorkflow]).replay_workflow(history)
    timer_count = 2 if schedule_after_timer else 1
    assert len(_events(history, EventType.EVENT_TYPE_TIMER_STARTED)) == timer_count
    starts = _events(history, EventType.EVENT_TYPE_WORKFLOW_TASK_STARTED)
    workers = [
        event.workflow_task_started_event_attributes.identity for event in starts
    ]
    assert workers == ["before restart"] * timer_count + ["after restart"]
    origin = starts[0].event_id if schedule_after_timer else 0
    before, after = starts[-2].event_id, starts[-1].event_id
    records = (await stream.read_page()).records
    first_id, retry_id, reused_id = [record.body for record in records]
    assert first_id == reused_id and first_id != retry_id
    producers = []
    for record in records:
        assert record.producer and isinstance(
            record.producer.kind, ProducerKindLocalActivity
        )
        producer = record.producer.kind.value
        assert producer.attempt and producer.attempt.task
        producers.append(
            (
                producer.workflow_task_id,
                producer.activity_id,
                producer.attempt.task.started_event_id,
                producer.attempt.attempt,
            )
        )
    assert producers == [
        (origin, first_id, before, 1),
        (origin, first_id, after, 2),
        (before, first_id, after, 1),
    ]


def _events(history: Any, event_type: EventType.ValueType) -> list[Any]:
    return [event for event in history.events if event.event_type == event_type]
