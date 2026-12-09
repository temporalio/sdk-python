"""Tests of the client path of Streams, with no server."""

import dataclasses
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import pytest
from google.protobuf.timestamp_pb2 import Timestamp

import temporalio.activity
import temporalio.api.stream.v1
import temporalio.contrib.streams
import temporalio.converter
import temporalio.nexus.system._support
import temporalio.nexus.system.stream_service
import temporalio.testing


def _producer_proto(producer: Any) -> temporalio.api.stream.v1.Producer:
    converter = temporalio.converter.DataConverter.default
    message = temporalio.nexus.system._support.model_to_proto(
        producer, converter.payload_converter, converter.failure_converter
    )
    assert isinstance(message, temporalio.api.stream.v1.Producer)
    return message


@dataclasses.dataclass(frozen=True)
class _WriterInfo:
    kind: str
    namespace: str
    workflow_id: str
    run_id: str
    activity_id: str
    attempt: int
    time: datetime
    event_id: int


def _default_producer(writer: _WriterInfo) -> Any:
    """Return the default Producer of a write of ``writer``."""
    if writer.kind == "workflow":
        info = SimpleNamespace(
            namespace=writer.namespace,
            workflow_id=writer.workflow_id,
            run_id=writer.run_id,
        )
        with patch("temporalio.workflow.info", lambda: info):
            return temporalio.nexus.system._support.workflow_producer()
    in_workflow = writer.kind != "standalone_activity"
    activity = temporalio.testing.ActivityEnvironment()
    activity.info = dataclasses.replace(
        activity.info,
        namespace=writer.namespace,
        activity_id=writer.activity_id,
        attempt=writer.attempt,
        current_attempt_scheduled_time=writer.time,
        is_local=writer.kind == "local_activity",
        workflow_id=writer.workflow_id if in_workflow else None,
        workflow_run_id=writer.run_id if in_workflow else None,
        activity_run_id=None if in_workflow else writer.run_id,
        _workflow_task=temporalio.activity.WorkflowTaskAttempt(
            writer.event_id + 3, writer.attempt + 1, writer.time
        )
        if writer.kind == "local_activity"
        else None,
        _local_activity_origin=(writer.event_id, "original")
        if writer.kind == "local_activity"
        else None,
        _scheduled_event_id=writer.event_id
        if writer.kind == "workflow_activity"
        else 0,
    )
    producer = activity.run(temporalio.contrib.streams.current_producer)
    # In an Activity, the default is the Activity's Producer, so it never reads the
    # client, which is None here.
    assert (
        activity.run(temporalio.nexus.system._support.default_producer, cast(Any, None))
        == producer
    )
    return producer


def _expected_producer(writer: _WriterInfo) -> temporalio.api.stream.v1.Producer:
    """Return the whole Producer of ``writer``, built field by field."""
    time = Timestamp()
    time.FromDatetime(writer.time)
    producer = temporalio.api.stream.v1.Producer()
    kind = getattr(producer, writer.kind)
    kind.namespace, kind.run_id = writer.namespace, writer.run_id
    if writer.kind != "standalone_activity":
        kind.workflow_id = writer.workflow_id
    if writer.kind == "workflow":
        return producer
    kind.activity_id = writer.activity_id
    kind.attempt.attempt = writer.attempt
    if writer.kind == "local_activity":
        kind.seq, kind.activity_id = writer.event_id, "original"
        task = kind.attempt.task
        task.started_event_id, task.attempt = writer.event_id + 3, writer.attempt + 1
        task.started_time.CopyFrom(time)
    else:
        kind.attempt.attempt_scheduled_time.CopyFrom(time)
    if writer.kind == "workflow_activity":
        kind.scheduled_event_id = writer.event_id
    return producer


@pytest.mark.parametrize(
    ("kind", "event_id"),
    [
        ("workflow", 7),
        ("local_activity", 0),
        ("local_activity", 9),
        ("workflow_activity", 0),
        ("workflow_activity", 17),
        ("standalone_activity", 0),
    ],
)
def test_a_writer_keeps_its_identity_and_attempt(kind: str, event_id: int) -> None:
    writer = _WriterInfo(
        kind=kind,
        namespace="ns:/é",
        workflow_id="workflow",
        run_id="run",
        activity_id="activity",
        attempt=3,
        time=datetime(2026, 1, 1, tzinfo=timezone.utc),
        event_id=event_id,
    )
    producer = _default_producer(writer)
    assert _producer_proto(producer) == _expected_producer(writer)


def test_a_local_activity_requires_its_origin_to_identify_a_stream_producer() -> None:
    activity = temporalio.testing.ActivityEnvironment()
    activity.info = dataclasses.replace(
        activity.info,
        is_local=True,
        _workflow_task=temporalio.activity.WorkflowTaskAttempt(17, 2, None),
    )
    with pytest.raises(RuntimeError, match="no scheduling origin"):
        activity.run(temporalio.contrib.streams.current_producer)


def test_a_workflow_producer_preserves_the_task_id_and_attempt() -> None:
    proto = temporalio.api.stream.v1.Producer()
    task = proto.workflow
    task.namespace, task.workflow_id, task.run_id = "ns", "workflow", "run"
    task.workflow_task_id = 11
    task.attempt.started_event_id, task.attempt.attempt = 37, 2
    converter = temporalio.converter.DataConverter.default
    producer = temporalio.nexus.system._support.model_from_proto(
        proto,
        temporalio.nexus.system.stream_service.Producer,
        converter.payload_converter,
        converter.failure_converter,
    )
    assert _producer_proto(producer) == proto


async def test_a_producer_heartbeated_as_a_payload_comes_back_with_its_type() -> None:
    converter = temporalio.converter.DataConverter.default
    producer = temporalio.nexus.system.stream_service.Producer(
        kind=temporalio.nexus.system.stream_service.ProducerKindClient(
            temporalio.nexus.system.stream_service.ClientProducer(
                namespace="ns", id="client"
            )
        )
    )
    # A heartbeat encodes its details with the data converter, and the next attempt
    # decodes them with no type hint.
    [detail] = await converter.decode(
        await converter.encode([converter.payload_converter.to_payload(producer)])
    )
    restored = converter.payload_converter.from_payload(
        detail, temporalio.nexus.system.stream_service.Producer
    )
    assert restored == producer
