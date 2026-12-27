import asyncio
import contextlib
import dataclasses
import json
import uuid
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from google.protobuf import json_format

import temporalio
import temporalio.bridge.client
import temporalio.bridge.proto.workflow_completion
import temporalio.bridge.worker
import temporalio.client
import temporalio.converter
import temporalio.worker
from temporalio import activity, workflow
from temporalio.api.common.v1 import Payload
from temporalio.api.enums.v1 import WorkflowTaskFailedCause
from temporalio.api.history.v1 import WorkflowTaskFailedEventAttributes
from temporalio.client import (
    Client,
    WorkflowExecutionStatus,
    WorkflowFailureError,
    WorkflowHandle,
    WorkflowHistory,
)
from temporalio.common import RetryPolicy
from temporalio.converter import (
    ActivitySerializationContext,
    ExternalStorage,
    InMemoryPayloadCache,
    PayloadCodec,
    SerializationContext,
    StorageDriver,
    StorageDriverActivityInfo,
    StorageDriverClaim,
    StorageDriverRetrieveContext,
    StorageDriverSelectContext,
    StorageDriverStoreContext,
    StorageDriverWorkflowInfo,
    WithSerializationContext,
    WorkflowSerializationContext,
)
from temporalio.converter._payload_cache import _PayloadCacheWithMetrics
from temporalio.exceptions import ActivityError, ApplicationError
from temporalio.runtime import MetricBuffer, Runtime, TelemetryConfig
from temporalio.testing._workflow import WorkflowEnvironment
from temporalio.worker import Replayer
from tests.helpers import assert_eventually, new_worker
from tests.test_extstore import (
    InMemoryTestDriver,
    RecordingPayloadCodec,
    ReferenceFailingCodec,
)


def make_extstore_without_storage_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(workflows=[ExtStoreWorkflow])


def _extstore_replayer(
    workflows: Sequence[type],
    *,
    driver: temporalio.converter.StorageDriver | None = None,
    payload_size_threshold: int = 512,
    payload_codec: PayloadCodec | None = None,
) -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=workflows,
        data_converter=temporalio.converter.DataConverter(
            payload_codec=payload_codec,
            external_storage=temporalio.converter.ExternalStorage(
                drivers=[driver if driver is not None else InMemoryTestDriver()],
                payload_size_threshold=payload_size_threshold,
            ),
        ),
    )


def _context_tracking_replayer(workflows: Sequence[type]) -> temporalio.worker.Replayer:
    return _extstore_replayer(
        workflows, driver=ContextTrackingStorageDriver(), payload_size_threshold=0
    )


def make_extstore_activity_input_no_retrieve_replayer() -> temporalio.worker.Replayer:
    return _extstore_replayer(
        [ExtStoreWorkflow],
        driver=BadTestDriver(no_retrieve=True),
        payload_size_threshold=1024,
    )


def make_extstore_activity_result_no_store_replayer() -> temporalio.worker.Replayer:
    return _extstore_replayer(
        [ExtStoreWorkflow],
        driver=BadTestDriver(no_store=True),
        payload_size_threshold=1024,
    )


def make_extstore_workflow_replayer() -> temporalio.worker.Replayer:
    return _extstore_replayer([ExtStoreWorkflow])


def make_extstore_reference_payloads_codec_encoded_in_history_replayer() -> (
    temporalio.worker.Replayer
):
    return _extstore_replayer(
        [ExtStoreWorkflow],
        payload_codec=RecordingPayloadCodec("binary/test-encoded"),
    )


def make_extstore_reference_payloads_use_payload_serialization_context_replayer() -> (
    temporalio.worker.Replayer
):
    return _extstore_replayer(
        [ExtStoreWorkflow],
        payload_codec=ReferenceContextRecordingCodec([]),
    )


def make_extstore_chained_activities_replayer() -> temporalio.worker.Replayer:
    return _extstore_replayer([ChainedExtStoreWorkflow], payload_size_threshold=1024)


def make_store_metadata_start_workflow_replayer() -> temporalio.worker.Replayer:
    return _context_tracking_replayer([EchoWorkflow])


def make_store_metadata_signal_with_start_replayer() -> temporalio.worker.Replayer:
    return _context_tracking_replayer([SignalWaitWorkflow])


def make_store_metadata_child_workflow_replayer() -> temporalio.worker.Replayer:
    return _context_tracking_replayer(
        [ChildWorkflowStoreMetadataTestWorkflow, EchoWorkflow]
    )


def make_store_metadata_activity_scheduling_replayer() -> temporalio.worker.Replayer:
    return _context_tracking_replayer([ActivityScheduleMetadataWorkflow])


def make_store_metadata_signal_external_workflow_replayer() -> (
    temporalio.worker.Replayer
):
    return _context_tracking_replayer(
        [SignalExternalMetadataWorkflow, SignalWaitWorkflow]
    )


def make_store_and_select_contexts_carry_ambient_namespace_replayer() -> (
    temporalio.worker.Replayer
):
    return _context_tracking_replayer([AsyncCompletedActivityWorkflow])


@dataclass(frozen=True)
class ExtStoreActivityInput:
    input_data: str
    output_size: int
    pass


# ---------------------------------------------------------------------------
# Chained-activity scenario
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ProcessDataInput:
    """Input for the first activity: generate a large result."""

    size: int


@dataclass(frozen=True)
class SummarizeInput:
    """Input for the second activity: receives the large result from the first."""

    data: str


@activity.defn
async def process_data(input: ProcessDataInput) -> str:
    """Produces a large string result that will be stored externally."""
    return "x" * input.size


@activity.defn
async def summarize(input: SummarizeInput) -> str:
    """Receives the large result and returns a short summary."""
    return f"received {len(input.data)} bytes"


@workflow.defn
class ChainedExtStoreWorkflow:
    """Workflow that passes a large activity result directly into a second activity.

    This mirrors a common customer pattern: activity A produces a large payload
    (e.g. a fetched document or ML inference result) which is too big to store
    inline in workflow history, and is then consumed by activity B.  External
    storage should transparently offload the payload between the two steps
    without any special handling in the workflow code.
    """

    @workflow.run
    async def run(self, payload_size: int) -> str:
        large_result = await workflow.execute_activity(
            process_data,
            ProcessDataInput(size=payload_size),
            schedule_to_close_timeout=timedelta(seconds=10),
        )
        return await workflow.execute_activity(
            summarize,
            SummarizeInput(data=large_result),
            schedule_to_close_timeout=timedelta(seconds=10),
        )


@activity.defn
async def ext_store_activity(
    input: ExtStoreActivityInput,
) -> str:
    return "ao" * int(input.output_size / 2)


@dataclass(frozen=True)
class ExtStoreWorkflowInput:
    input_data: str
    activity_input_size: int
    activity_output_size: int
    output_size: int
    max_activity_attempts: int | None = None


@workflow.defn
class ExtStoreWorkflow:
    @workflow.run
    async def run(self, input: ExtStoreWorkflowInput) -> str:
        retry_policy = (
            RetryPolicy(maximum_attempts=input.max_activity_attempts)
            if input.max_activity_attempts is not None
            else None
        )
        await workflow.execute_activity(
            ext_store_activity,
            ExtStoreActivityInput(
                input_data="ai" * int(input.activity_input_size / 2),
                output_size=input.activity_output_size,
            ),
            schedule_to_close_timeout=timedelta(seconds=3),
            retry_policy=retry_policy,
        )
        return "wo" * int(input.output_size / 2)


class BadTestDriver(InMemoryTestDriver):
    def __init__(
        self,
        driver_name: str = "bad-driver",
        no_store: bool = False,
        no_retrieve: bool = False,
        raise_payload_not_found: bool = False,
    ):
        super().__init__(driver_name)
        self._no_store = no_store
        self._no_retrieve = no_retrieve
        self._raise_payload_not_found = raise_payload_not_found

    async def store(
        self,
        context: StorageDriverStoreContext,
        payloads: Sequence[Payload],
    ) -> list[StorageDriverClaim]:
        if self._no_store:
            return []
        return await super().store(context, payloads)

    async def retrieve(
        self,
        context: StorageDriverRetrieveContext,
        claims: Sequence[StorageDriverClaim],
    ) -> list[Payload]:
        if self._no_retrieve:
            return []
        if self._raise_payload_not_found:
            raise ApplicationError(
                "Payload not found because the bucket does not exist.",
                type="BucketNotFoundError",
                non_retryable=True,
            )
        return await super().retrieve(context, claims)


def _metric_buffer_runtime() -> tuple[MetricBuffer, Runtime]:
    buffer = MetricBuffer(10000)
    return buffer, Runtime(telemetry=TelemetryConfig(metrics=buffer))


def _failure_reasons(buffer: MetricBuffer, metric_name: str) -> list[str]:
    return [
        str(update.attributes.get("failure_reason"))
        for update in buffer.retrieve_updates()
        if update.metric.name == metric_name
    ]


async def _first_workflow_task_failure(
    handle: WorkflowHandle,
) -> WorkflowTaskFailedEventAttributes:
    async def check() -> WorkflowTaskFailedEventAttributes:
        async for event in handle.fetch_history_events():
            if event.HasField("workflow_task_failed_event_attributes"):
                return event.workflow_task_failed_event_attributes
        assert False, "Task failure not present"

    return await assert_eventually(check)


@pytest.mark.export_history(
    replay_factory=make_extstore_activity_input_no_retrieve_replayer
)
async def test_extstore_activity_input_no_retrieve(
    env: WorkflowEnvironment,
):
    """When the driver's retrieve returns no payloads for an externalized
    activity input, the activity fails and the workflow terminates with a
    WorkflowFailureError wrapping an ActivityError."""
    driver = BadTestDriver(no_retrieve=True)
    buffer, runtime = _metric_buffer_runtime()

    client = await env.connect_client(
        runtime=runtime,
        data_converter=dataclasses.replace(
            temporalio.converter.default(),
            external_storage=ExternalStorage(
                drivers=[driver],
                payload_size_threshold=1024,
            ),
        ),
    )

    async with new_worker(
        client, ExtStoreWorkflow, activities=[ext_store_activity]
    ) as worker:
        handle = await client.start_workflow(
            ExtStoreWorkflow.run,
            ExtStoreWorkflowInput(
                input_data="workflow input",
                activity_input_size=1000,
                activity_output_size=10,
                output_size=10,
                max_activity_attempts=1,
            ),
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )

        with pytest.raises(WorkflowFailureError) as err:
            await handle.result()

        assert isinstance(err.value.cause, ActivityError)
        assert isinstance(err.value.cause.cause, ApplicationError)
        assert err.value.cause.cause.type == "ExternalStorageError"
        assert err.value.cause.cause.message == "External storage retrieve failed"
        assert isinstance(err.value.cause.cause.cause, ApplicationError)
        assert (
            err.value.cause.cause.cause.message
            == "Driver 'bad-driver' returned 0 payloads, expected 1"
        )
    assert _failure_reasons(buffer, "temporal_activity_execution_failed") == [
        "ExternalStorageError"
    ]


@pytest.mark.export_history(
    replay_factory=make_extstore_activity_result_no_store_replayer
)
async def test_extstore_activity_result_no_store(
    env: WorkflowEnvironment,
):
    """When the driver's store returns no claims for an activity result that
    exceeds the size threshold, the activity fails to complete and the workflow
    terminates with a WorkflowFailureError wrapping an ActivityError."""
    driver = BadTestDriver(no_store=True)
    buffer, runtime = _metric_buffer_runtime()

    client = await env.connect_client(
        runtime=runtime,
        data_converter=dataclasses.replace(
            temporalio.converter.default(),
            external_storage=ExternalStorage(
                drivers=[driver],
                payload_size_threshold=1024,
            ),
        ),
    )

    async with new_worker(
        client, ExtStoreWorkflow, activities=[ext_store_activity]
    ) as worker:
        handle = await client.start_workflow(
            ExtStoreWorkflow.run,
            ExtStoreWorkflowInput(
                input_data="workflow input",
                activity_input_size=10,
                activity_output_size=1000,
                output_size=10,
                max_activity_attempts=1,
            ),
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )

        with pytest.raises(WorkflowFailureError) as err:
            await handle.result()

        assert isinstance(err.value.cause, ActivityError)
        assert isinstance(err.value.cause.cause, ApplicationError)
        assert err.value.cause.cause.type == "ExternalStorageError"
        assert err.value.cause.cause.message == "External storage store failed"
        assert isinstance(err.value.cause.cause.cause, ApplicationError)
        assert (
            err.value.cause.cause.cause.message
            == "Driver 'bad-driver' returned 0 claims, expected 1"
        )
        assert err.value.cause.cause.cause.type == "ValueError"
    assert _failure_reasons(buffer, "temporal_activity_execution_failed") == [
        "ExternalStorageError"
    ]


async def test_extstore_worker_missing_driver(
    env: WorkflowEnvironment,
):
    """Validate that when a worker is provided a workflow history with
    external storage references and the worker is not configured for external
    storage, it will cause a workflow task failure.
    """
    driver = InMemoryTestDriver()

    far_client = await env.connect_client(
        data_converter=dataclasses.replace(
            temporalio.converter.default(),
            external_storage=ExternalStorage(
                drivers=[driver],
                payload_size_threshold=1024,
            ),
        ),
    )

    buffer, runtime = _metric_buffer_runtime()
    worker_client = await env.connect_client(runtime=runtime)

    async with new_worker(
        worker_client, ExtStoreWorkflow, activities=[ext_store_activity]
    ) as worker:
        handle = await far_client.start_workflow(
            ExtStoreWorkflow.run,
            ExtStoreWorkflowInput(
                input_data="wi" * 1024,
                activity_input_size=10,
                activity_output_size=10,
                output_size=10,
            ),
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )

        failure = await _first_workflow_task_failure(handle)
        assert (
            failure.cause
            == WorkflowTaskFailedCause.WORKFLOW_TASK_FAILED_CAUSE_EXTERNAL_STORAGE_FAILURE
        )
        assert failure.failure.application_failure_info.type == "ExternalStorageError"
        assert failure.failure.message.startswith("[TMPRL1105]")
        await handle.terminate()
    assert "ExternalStorageError" in _failure_reasons(
        buffer, "temporal_workflow_task_execution_failed"
    )


async def test_extstore_workflow_result_no_store(
    env: WorkflowEnvironment,
):
    """When the driver's store returns no claims for a workflow result, the
    workflow task fails because of external storage."""
    buffer, runtime = _metric_buffer_runtime()
    client = await env.connect_client(
        runtime=runtime,
        data_converter=dataclasses.replace(
            temporalio.converter.default(),
            external_storage=ExternalStorage(
                drivers=[BadTestDriver(no_store=True)],
                payload_size_threshold=1024,
            ),
        ),
    )

    async with new_worker(
        client, ExtStoreWorkflow, activities=[ext_store_activity]
    ) as worker:
        handle = await client.start_workflow(
            ExtStoreWorkflow.run,
            ExtStoreWorkflowInput(
                input_data="workflow input",
                activity_input_size=10,
                activity_output_size=10,
                output_size=2000,
            ),
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )

        failure = await _first_workflow_task_failure(handle)
        assert (
            failure.cause
            == WorkflowTaskFailedCause.WORKFLOW_TASK_FAILED_CAUSE_EXTERNAL_STORAGE_FAILURE
        )
        assert failure.failure.application_failure_info.type == "ExternalStorageError"
        assert failure.failure.message == "External storage store failed"
        assert (
            failure.failure.cause.message
            == "Driver 'bad-driver' returned 0 claims, expected 1"
        )
        await handle.terminate()
    assert "ExternalStorageError" in _failure_reasons(
        buffer, "temporal_workflow_task_execution_failed"
    )


async def _reference_codec_failure_client(
    env: WorkflowEnvironment, runtime: Runtime, codec: PayloadCodec
) -> temporalio.client.Client:
    return await env.connect_client(
        runtime=runtime,
        data_converter=dataclasses.replace(
            temporalio.converter.default(),
            payload_codec=codec,
            external_storage=ExternalStorage(
                drivers=[InMemoryTestDriver()], payload_size_threshold=1024
            ),
        ),
    )


@pytest.mark.parametrize(
    "codec, workflow_input",
    [
        pytest.param(
            ReferenceFailingCodec(),
            ExtStoreWorkflowInput(
                input_data="wi" * 1024,
                activity_input_size=10,
                activity_output_size=10,
                output_size=10,
            ),
            id="input decode",
        ),
        pytest.param(
            ReferenceFailingCodec(fail_encode=True),
            ExtStoreWorkflowInput(
                input_data="workflow input",
                activity_input_size=10,
                activity_output_size=10,
                output_size=2000,
            ),
            id="result encode",
        ),
    ],
)
async def test_extstore_reference_codec_failure_fails_workflow_task(
    env: WorkflowEnvironment,
    codec: PayloadCodec,
    workflow_input: ExtStoreWorkflowInput,
):
    """A codec failing on a reference fails the workflow task like a codec
    failing on any other payload, not because of external storage."""
    buffer, runtime = _metric_buffer_runtime()
    client = await _reference_codec_failure_client(env, runtime, codec)

    async with new_worker(
        client, ExtStoreWorkflow, activities=[ext_store_activity]
    ) as worker:
        handle = await client.start_workflow(
            ExtStoreWorkflow.run,
            workflow_input,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )

        failure = await _first_workflow_task_failure(handle)
        assert (
            failure.cause
            == WorkflowTaskFailedCause.WORKFLOW_TASK_FAILED_CAUSE_WORKFLOW_WORKER_UNHANDLED_FAILURE
        )
        assert "codec unavailable" in failure.failure.message
        assert failure.failure.application_failure_info.type != "ExternalStorageError"
        await handle.terminate()
    assert set(_failure_reasons(buffer, "temporal_workflow_task_execution_failed")) == {
        "WorkflowError"
    }


async def test_extstore_reference_codec_failure_fails_activity(
    env: WorkflowEnvironment,
):
    """A codec failing on a reference in activity input fails the activity like
    a codec failing on any other argument."""
    buffer, runtime = _metric_buffer_runtime()
    client = await _reference_codec_failure_client(
        env, runtime, ReferenceFailingCodec()
    )

    async with new_worker(
        client, ExtStoreWorkflow, activities=[ext_store_activity]
    ) as worker:
        handle = await client.start_workflow(
            ExtStoreWorkflow.run,
            ExtStoreWorkflowInput(
                input_data="workflow input",
                activity_input_size=2000,
                activity_output_size=10,
                output_size=10,
                max_activity_attempts=1,
            ),
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )

        with pytest.raises(WorkflowFailureError) as err:
            await handle.result()

        assert isinstance(err.value.cause, ActivityError)
        assert isinstance(err.value.cause.cause, ApplicationError)
        assert err.value.cause.cause.message == "Failed decoding arguments"
        assert isinstance(err.value.cause.cause.cause, ApplicationError)
        assert err.value.cause.cause.cause.message == "codec unavailable"
    assert _failure_reasons(buffer, "temporal_activity_execution_failed") == [
        "ActivityError"
    ]


async def test_extstore_non_retryable_driver_error_fails_task(
    env: WorkflowEnvironment,
):
    """A non-retryable ApplicationError raised while retrieving workflow input
    fails the workflow task because of external storage, like any driver error.
    """
    client = await env.connect_client(
        data_converter=dataclasses.replace(
            temporalio.converter.default(),
            external_storage=ExternalStorage(
                drivers=[BadTestDriver(raise_payload_not_found=True)],
                payload_size_threshold=1024,
            ),
        ),
    )

    async with new_worker(
        client, ExtStoreWorkflow, activities=[ext_store_activity]
    ) as worker:
        handle = await client.start_workflow(
            ExtStoreWorkflow.run,
            ExtStoreWorkflowInput(
                input_data="wi" * 512,  # exceeds 1024-byte threshold
                activity_input_size=10,
                activity_output_size=10,
                output_size=10,
            ),
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
            execution_timeout=timedelta(seconds=10),
        )

        failure = await _first_workflow_task_failure(handle)
        assert (
            failure.cause
            == WorkflowTaskFailedCause.WORKFLOW_TASK_FAILED_CAUSE_EXTERNAL_STORAGE_FAILURE
        )
        assert failure.failure.message == "External storage retrieve failed"
        assert (
            failure.failure.cause.message
            == "Payload not found because the bucket does not exist."
        )
        assert (
            failure.failure.cause.application_failure_info.type == "BucketNotFoundError"
        )
        await handle.terminate()


async def _run_extstore_workflow_and_fetch_history(
    env: WorkflowEnvironment,
    driver: InMemoryTestDriver,
    *,
    input_data: str,
    activity_output_size: int = 10,
) -> WorkflowHandle:
    """Helper: run ExtStoreWorkflow with the given driver and return its history handle."""
    extstore_client = await env.connect_client(
        data_converter=dataclasses.replace(
            temporalio.converter.default(),
            external_storage=ExternalStorage(
                drivers=[driver],
                payload_size_threshold=512,
            ),
        ),
    )
    async with new_worker(
        extstore_client, ExtStoreWorkflow, activities=[ext_store_activity]
    ) as worker:
        handle = await extstore_client.start_workflow(
            ExtStoreWorkflow.run,
            ExtStoreWorkflowInput(
                input_data=input_data,
                activity_input_size=10,
                activity_output_size=activity_output_size,
                output_size=10,
            ),
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        await handle.result()
    return handle


@pytest.mark.export_history(replay_factory=make_extstore_workflow_replayer)
async def test_replay_extstore_history_fails_without_extstore(
    env: WorkflowEnvironment,
) -> None:
    """A history with externalized workflow input fails to replay when the
    Replayer has no external storage configured."""
    driver = InMemoryTestDriver()
    handle = await _run_extstore_workflow_and_fetch_history(
        env,
        driver,
        input_data="wi" * 512,  # exceeds 512-byte threshold
    )
    history = await handle.fetch_history()

    # Replay without external storage: decode_activation raises when it
    # encounters a reference payload with no driver configured, producing a
    # task failure (not a NondeterminismError).
    result = await Replayer(workflows=[ExtStoreWorkflow]).replay_workflow(
        history, raise_on_replay_failure=False
    )
    assert isinstance(result.replay_failure, RuntimeError)
    assert not isinstance(result.replay_failure, workflow.NondeterminismError)
    assert (
        "[TMPRL1105] Detected externally stored payload(s) but external storage is not configured."
        in result.replay_failure.args[0]
    )


@pytest.mark.export_history(replay_factory=make_extstore_workflow_replayer)
async def test_replay_extstore_history_succeeds_with_correct_extstore(
    env: WorkflowEnvironment,
) -> None:
    """A history with externalized workflow input replays successfully when the
    Replayer is configured with the same storage driver that holds the data."""
    driver = InMemoryTestDriver()
    handle = await _run_extstore_workflow_and_fetch_history(
        env, driver, input_data="wi" * 512
    )
    history = await handle.fetch_history()

    # Replay with the same populated driver — must succeed.
    await Replayer(
        workflows=[ExtStoreWorkflow],
        data_converter=dataclasses.replace(
            temporalio.converter.default(),
            external_storage=ExternalStorage(
                drivers=[driver],
                payload_size_threshold=512,
            ),
        ),
    ).replay_workflow(history)


@pytest.mark.export_history(
    replay_factory=make_extstore_reference_payloads_codec_encoded_in_history_replayer
)
@pytest.mark.parametrize("encoded_references", [True, False])
async def test_extstore_reference_payloads_in_history(
    env: WorkflowEnvironment,
    request: pytest.FixtureRequest,
    encoded_references: bool,
) -> None:
    """Every reference payload written to history by the client, workflow
    worker, and activity worker is codec-encoded and marked, and the history
    replays. With encoded writes off, each is a plain reference, as in histories
    written before references were encoded, and is still resolved."""
    if not encoded_references:
        request.getfixturevalue("plain_storage_references")
    data_converter = dataclasses.replace(
        temporalio.converter.default(),
        payload_codec=RecordingPayloadCodec("binary/test-encoded"),
        external_storage=ExternalStorage(
            drivers=[InMemoryTestDriver()],
            payload_size_threshold=512,
        ),
    )
    client = await env.connect_client(data_converter=data_converter)
    async with new_worker(
        client, ExtStoreWorkflow, activities=[ext_store_activity]
    ) as worker:
        handle = await client.start_workflow(
            ExtStoreWorkflow.run,
            ExtStoreWorkflowInput(
                input_data="wi" * 512,
                activity_input_size=1024,
                activity_output_size=1024,
                output_size=1024,
            ),
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        assert await handle.result() == "wo" * 512

    history = await handle.fetch_history()
    reference_payloads = []
    for event in history.events:
        if event.HasField("workflow_execution_started_event_attributes"):
            reference_payloads.append(
                event.workflow_execution_started_event_attributes.input.payloads[0]
            )
        elif event.HasField("activity_task_scheduled_event_attributes"):
            reference_payloads.append(
                event.activity_task_scheduled_event_attributes.input.payloads[0]
            )
        elif event.HasField("activity_task_completed_event_attributes"):
            reference_payloads.append(
                event.activity_task_completed_event_attributes.result.payloads[0]
            )
        elif event.HasField("workflow_execution_completed_event_attributes"):
            reference_payloads.append(
                event.workflow_execution_completed_event_attributes.result.payloads[0]
            )
    assert len(reference_payloads) == 4
    for payload in reference_payloads:
        if encoded_references:
            assert payload.metadata["encoding"] == b"binary/test-encoded"
            assert payload.metadata["__temporal_external_storage_reference"] == b"true"
        else:
            assert payload.metadata["encoding"] == b"json/protobuf"
            assert "__temporal_external_storage_reference" not in payload.metadata
        assert payload.external_payloads[0].size_bytes > 0

    await Replayer(
        workflows=[ExtStoreWorkflow], data_converter=data_converter
    ).replay_workflow(history)


class ContextKeyedCodec(PayloadCodec, WithSerializationContext):
    """Only decodes a payload under the serialization context it was encoded
    with, as a codec keyed by context does. Other payloads pass through, so a
    reference decoded with the wrong context is not a reference."""

    def __init__(self, context: SerializationContext | None = None) -> None:
        # A workflow schedules an activity before it has an ID.
        if isinstance(context, ActivitySerializationContext):
            context = dataclasses.replace(context, activity_id=None)
        self._context = repr(context).encode()

    def with_context(self, context: SerializationContext) -> "ContextKeyedCodec":
        return ContextKeyedCodec(context)

    async def encode(self, payloads: Sequence[Payload]) -> list[Payload]:
        return [
            Payload(
                metadata={
                    "encoding": b"binary/context-keyed",
                    "context": self._context,
                },
                data=p.SerializeToString(),
            )
            for p in payloads
        ]

    async def decode(self, payloads: Sequence[Payload]) -> list[Payload]:
        results = []
        for p in payloads:
            if (
                p.metadata.get("encoding") != b"binary/context-keyed"
                or p.metadata.get("context") != self._context
            ):
                results.append(p)
                continue
            inner = Payload()
            inner.ParseFromString(p.data)
            results.append(inner)
        return results


CONTEXT_KEYED_HEADER = "header-value"


def _context_keyed_header() -> dict[str, Payload]:
    return {
        "h": temporalio.converter.default().payload_converter.to_payload(
            CONTEXT_KEYED_HEADER
        )
    }


def _assert_context_keyed_header(headers: Mapping[str, Payload]) -> None:
    assert (
        temporalio.converter.default().payload_converter.from_payload(headers["h"])
        == CONTEXT_KEYED_HEADER
    )


@activity.defn
async def context_keyed_activity(value: str) -> str:
    return value


@workflow.defn
class ContextKeyedChildWorkflow:
    @workflow.run
    async def run(self, value: str) -> str:
        return value


@workflow.defn
class ContextKeyedWorkflow:
    def __init__(self) -> None:
        self._signal: str | None = None

    @workflow.run
    async def run(self, value: str) -> list[str]:
        activity_result = await workflow.execute_activity(
            context_keyed_activity, value, start_to_close_timeout=timedelta(seconds=10)
        )
        local_activity_result = await workflow.execute_local_activity(
            context_keyed_activity, value, start_to_close_timeout=timedelta(seconds=10)
        )
        child_result = await workflow.execute_child_workflow(
            ContextKeyedChildWorkflow.run, value
        )
        await workflow.wait_condition(lambda: self._signal is not None)
        assert self._signal is not None
        return [activity_result, local_activity_result, child_result, self._signal]

    @workflow.signal
    def finish(self, value: str) -> None:
        self._signal = value

    @workflow.query
    def echo(self, value: str) -> str:
        return value

    @workflow.update
    def echo_update(self, value: str) -> str:
        return value


class ContextKeyedHeaderClientInterceptor(temporalio.client.Interceptor):
    def intercept_client(
        self, next: temporalio.client.OutboundInterceptor
    ) -> temporalio.client.OutboundInterceptor:
        return ContextKeyedHeaderClientOutboundInterceptor(next)


class ContextKeyedHeaderClientOutboundInterceptor(
    temporalio.client.OutboundInterceptor
):
    async def start_workflow(
        self, input: temporalio.client.StartWorkflowInput
    ) -> WorkflowHandle:
        input.headers = _context_keyed_header()
        return await super().start_workflow(input)

    async def signal_workflow(
        self, input: temporalio.client.SignalWorkflowInput
    ) -> None:
        input.headers = _context_keyed_header()
        await super().signal_workflow(input)

    async def query_workflow(self, input: temporalio.client.QueryWorkflowInput) -> Any:
        input.headers = _context_keyed_header()
        return await super().query_workflow(input)

    async def start_workflow_update(
        self, input: temporalio.client.StartWorkflowUpdateInput
    ) -> temporalio.client.WorkflowUpdateHandle[Any]:
        input.headers = _context_keyed_header()
        return await super().start_workflow_update(input)


class ContextKeyedHeaderWorkerInterceptor(temporalio.worker.Interceptor):
    """Puts a header on every scheduled activity and child workflow, and checks
    that each header arrives intact."""

    def intercept_activity(
        self, next: temporalio.worker.ActivityInboundInterceptor
    ) -> temporalio.worker.ActivityInboundInterceptor:
        return ContextKeyedHeaderActivityInboundInterceptor(
            super().intercept_activity(next)
        )

    def workflow_interceptor_class(
        self, input: temporalio.worker.WorkflowInterceptorClassInput
    ) -> type[temporalio.worker.WorkflowInboundInterceptor] | None:
        return ContextKeyedHeaderWorkflowInboundInterceptor


class ContextKeyedHeaderActivityInboundInterceptor(
    temporalio.worker.ActivityInboundInterceptor
):
    async def execute_activity(
        self, input: temporalio.worker.ExecuteActivityInput
    ) -> object:
        _assert_context_keyed_header(input.headers)
        return await super().execute_activity(input)


class ContextKeyedHeaderWorkflowInboundInterceptor(
    temporalio.worker.WorkflowInboundInterceptor
):
    def init(self, outbound: temporalio.worker.WorkflowOutboundInterceptor) -> None:
        super().init(ContextKeyedHeaderWorkflowOutboundInterceptor(outbound))

    async def execute_workflow(
        self, input: temporalio.worker.ExecuteWorkflowInput
    ) -> object:
        _assert_context_keyed_header(input.headers)
        return await super().execute_workflow(input)

    async def handle_signal(self, input: temporalio.worker.HandleSignalInput) -> None:
        _assert_context_keyed_header(input.headers)
        await super().handle_signal(input)

    async def handle_query(self, input: temporalio.worker.HandleQueryInput) -> Any:
        _assert_context_keyed_header(input.headers)
        return await super().handle_query(input)

    async def handle_update_handler(
        self, input: temporalio.worker.HandleUpdateInput
    ) -> Any:
        _assert_context_keyed_header(input.headers)
        return await super().handle_update_handler(input)


class ContextKeyedHeaderWorkflowOutboundInterceptor(
    temporalio.worker.WorkflowOutboundInterceptor
):
    def start_activity(
        self, input: temporalio.worker.StartActivityInput
    ) -> workflow.ActivityHandle:
        input.headers = _context_keyed_header()
        return super().start_activity(input)

    def start_local_activity(
        self, input: temporalio.worker.StartLocalActivityInput
    ) -> workflow.ActivityHandle:
        input.headers = _context_keyed_header()
        return super().start_local_activity(input)

    async def start_child_workflow(
        self, input: temporalio.worker.StartChildWorkflowInput
    ) -> workflow.ChildWorkflowHandle:
        input.headers = _context_keyed_header()
        return await super().start_child_workflow(input)


async def test_extstore_references_decode_with_the_context_they_were_encoded_with(
    env: WorkflowEnvironment,
) -> None:
    """Every payload, headers included, is stored, and its reference is encoded
    by a codec that only decodes under the context it encoded with, so the
    workflow only completes if each reference is encoded and decoded with the
    context of the request or event that carries it. Nothing is cached, so each
    task replays the whole history."""
    data_converter = dataclasses.replace(
        temporalio.converter.default(),
        payload_codec=ContextKeyedCodec(),
        external_storage=ExternalStorage(
            drivers=[InMemoryTestDriver()], payload_size_threshold=1
        ),
    )
    client = await env.connect_client(
        data_converter=data_converter,
        interceptors=[ContextKeyedHeaderClientInterceptor()],
    )
    async with new_worker(
        client,
        ContextKeyedWorkflow,
        ContextKeyedChildWorkflow,
        activities=[context_keyed_activity],
        interceptors=[ContextKeyedHeaderWorkerInterceptor()],
        max_cached_workflows=0,
    ) as worker:
        handle = await client.start_workflow(
            ContextKeyedWorkflow.run,
            "value",
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
            # A reference decoded with the wrong context fails the task until
            # the run times out.
            run_timeout=timedelta(seconds=30),
        )
        assert await handle.query(ContextKeyedWorkflow.echo, "query") == "query"
        assert (
            await handle.execute_update(ContextKeyedWorkflow.echo_update, "update")
            == "update"
        )
        await handle.signal(ContextKeyedWorkflow.finish, "signal")
        assert await handle.result() == ["value", "value", "value", "signal"]

    history = await handle.fetch_history()
    header = history.events[0].workflow_execution_started_event_attributes.header
    assert header.fields["h"].metadata["encoding"] == b"binary/context-keyed"
    assert (
        header.fields["h"].metadata["__temporal_external_storage_reference"] == b"true"
    )


class ReferenceContextRecordingCodec(PayloadCodec, WithSerializationContext):
    """Encodes like RecordingPayloadCodec and records the serialization context
    each storage reference payload is encoded with."""

    def __init__(
        self,
        reference_contexts: list[SerializationContext | None],
        context: SerializationContext | None = None,
    ) -> None:
        self._reference_contexts = reference_contexts
        self._context = context
        self._codec = RecordingPayloadCodec("binary/test-encoded")

    def with_context(
        self, context: SerializationContext
    ) -> "ReferenceContextRecordingCodec":
        return ReferenceContextRecordingCodec(self._reference_contexts, context)

    async def encode(self, payloads: Sequence[Payload]) -> list[Payload]:
        for p in payloads:
            if (
                p.metadata.get("messageType")
                == b"temporal.api.sdk.v1.ExternalStorageReference"
            ):
                self._reference_contexts.append(self._context)
        return await self._codec.encode(payloads)

    async def decode(self, payloads: Sequence[Payload]) -> list[Payload]:
        return await self._codec.decode(payloads)


@pytest.mark.export_history(
    replay_factory=make_extstore_reference_payloads_use_payload_serialization_context_replayer
)
async def test_extstore_reference_payloads_use_payload_serialization_context(
    env: WorkflowEnvironment,
) -> None:
    """Each reference payload is encoded with the serialization context of the
    value it replaces: workflow context for workflow input and result, activity
    context for activity input and result."""
    reference_contexts: list[SerializationContext | None] = []
    data_converter = dataclasses.replace(
        temporalio.converter.default(),
        payload_codec=ReferenceContextRecordingCodec(reference_contexts),
        external_storage=ExternalStorage(
            drivers=[InMemoryTestDriver()],
            payload_size_threshold=512,
        ),
    )
    client = await env.connect_client(data_converter=data_converter)
    workflow_id = f"workflow-{uuid.uuid4()}"
    async with new_worker(
        client, ExtStoreWorkflow, activities=[ext_store_activity]
    ) as worker:
        await client.execute_workflow(
            ExtStoreWorkflow.run,
            ExtStoreWorkflowInput(
                input_data="wi" * 512,
                activity_input_size=1024,
                activity_output_size=1024,
                output_size=1024,
            ),
            id=workflow_id,
            task_queue=worker.task_queue,
        )

    workflow_contexts = [
        c for c in reference_contexts if isinstance(c, WorkflowSerializationContext)
    ]
    activity_contexts = [
        c for c in reference_contexts if isinstance(c, ActivitySerializationContext)
    ]
    # Workflow input (client) and workflow result (workflow worker).
    assert len(workflow_contexts) == 2
    assert all(c.workflow_id == workflow_id for c in workflow_contexts)
    # Activity input (workflow worker) and activity result (activity worker).
    assert len(activity_contexts) == 2
    assert all(
        c.workflow_id == workflow_id and not c.is_local for c in activity_contexts
    )
    assert len(reference_contexts) == 4


# The committed histories record these workflow and activity names, so they
# must not change.
@workflow.defn(name="ReferencesBeforeEncodingWorkflow")
class ExtstoreReplayWorkflow:
    """Replays the committed histories loaded by _load_recorded_history."""

    @workflow.run
    async def run(self, _input: str) -> str:
        await workflow.execute_activity(
            "references_before_encoding_activity",
            "ai" * 512,
            start_to_close_timeout=timedelta(seconds=30),
        )
        return "wo" * 512


def _load_recorded_history(
    name: str,
) -> tuple[WorkflowHistory, InMemoryTestDriver, list[Payload]]:
    """Load a committed history, a driver holding the payloads its references
    point to, and its four reference payloads.

    Each history was recorded with ExtstoreReplayWorkflow, a payload codec
    matching RecordingPayloadCodec("binary/test-encoded"), and a driver storing
    claims the same way as InMemoryTestDriver, with a 512-byte storage threshold.
    The codec always encoded the stored payloads. Whether it also encoded the
    references depends on the recording.
    """
    fixtures = Path(__file__).parent
    history = WorkflowHistory.from_json(
        name, (fixtures / f"test_extstore_{name}_history.json").read_text()
    )
    stored_payloads = json.loads(
        (fixtures / f"test_extstore_{name}_stored_payloads.json").read_text()
    )
    driver = InMemoryTestDriver()
    for key, payload_json in stored_payloads.items():
        driver._storage[key] = json_format.ParseDict(
            payload_json, Payload()
        ).SerializeToString()

    references = [
        payload
        for event in history.events
        for payload in (
            *event.workflow_execution_started_event_attributes.input.payloads,
            *event.activity_task_scheduled_event_attributes.input.payloads,
            *event.activity_task_completed_event_attributes.result.payloads,
            *event.workflow_execution_completed_event_attributes.result.payloads,
        )
    ]
    assert len(references) == 4
    return history, driver, references


async def _replay_recorded_history(
    history: WorkflowHistory, driver: InMemoryTestDriver
) -> None:
    await Replayer(
        workflows=[ExtstoreReplayWorkflow],
        data_converter=dataclasses.replace(
            temporalio.converter.default(),
            payload_codec=RecordingPayloadCodec("binary/test-encoded"),
            external_storage=ExternalStorage(
                drivers=[driver],
                payload_size_threshold=512,
            ),
        ),
    ).replay_workflow(history)
    assert driver._retrieve_calls > 0


async def test_replay_decodes_unencoded_references() -> None:
    """A history recorded with temporalio 1.34.0 replays. That release wrote
    references unencoded and unmarked, even with a codec configured."""
    history, driver, references = _load_recorded_history("unencoded_references")
    for reference in references:
        assert reference.metadata["encoding"] == b"json/protobuf"
        assert "__temporal_external_storage_reference" not in reference.metadata

    await _replay_recorded_history(history, driver)


async def test_replay_decodes_encoded_references() -> None:
    """A history recorded with references codec-encoded and marked replays."""
    history, driver, references = _load_recorded_history("encoded_references")
    for reference in references:
        assert reference.metadata["encoding"] == b"binary/test-encoded"
        assert reference.metadata["__temporal_external_storage_reference"] == b"true"

    await _replay_recorded_history(history, driver)


@pytest.mark.export_history(replay_factory=make_extstore_workflow_replayer)
async def test_replay_extstore_history_fails_with_empty_driver(
    env: WorkflowEnvironment,
) -> None:
    """A history with external storage references fails to replay when the
    Replayer has external storage configured but the driver holds no data
    (simulates pointing at the wrong backend or a purged store)."""
    driver = InMemoryTestDriver()
    handle = await _run_extstore_workflow_and_fetch_history(
        env, driver, input_data="wi" * 512
    )
    history = await handle.fetch_history()

    # Replay with a fresh empty driver — retrieval will fail.
    result = await Replayer(
        workflows=[ExtStoreWorkflow],
        data_converter=dataclasses.replace(
            temporalio.converter.default(),
            external_storage=ExternalStorage(
                drivers=[InMemoryTestDriver()],
                payload_size_threshold=512,
            ),
        ),
    ).replay_workflow(history, raise_on_replay_failure=False)
    assert isinstance(result.replay_failure, RuntimeError)
    assert not isinstance(result.replay_failure, workflow.NondeterminismError)
    assert "External storage retrieve failed" in result.replay_failure.args[0]


@pytest.mark.export_history(replay_factory=make_extstore_workflow_replayer)
async def test_replay_extstore_activity_result_fails_without_extstore(
    env: WorkflowEnvironment,
) -> None:
    """A history where only the activity result was stored externally also fails
    to replay without external storage, verifying that mid-workflow reference
    payloads are caught regardless of whether the workflow uses the result."""
    driver = InMemoryTestDriver()
    handle = await _run_extstore_workflow_and_fetch_history(
        env,
        driver,
        input_data="small",  # well under 512 bytes — stays inline
        activity_output_size=2048,  # 2 KB result — stored externally
    )
    history = await handle.fetch_history()

    # Replay without external storage.  The workflow input decodes fine, but
    # decode_activation raises when the ActivityTaskCompleted reference payload
    # is encountered, producing a task failure (not a NondeterminismError).
    result = await Replayer(workflows=[ExtStoreWorkflow]).replay_workflow(
        history, raise_on_replay_failure=False
    )
    assert isinstance(result.replay_failure, RuntimeError)
    assert not isinstance(result.replay_failure, workflow.NondeterminismError)
    assert (
        "[TMPRL1105] Detected externally stored payload(s) but external storage is not configured."
        in result.replay_failure.args[0]
    )


@pytest.mark.export_history(replay_factory=make_extstore_chained_activities_replayer)
async def test_extstore_chained_activities(
    env: WorkflowEnvironment,
) -> None:
    """Large activity output is transparently offloaded and passed to a second activity.

    This is a representative customer scenario: activity A returns a payload that
    exceeds the size threshold (e.g. a fetched document), external storage offloads
    it so it never bloats workflow history, and activity B receives it as its input
    without any special handling in the workflow code.
    """
    driver = InMemoryTestDriver()

    client = await env.connect_client(
        data_converter=dataclasses.replace(
            temporalio.converter.default(),
            external_storage=ExternalStorage(
                drivers=[driver],
                payload_size_threshold=1024,  # 1 KB threshold
            ),
        ),
    )

    # process_data returns 10 KB — well above the 1 KB threshold.
    payload_size = 10_000

    async with new_worker(
        client,
        ChainedExtStoreWorkflow,
        activities=[process_data, summarize],
    ) as worker:
        result = await client.execute_workflow(
            ChainedExtStoreWorkflow.run,
            payload_size,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
            execution_timeout=timedelta(seconds=30),
        )

    # The second activity received the full payload and summarized it correctly.
    assert result == f"received {payload_size} bytes"

    # External storage was actually used: the large activity result and its
    # re-use as the second activity's input should have triggered at least two
    # round-trips (one store on completion, one retrieve on the next WFT).
    assert driver._store_calls == 2
    assert driver._retrieve_calls == 2


async def test_worker_storage_drivers_populated_from_client(
    env: WorkflowEnvironment,
):
    """Worker._storage_drivers is populated from the client's ExternalStorage and
    passed to the bridge config as a set of driver type strings."""

    class DifferentTestDriver(InMemoryTestDriver):
        def __init__(self, driver_name: str):
            super().__init__(driver_name=driver_name)

    driver1 = InMemoryTestDriver(driver_name="driver1")
    driver2 = InMemoryTestDriver(driver_name="driver2")
    driver3 = DifferentTestDriver(driver_name="driver3")

    client = await env.connect_client(
        data_converter=dataclasses.replace(
            temporalio.converter.default(),
            external_storage=ExternalStorage(
                drivers=[driver1, driver2, driver3],
                driver_selector=lambda _context, _payload: driver1,
                payload_size_threshold=0,
            ),
        ),
    )

    captured_config: list[temporalio.bridge.worker.WorkerConfig] = []
    original_create = temporalio.bridge.worker.Worker.create

    def capture_config(
        bridge_client: temporalio.bridge.client.Client,
        config: temporalio.bridge.worker.WorkerConfig,
    ):
        captured_config.append(config)
        return original_create(bridge_client, config)

    with mock.patch.object(
        temporalio.bridge.worker.Worker, "create", side_effect=capture_config
    ):
        async with new_worker(
            client, ExtStoreWorkflow, activities=[ext_store_activity]
        ) as worker:
            assert worker._storage_drivers == [driver1, driver2, driver3]

    assert len(captured_config) == 1
    assert captured_config[0].storage_drivers == {driver1.type(), driver3.type()}


async def test_worker_storage_drivers_empty_without_external_storage(
    env: WorkflowEnvironment,
):
    """Worker._storage_drivers is empty when the client has no ExternalStorage."""
    async with new_worker(
        env.client, ExtStoreWorkflow, activities=[ext_store_activity]
    ) as worker:
        assert worker._storage_drivers == []


# ---------------------------------------------------------------------------
# TMPRL1104 workflow task duration logging
# ---------------------------------------------------------------------------

# The duration log itself is emitted (and tested) in sdk-core. The Python worker's part is
# attaching the external-storage metrics to the completion, so these tests capture the
# completion and assert on its fields directly rather than on core's asynchronously
# forwarded log, which would be nondeterministic to observe here.


@contextlib.contextmanager
def _capture_completions() -> Iterator[
    list[temporalio.bridge.proto.workflow_completion.WorkflowActivationCompletion]
]:
    """Capture every WorkflowActivationCompletion the worker hands to core."""
    completions: list[
        temporalio.bridge.proto.workflow_completion.WorkflowActivationCompletion
    ] = []
    original = temporalio.bridge.worker.Worker.complete_workflow_activation

    async def capturing(self, completion):  # type: ignore[no-untyped-def]
        completions.append(completion)
        return await original(self, completion)

    with mock.patch.object(
        temporalio.bridge.worker.Worker,
        "complete_workflow_activation",
        capturing,
    ):
        yield completions


async def _expected_payload_size(
    converter: temporalio.converter.DataConverter, value: object
) -> int:
    """Encode a value and return the protobuf ByteSize of the resulting payload."""
    payloads = converter.payload_converter.to_payloads([value])
    return payloads[0].ByteSize()


@pytest.mark.export_history(replay_factory=make_extstore_without_storage_replayer)
async def test_tmprl1104_no_extstore(env: WorkflowEnvironment) -> None:
    """Without external storage configured, completions carry no storage metrics."""
    with _capture_completions() as completions:
        async with new_worker(
            env.client, ExtStoreWorkflow, activities=[ext_store_activity]
        ) as worker:
            await env.client.execute_workflow(
                ExtStoreWorkflow.run,
                ExtStoreWorkflowInput(
                    input_data="small",
                    activity_input_size=10,
                    activity_output_size=10,
                    output_size=10,
                ),
                id=f"workflow-{uuid.uuid4()}",
                task_queue=worker.task_queue,
            )

    assert completions, "expected the worker to complete at least one activation"
    for c in completions:
        assert not c.HasField("payload_download_metrics")
        assert not c.HasField("payload_upload_metrics")


@pytest.mark.export_history(replay_factory=make_extstore_workflow_replayer)
async def test_tmprl1104_with_extstore_download(env: WorkflowEnvironment) -> None:
    """When external storage retrieves payloads, the completion for the WFT that
    retrieved them carries download metrics."""
    driver = InMemoryTestDriver()
    data_converter = dataclasses.replace(
        temporalio.converter.default(),
        external_storage=ExternalStorage(
            drivers=[driver],
            payload_size_threshold=512,
        ),
    )
    client = await env.connect_client(
        data_converter=data_converter,
    )

    wf_input = ExtStoreWorkflowInput(
        input_data="wi" * 512,  # exceeds 512-byte threshold → stored externally
        activity_input_size=10,
        activity_output_size=10,
        output_size=10,
    )
    expected_input_size = await _expected_payload_size(data_converter, wf_input)

    with _capture_completions() as completions:
        async with new_worker(
            client, ExtStoreWorkflow, activities=[ext_store_activity]
        ) as worker:
            await client.execute_workflow(
                ExtStoreWorkflow.run,
                wf_input,
                id=f"workflow-{uuid.uuid4()}",
                task_queue=worker.task_queue,
            )

    downloads = [c for c in completions if c.HasField("payload_download_metrics")]
    assert len(downloads) == 1
    m = downloads[0].payload_download_metrics
    assert m.payload_count == 1
    assert m.total_size_bytes == expected_input_size
    assert m.total_duration.ToTimedelta() > timedelta(0)
    assert list(m.driver_names) == [driver.name()]
    assert not any(c.HasField("payload_upload_metrics") for c in completions)


@pytest.mark.export_history(replay_factory=make_extstore_workflow_replayer)
async def test_tmprl1104_with_extstore_upload(env: WorkflowEnvironment) -> None:
    """When external storage stores payloads, the completion for the WFT that
    produced them carries upload metrics."""
    driver = InMemoryTestDriver()
    data_converter = dataclasses.replace(
        temporalio.converter.default(),
        external_storage=ExternalStorage(
            drivers=[driver],
            payload_size_threshold=512,
        ),
    )
    client = await env.connect_client(
        data_converter=data_converter,
    )

    wf_output = "wo" * 1024  # 2048 bytes → stored externally
    expected_output_size = await _expected_payload_size(data_converter, wf_output)

    with _capture_completions() as completions:
        async with new_worker(
            client, ExtStoreWorkflow, activities=[ext_store_activity]
        ) as worker:
            await client.execute_workflow(
                ExtStoreWorkflow.run,
                ExtStoreWorkflowInput(
                    input_data="small",
                    activity_input_size=10,
                    activity_output_size=10,
                    output_size=2048,  # large output → stored externally on completion
                ),
                id=f"workflow-{uuid.uuid4()}",
                task_queue=worker.task_queue,
            )

    uploads = [c for c in completions if c.HasField("payload_upload_metrics")]
    assert len(uploads) == 1
    m = uploads[0].payload_upload_metrics
    assert m.payload_count == 1
    assert m.total_size_bytes == expected_output_size
    assert m.total_duration.ToTimedelta() > timedelta(0)
    assert list(m.driver_names) == [driver.name()]
    assert not any(c.HasField("payload_download_metrics") for c in completions)


@pytest.mark.export_history(replay_factory=make_extstore_workflow_replayer)
async def test_tmprl1104_with_extstore_download_and_upload(
    env: WorkflowEnvironment,
) -> None:
    """When both download and upload happen across WFTs, the respective completions
    carry the matching metrics."""
    driver = InMemoryTestDriver()
    data_converter = dataclasses.replace(
        temporalio.converter.default(),
        external_storage=ExternalStorage(
            drivers=[driver],
            payload_size_threshold=512,
        ),
    )
    client = await env.connect_client(
        data_converter=data_converter,
    )

    wf_input = ExtStoreWorkflowInput(
        input_data="wi" * 512,  # large input → download on first WFT
        activity_input_size=10,
        activity_output_size=10,
        output_size=2048,  # large output → upload on final WFT
    )
    expected_input_size = await _expected_payload_size(data_converter, wf_input)
    wf_output = "wo" * 1024
    expected_output_size = await _expected_payload_size(data_converter, wf_output)

    with _capture_completions() as completions:
        async with new_worker(
            client, ExtStoreWorkflow, activities=[ext_store_activity]
        ) as worker:
            await client.execute_workflow(
                ExtStoreWorkflow.run,
                wf_input,
                id=f"workflow-{uuid.uuid4()}",
                task_queue=worker.task_queue,
            )

    downloads = [c for c in completions if c.HasField("payload_download_metrics")]
    assert len(downloads) == 1
    dm = downloads[0].payload_download_metrics
    assert dm.payload_count == 1
    assert dm.total_size_bytes == expected_input_size
    assert dm.total_duration.ToTimedelta() > timedelta(0)

    uploads = [c for c in completions if c.HasField("payload_upload_metrics")]
    assert len(uploads) == 1
    um = uploads[0].payload_upload_metrics
    assert um.payload_count == 1
    assert um.total_size_bytes == expected_output_size
    assert um.total_duration.ToTimedelta() > timedelta(0)


# ---------------------------------------------------------------------------
# Store-metadata context tests
# ---------------------------------------------------------------------------


class ContextTrackingStorageDriver(InMemoryTestDriver):
    """In-memory driver that records the store context on each store/retrieve."""

    def __init__(self) -> None:
        super().__init__("context-tracking")
        self.store_contexts: list[StorageDriverStoreContext] = []
        self.stored_targets: dict[bytes, list[Any]] = {}

    def name(self) -> str:
        return "context-tracking"

    async def store(
        self,
        context: StorageDriverStoreContext,
        payloads: Sequence[Payload],
    ) -> list[StorageDriverClaim]:
        self.store_contexts.append(context)
        for payload in payloads:
            self.stored_targets.setdefault(payload.data, []).append(context.target)
        claims: list[StorageDriverClaim] = []
        for payload in payloads:
            key = f"payload-{len(self._storage)}"
            self._storage[key] = payload.SerializeToString()
            claims.append(StorageDriverClaim(claim_data={"key": key}))
        return claims

    async def retrieve(
        self,
        context: StorageDriverRetrieveContext,
        claims: Sequence[StorageDriverClaim],
    ) -> list[Payload]:
        results: list[Payload] = []
        for claim in claims:
            payload = Payload()
            payload.ParseFromString(self._storage[claim.claim_data["key"]])
            results.append(payload)
        return results


@workflow.defn
class SignalWaitWorkflow:
    def __init__(self) -> None:
        self._signal_data: str | None = None

    @workflow.run
    async def run(self, _arg: str) -> str:
        await workflow.wait_condition(lambda: self._signal_data is not None)
        return self._signal_data  # type: ignore

    @workflow.signal
    async def my_signal(self, data: str) -> None:
        self._signal_data = data


@workflow.defn
class EchoWorkflow:
    @workflow.run
    async def run(self, data: str) -> str:
        return data


@workflow.defn
class ChildWorkflowStoreMetadataTestWorkflow:
    @workflow.run
    async def run(self, data: str) -> str:
        return await workflow.execute_child_workflow(
            EchoWorkflow.run,
            data,
            id=f"{workflow.info().workflow_id}-child",
        )


@workflow.defn
class ChildWorkflowSummaryTestWorkflow:
    @workflow.run
    async def run(self, data: str) -> str:
        return await workflow.execute_child_workflow(
            EchoWorkflow.run,
            data,
            id=f"{workflow.info().workflow_id}-child",
            static_summary="child-summary",
        )


async def _make_tracking_client(
    env: WorkflowEnvironment,
) -> tuple[Client, ContextTrackingStorageDriver]:
    driver = ContextTrackingStorageDriver()
    client = await env.connect_client(
        data_converter=dataclasses.replace(
            temporalio.converter.default(),
            external_storage=ExternalStorage(
                drivers=[driver],
                payload_size_threshold=0,
            ),
        ),
    )
    return client, driver


@pytest.mark.export_history(replay_factory=make_store_metadata_start_workflow_replayer)
async def test_store_metadata_start_workflow(env: WorkflowEnvironment) -> None:
    """start_workflow should set workflow id and type on store context."""
    client, driver = await _make_tracking_client(env)
    workflow_id = str(uuid.uuid4())

    async with new_worker(client, EchoWorkflow) as worker:
        await client.execute_workflow(
            EchoWorkflow.run,
            "hello",
            id=workflow_id,
            task_queue=worker.task_queue,
        )

    assert len(driver.store_contexts) == 2

    # [0] Workflow input arg
    client_ctx = driver.store_contexts[0]
    assert isinstance(client_ctx.target, StorageDriverWorkflowInfo)
    assert client_ctx.target.namespace == client.namespace
    assert client_ctx.target.id == workflow_id
    assert client_ctx.target.type == "EchoWorkflow"
    assert client_ctx.target.run_id is None

    # [1] Workflow result
    worker_ctx = driver.store_contexts[1]
    assert isinstance(worker_ctx.target, StorageDriverWorkflowInfo)
    assert worker_ctx.target.namespace == client.namespace
    assert worker_ctx.target.id == workflow_id
    assert worker_ctx.target.type == "EchoWorkflow"
    assert worker_ctx.target.run_id is not None


@pytest.mark.export_history(
    replay_factory=make_store_metadata_signal_with_start_replayer
)
async def test_store_metadata_signal_with_start(env: WorkflowEnvironment) -> None:
    """signal_with_start should set workflow metadata for signal arg encoding."""
    client, driver = await _make_tracking_client(env)
    workflow_id = str(uuid.uuid4())

    async with new_worker(client, SignalWaitWorkflow) as worker:
        handle = await client.start_workflow(
            SignalWaitWorkflow.run,
            "hello",
            id=workflow_id,
            task_queue=worker.task_queue,
            start_signal="my_signal",
            start_signal_args=["signal-data"],
        )
        await handle.result()

    assert len(driver.store_contexts) == 3

    # [0] Workflow input arg
    input_ctx = driver.store_contexts[0]
    assert isinstance(input_ctx.target, StorageDriverWorkflowInfo)
    assert input_ctx.target.id == workflow_id
    assert input_ctx.target.type == "SignalWaitWorkflow"
    assert input_ctx.target.run_id is None

    # [1] Signal arg
    signal_ctx = driver.store_contexts[1]
    assert isinstance(signal_ctx.target, StorageDriverWorkflowInfo)
    assert signal_ctx.target.id == workflow_id
    assert signal_ctx.target.type == "SignalWaitWorkflow"
    assert signal_ctx.target.run_id is None

    # [2] Workflow result
    result_ctx = driver.store_contexts[2]
    assert isinstance(result_ctx.target, StorageDriverWorkflowInfo)
    assert result_ctx.target.id == workflow_id
    assert result_ctx.target.type == "SignalWaitWorkflow"
    assert result_ctx.target.run_id is not None


@pytest.mark.export_history(
    replay_factory=make_store_metadata_signal_with_start_replayer
)
async def test_store_metadata_signal_workflow(env: WorkflowEnvironment) -> None:
    """signal_workflow should set workflow id on store context."""
    client, driver = await _make_tracking_client(env)
    workflow_id = str(uuid.uuid4())

    async with new_worker(client, SignalWaitWorkflow) as worker:
        handle = await client.start_workflow(
            SignalWaitWorkflow.run,
            "hello",
            id=workflow_id,
            task_queue=worker.task_queue,
        )
        # Signal separately (not signal-with-start)
        await handle.signal(SignalWaitWorkflow.my_signal, "signal-data")
        await handle.result()

    assert len(driver.store_contexts) == 3

    # [0] Client starts workflow
    start_ctx = driver.store_contexts[0]
    assert isinstance(start_ctx.target, StorageDriverWorkflowInfo)
    assert start_ctx.target.id == workflow_id
    assert start_ctx.target.type == "SignalWaitWorkflow"
    assert start_ctx.target.run_id is None

    # [1] Client sends signal: type and run_id are unknown at signal time
    signal_ctx = driver.store_contexts[1]
    assert isinstance(signal_ctx.target, StorageDriverWorkflowInfo)
    assert signal_ctx.target.id == workflow_id
    assert signal_ctx.target.type is None
    assert signal_ctx.target.run_id is None

    # [2] Workflow worker returns result
    result_ctx = driver.store_contexts[2]
    assert isinstance(result_ctx.target, StorageDriverWorkflowInfo)
    assert result_ctx.target.id == workflow_id
    assert result_ctx.target.type == "SignalWaitWorkflow"
    assert result_ctx.target.run_id is not None


async def test_store_metadata_schedule_action(env: WorkflowEnvironment) -> None:
    """Schedule action _to_proto should set workflow metadata."""
    if env.supports_time_skipping_v1:
        pytest.skip("Java test server doesn't support schedules")
    client, driver = await _make_tracking_client(env)
    task_queue = str(uuid.uuid4())
    schedule_id = f"sched-{uuid.uuid4()}"

    try:
        await client.create_schedule(
            schedule_id,
            temporalio.client.Schedule(
                action=temporalio.client.ScheduleActionStartWorkflow(
                    EchoWorkflow.run,
                    "hello",
                    id=f"wf-{schedule_id}",
                    task_queue=task_queue,
                ),
                spec=temporalio.client.ScheduleSpec(),
            ),
        )

        assert len(driver.store_contexts) == 1

        # [0] Client encodes workflow args when creating the schedule action
        ctx = driver.store_contexts[0]
        assert isinstance(ctx.target, StorageDriverWorkflowInfo)
        assert ctx.target.namespace == client.namespace
        assert ctx.target.id == f"wf-{schedule_id}"
        assert ctx.target.type == "EchoWorkflow"
        assert ctx.target.run_id is None
    finally:
        try:
            handle = client.get_schedule_handle(schedule_id)
            await handle.delete()
        except Exception:
            pass


@pytest.mark.export_history(replay_factory=make_store_metadata_child_workflow_replayer)
async def test_store_metadata_child_workflow(env: WorkflowEnvironment) -> None:
    """External storage should receive the child workflow as the target when scheduling."""
    client, driver = await _make_tracking_client(env)
    workflow_id = f"workflow-{uuid.uuid4()}"
    child_workflow_id = f"{workflow_id}-child"

    async with new_worker(
        client,
        ChildWorkflowStoreMetadataTestWorkflow,
        EchoWorkflow,
    ) as worker:
        await client.execute_workflow(
            ChildWorkflowStoreMetadataTestWorkflow.run,
            "hello",
            id=workflow_id,
            task_queue=worker.task_queue,
        )

    assert len(driver.store_contexts) == 4

    # [0] Client starts parent workflow
    client_ctx = driver.store_contexts[0]
    assert isinstance(client_ctx.target, StorageDriverWorkflowInfo)
    assert client_ctx.target.id == workflow_id
    assert client_ctx.target.type == "ChildWorkflowStoreMetadataTestWorkflow"
    assert client_ctx.target.run_id is None

    # [1] Parent schedules child: target = child workflow
    start_child_ctx = driver.store_contexts[1]
    assert isinstance(start_child_ctx.target, StorageDriverWorkflowInfo)
    assert start_child_ctx.target.id == child_workflow_id
    assert start_child_ctx.target.type == "EchoWorkflow"
    assert start_child_ctx.target.run_id is None

    # [2] Child returns result: target = parent workflow (child results are
    # stored in the parent's key space so they remain accessible during replay)
    child_result_ctx = driver.store_contexts[2]
    assert isinstance(child_result_ctx.target, StorageDriverWorkflowInfo)
    assert child_result_ctx.target.id == workflow_id
    # ParentInfo does not carry workflow type
    assert child_result_ctx.target.type is None
    assert child_result_ctx.target.run_id is not None

    # [3] Parent returns result: target = parent (current execution)
    parent_result_ctx = driver.store_contexts[3]
    assert isinstance(parent_result_ctx.target, StorageDriverWorkflowInfo)
    assert parent_result_ctx.target.id == workflow_id
    assert parent_result_ctx.target.type == "ChildWorkflowStoreMetadataTestWorkflow"
    assert parent_result_ctx.target.run_id is not None


async def test_store_metadata_child_workflow_summary(
    env: WorkflowEnvironment,
) -> None:
    """A child start's summary is stored with the child, which keeps it as its own."""
    client, driver = await _make_tracking_client(env)
    workflow_id = f"workflow-{uuid.uuid4()}"

    async with new_worker(
        client, ChildWorkflowSummaryTestWorkflow, EchoWorkflow
    ) as worker:
        await client.execute_workflow(
            ChildWorkflowSummaryTestWorkflow.run,
            "hello",
            id=workflow_id,
            task_queue=worker.task_queue,
        )

    assert driver.stored_targets[b'"child-summary"'] == [
        StorageDriverWorkflowInfo(
            namespace=client.namespace, id=f"{workflow_id}-child", type="EchoWorkflow"
        )
    ]


# Workflow definitions for gap tests


@activity.defn
async def echo_activity(input: str) -> str:
    """Simple activity that returns its input."""
    return input


@workflow.defn
class ActivityScheduleMetadataWorkflow:
    """Workflow that schedules an activity to test activity metadata on the store context."""

    @workflow.run
    async def run(self, data: str) -> str:
        return await workflow.execute_activity(
            echo_activity,
            data,
            activity_id="my-activity-id",
            schedule_to_close_timeout=timedelta(seconds=10),
        )


@workflow.defn
class SignalExternalMetadataWorkflow:
    """Workflow that signals another workflow."""

    @workflow.run
    async def run(self, target_workflow_id: str) -> None:
        await workflow.get_external_workflow_handle(target_workflow_id).signal(
            SignalWaitWorkflow.my_signal, "signal-from-workflow"
        )


@workflow.defn
class ContinueAsNewStoreMetadataWorkflow:
    @workflow.run
    async def run(self, data: str) -> str:
        if data == "first":
            workflow.continue_as_new(
                "second",
                memo={"key": "memo"},
                event_groups=[workflow.create_event_group("group", label="marker")],
            )
        workflow.continue_as_new("third", workflow=EchoWorkflow.run)


@pytest.mark.export_history(
    replay_factory=make_store_metadata_activity_scheduling_replayer
)
async def test_store_metadata_activity_scheduling(env: WorkflowEnvironment) -> None:
    """When a workflow schedules an activity, context.activity should be populated."""
    client, driver = await _make_tracking_client(env)
    workflow_id = f"workflow-{uuid.uuid4()}"

    async with new_worker(
        client,
        ActivityScheduleMetadataWorkflow,
        activities=[echo_activity],
    ) as worker:
        await client.execute_workflow(
            ActivityScheduleMetadataWorkflow.run,
            "hello",
            id=workflow_id,
            task_queue=worker.task_queue,
        )

    assert len(driver.store_contexts) == 4

    # [0] Client starts workflow
    client_ctx = driver.store_contexts[0]
    assert isinstance(client_ctx.target, StorageDriverWorkflowInfo)
    assert client_ctx.target.id == workflow_id
    assert client_ctx.target.type == "ActivityScheduleMetadataWorkflow"
    assert client_ctx.target.run_id is None

    # [1] Workflow worker schedules activity
    schedule_ctx = driver.store_contexts[1]
    assert isinstance(schedule_ctx.target, StorageDriverWorkflowInfo)
    assert schedule_ctx.target.namespace == client.namespace
    assert schedule_ctx.target.id == workflow_id
    assert schedule_ctx.target.type == "ActivityScheduleMetadataWorkflow"
    assert schedule_ctx.target.run_id is not None

    # [2] Activity worker completes
    execute_ctx = driver.store_contexts[2]
    assert isinstance(execute_ctx.target, StorageDriverWorkflowInfo)
    assert execute_ctx.target.namespace == client.namespace
    assert execute_ctx.target.id == workflow_id
    assert execute_ctx.target.type == "ActivityScheduleMetadataWorkflow"
    assert execute_ctx.target.run_id is not None

    # [3] Workflow returns result
    result_ctx = driver.store_contexts[3]
    assert isinstance(result_ctx.target, StorageDriverWorkflowInfo)
    assert result_ctx.target.id == workflow_id
    assert result_ctx.target.type == "ActivityScheduleMetadataWorkflow"
    assert result_ctx.target.run_id is not None


@pytest.mark.export_history(
    replay_factory=make_store_metadata_signal_external_workflow_replayer
)
async def test_store_metadata_signal_external_workflow(
    env: WorkflowEnvironment,
) -> None:
    """Signaling an external workflow should set workflow.id to the target."""
    client, driver = await _make_tracking_client(env)
    target_workflow_id = f"target-{uuid.uuid4()}"
    sender_workflow_id = f"sender-{uuid.uuid4()}"

    async with new_worker(
        client,
        SignalExternalMetadataWorkflow,
        SignalWaitWorkflow,
    ) as worker:
        # Start the target workflow first
        target_handle = await client.start_workflow(
            SignalWaitWorkflow.run,
            "waiting",
            id=target_workflow_id,
            task_queue=worker.task_queue,
        )
        # Start the sender which will signal the target
        await client.execute_workflow(
            SignalExternalMetadataWorkflow.run,
            target_workflow_id,
            id=sender_workflow_id,
            task_queue=worker.task_queue,
        )
        await target_handle.result()

    assert len(driver.store_contexts) == 5

    # [0] Client starts target workflow (SignalWaitWorkflow)
    target_start_ctx = driver.store_contexts[0]
    assert isinstance(target_start_ctx.target, StorageDriverWorkflowInfo)
    assert target_start_ctx.target.id == target_workflow_id
    assert target_start_ctx.target.type == "SignalWaitWorkflow"
    assert target_start_ctx.target.run_id is None

    # [1] Client starts sender workflow (SignalExternalMetadataWorkflow)
    sender_start_ctx = driver.store_contexts[1]
    assert isinstance(sender_start_ctx.target, StorageDriverWorkflowInfo)
    assert sender_start_ctx.target.id == sender_workflow_id
    assert sender_start_ctx.target.type == "SignalExternalMetadataWorkflow"
    assert sender_start_ctx.target.run_id is None

    # [2] Sender signals target: target = the workflow being signaled
    signal_ctx = driver.store_contexts[2]
    assert isinstance(signal_ctx.target, StorageDriverWorkflowInfo)
    assert signal_ctx.target.id == target_workflow_id
    assert signal_ctx.target.type is None
    assert signal_ctx.target.run_id is None

    # [3] and [4] are the sender and target workflow completions in some order.
    # The sender's WFT 2 (after signal resolution) and the target's WFT (after
    # receiving the signal) are both scheduled by the server at nearly the same
    # time, so the order of their completions is non-deterministic.
    completion_ctxs = {
        ctx.target.id: ctx
        for ctx in driver.store_contexts[3:5]
        if isinstance(ctx.target, StorageDriverWorkflowInfo) and ctx.target.id
    }
    assert sender_workflow_id in completion_ctxs
    assert target_workflow_id in completion_ctxs

    sender_result_ctx = completion_ctxs[sender_workflow_id]
    assert isinstance(sender_result_ctx.target, StorageDriverWorkflowInfo)
    assert sender_result_ctx.target.run_id is not None

    target_result_ctx = completion_ctxs[target_workflow_id]
    assert isinstance(target_result_ctx.target, StorageDriverWorkflowInfo)
    assert target_result_ctx.target.run_id is not None


async def test_store_metadata_continue_as_new(env: WorkflowEnvironment) -> None:
    """Continue-as-new payloads should target the next run, and its Event Group
    markers the run that continued."""
    client, driver = await _make_tracking_client(env)
    workflow_id = f"workflow-{uuid.uuid4()}"

    async with new_worker(
        client, ContinueAsNewStoreMetadataWorkflow, EchoWorkflow
    ) as worker:
        handle = await client.start_workflow(
            ContinueAsNewStoreMetadataWorkflow.run,
            "first",
            id=workflow_id,
            task_queue=worker.task_queue,
        )
        assert await handle.result() == "third"
        last_run_id = (await handle.describe()).run_id

    def target(workflow_type: str, run_id: str | None) -> StorageDriverWorkflowInfo:
        return StorageDriverWorkflowInfo(
            namespace=client.namespace,
            id=workflow_id,
            type=workflow_type,
            run_id=run_id,
        )

    assert driver.stored_targets == {
        b'"first"': [target("ContinueAsNewStoreMetadataWorkflow", None)],
        b'"marker"': [
            target("ContinueAsNewStoreMetadataWorkflow", handle.first_execution_run_id)
        ],
        b'"second"': [target("ContinueAsNewStoreMetadataWorkflow", None)],
        b'"memo"': [target("ContinueAsNewStoreMetadataWorkflow", None)],
        # The last run returns its input
        b'"third"': [
            target("EchoWorkflow", None),
            target("EchoWorkflow", last_run_id),
        ],
    }


async def test_store_metadata_standalone_activity(env: WorkflowEnvironment) -> None:
    """Standalone activity worker should use StorageDriverActivityInfo as target."""
    if env.supports_time_skipping_v1:
        pytest.skip(
            "Java test server: https://github.com/temporalio/sdk-java/issues/2741"
        )
    client, driver = await _make_tracking_client(env)
    activity_id = f"activity-{uuid.uuid4()}"

    async with new_worker(client, activities=[echo_activity]) as worker:
        await client.execute_activity(
            echo_activity,
            "hello",
            id=activity_id,
            task_queue=worker.task_queue,
            schedule_to_close_timeout=timedelta(seconds=30),
        )

    assert len(driver.store_contexts) == 2

    client_ctx = driver.store_contexts[0]
    # [0] Client schedules standalone activity
    assert isinstance(client_ctx.target, StorageDriverActivityInfo)
    assert client_ctx.target.namespace == client.namespace
    assert client_ctx.target.id == activity_id
    assert client_ctx.target.type == "echo_activity"
    assert client_ctx.target.run_id is None

    # [1] Activity worker completes: target = activity (no parent workflow)
    execute_ctx = driver.store_contexts[1]
    assert isinstance(execute_ctx.target, StorageDriverActivityInfo)
    assert execute_ctx.target.namespace == client.namespace
    assert execute_ctx.target.id == activity_id
    assert execute_ctx.target.type == "echo_activity"
    assert execute_ctx.target.run_id is not None


class AsyncCompletedActivity:
    def __init__(self) -> None:
        self.task_token: asyncio.Future[bytes] = asyncio.Future()

    @activity.defn
    async def run(self, _arg: str) -> str:
        self.task_token.set_result(activity.info().task_token)
        activity.raise_complete_async()


@workflow.defn
class AsyncCompletedActivityWorkflow:
    @workflow.run
    async def run(self, arg: str) -> str:
        return await workflow.execute_activity(
            "run", arg, start_to_close_timeout=timedelta(seconds=30)
        )


@pytest.mark.export_history(
    replay_factory=make_store_and_select_contexts_carry_ambient_namespace_replayer
)
async def test_store_and_select_contexts_carry_ambient_namespace(
    env: WorkflowEnvironment,
) -> None:
    driver = ContextTrackingStorageDriver()
    select_contexts: list[StorageDriverSelectContext] = []

    def selector(context: StorageDriverSelectContext, _: Payload) -> StorageDriver:
        select_contexts.append(context)
        return driver

    client = await env.connect_client(
        data_converter=dataclasses.replace(
            temporalio.converter.default(),
            external_storage=ExternalStorage(
                drivers=[driver],
                driver_selector=selector,
                payload_size_threshold=0,
            ),
        ),
    )
    async_activity = AsyncCompletedActivity()

    async with new_worker(
        client, AsyncCompletedActivityWorkflow, activities=[async_activity.run]
    ) as worker:
        handle = await client.start_workflow(
            AsyncCompletedActivityWorkflow.run,
            "input",
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        task_token = await asyncio.wait_for(async_activity.task_token, timeout=10)
        await client.get_async_activity_handle(task_token=task_token).complete(
            "async result"
        )
        assert await handle.result() == "async result"

    assert len(driver.store_contexts) == 4
    assert len(select_contexts) == len(driver.store_contexts)
    for store_ctx, select_ctx in zip(driver.store_contexts, select_contexts):
        assert store_ctx.namespace == client.namespace
        assert select_ctx.namespace == client.namespace
        assert select_ctx.target == store_ctx.target

    client_start, worker_schedule, token_completion, worker_complete = (
        driver.store_contexts
    )
    assert isinstance(client_start.target, StorageDriverWorkflowInfo)
    assert isinstance(worker_schedule.target, StorageDriverWorkflowInfo)
    assert token_completion.target is None
    assert isinstance(worker_complete.target, StorageDriverWorkflowInfo)


LARGE_HEADER = "h" * 1024


@activity.defn
async def header_echo_activity(data: str) -> str:
    return data


@workflow.defn
class HeaderEchoWorkflow:
    @workflow.run
    async def run(self, header: str = "") -> list[str]:
        activity_header = await workflow.execute_activity(
            header_echo_activity,
            "replaced by the header",
            start_to_close_timeout=timedelta(seconds=10),
        )
        return [header, activity_header]


class LargeHeaderClientInterceptor(temporalio.client.Interceptor):
    def intercept_client(
        self, next: temporalio.client.OutboundInterceptor
    ) -> temporalio.client.OutboundInterceptor:
        return LargeHeaderClientOutboundInterceptor(next)


class LargeHeaderClientOutboundInterceptor(temporalio.client.OutboundInterceptor):
    async def start_workflow(
        self, input: temporalio.client.StartWorkflowInput
    ) -> WorkflowHandle:
        input.headers = {
            "large": temporalio.converter.default().payload_converter.to_payload(
                LARGE_HEADER
            )
        }
        return await super().start_workflow(input)


class HeaderAsArgWorkerInterceptor(temporalio.worker.Interceptor):
    """Replaces workflow and activity args with the received header, and sends a
    large header with each scheduled activity."""

    def intercept_activity(
        self, next: temporalio.worker.ActivityInboundInterceptor
    ) -> temporalio.worker.ActivityInboundInterceptor:
        return HeaderAsArgActivityInboundInterceptor(super().intercept_activity(next))

    def workflow_interceptor_class(
        self, input: temporalio.worker.WorkflowInterceptorClassInput
    ) -> type[temporalio.worker.WorkflowInboundInterceptor] | None:
        return HeaderAsArgWorkflowInboundInterceptor


class HeaderAsArgActivityInboundInterceptor(
    temporalio.worker.ActivityInboundInterceptor
):
    async def execute_activity(
        self, input: temporalio.worker.ExecuteActivityInput
    ) -> object:
        input.args = [
            temporalio.converter.default().payload_converter.from_payload(
                input.headers["large"]
            )
        ]
        return await super().execute_activity(input)


class HeaderAsArgWorkflowInboundInterceptor(
    temporalio.worker.WorkflowInboundInterceptor
):
    def init(self, outbound: temporalio.worker.WorkflowOutboundInterceptor) -> None:
        super().init(LargeHeaderWorkflowOutboundInterceptor(outbound))

    async def execute_workflow(
        self, input: temporalio.worker.ExecuteWorkflowInput
    ) -> object:
        input.args = [workflow.payload_converter().from_payload(input.headers["large"])]
        return await super().execute_workflow(input)


class LargeHeaderWorkflowOutboundInterceptor(
    temporalio.worker.WorkflowOutboundInterceptor
):
    def start_activity(
        self, input: temporalio.worker.StartActivityInput
    ) -> workflow.ActivityHandle:
        input.headers = {"large": workflow.payload_converter().to_payload(LARGE_HEADER)}
        return super().start_activity(input)


async def test_extstore_headers_stored_without_header_codec(
    env: WorkflowEnvironment,
) -> None:
    driver = InMemoryTestDriver()
    client = await env.connect_client(
        data_converter=dataclasses.replace(
            temporalio.converter.default(),
            payload_codec=RecordingPayloadCodec("binary/test-encoded"),
            external_storage=ExternalStorage(
                drivers=[driver], payload_size_threshold=512
            ),
        ),
        interceptors=[LargeHeaderClientInterceptor()],
    )

    async with new_worker(
        client,
        HeaderEchoWorkflow,
        activities=[header_echo_activity],
        interceptors=[HeaderAsArgWorkerInterceptor()],
    ) as worker:
        handle = await client.start_workflow(
            "HeaderEchoWorkflow",
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
            result_type=list[str],
        )
        assert await handle.result() == [LARGE_HEADER, LARGE_HEADER]

    history = await handle.fetch_history()
    started = history.events[0].workflow_execution_started_event_attributes
    scheduled = next(
        e.activity_task_scheduled_event_attributes
        for e in history.events
        if e.HasField("activity_task_scheduled_event_attributes")
    )
    for header in [started.header.fields["large"], scheduled.header.fields["large"]]:
        assert header.external_payloads
        assert header.metadata["encoding"] == b"binary/test-encoded"
        assert header.metadata["__temporal_external_storage_reference"] == b"true"
        [reference] = await client.data_converter._decode_reference_payload_sequence(
            [header]
        )
        [stored] = await client.data_converter._external_retrieve_payload_sequence(
            [reference]
        )
        assert stored.metadata["encoding"] != b"binary/test-encoded"


async def _connect_client_with_payload_cache(
    env: WorkflowEnvironment,
    driver: InMemoryTestDriver,
    cache: InMemoryPayloadCache,
    **kwargs: Any,
) -> Client:
    return await env.connect_client(
        data_converter=dataclasses.replace(
            temporalio.converter.default(),
            external_storage=ExternalStorage(
                drivers=[driver],
                payload_size_threshold=512,
            ),
        ),
        payload_cache=cache,
        **kwargs,
    )


@pytest.mark.parametrize(
    ("metric_prefix", "hit_metric_name"),
    [
        (None, "temporal_payload_cache_lookup_hit"),
        ("custom_", "custom_payload_cache_lookup_hit"),
    ],
)
async def test_extstore_worker_uses_client_payload_cache_with_metrics(
    env: WorkflowEnvironment, metric_prefix: str | None, hit_metric_name: str
):
    """The worker reads payloads that the client and the worker itself stored from
    the client's cache, and each cache hit is recorded once, by the worker or the
    client that looked it up."""
    buffer = MetricBuffer(10000)
    runtime = Runtime(
        telemetry=TelemetryConfig(metrics=buffer, metric_prefix=metric_prefix)
    )
    driver = InMemoryTestDriver()
    cache = InMemoryPayloadCache()
    client = await _connect_client_with_payload_cache(
        env, driver, cache, runtime=runtime
    )

    async with new_worker(
        client, ExtStoreWorkflow, activities=[ext_store_activity]
    ) as worker:
        assert worker._workflow_worker
        worker_storage = worker._workflow_worker._data_converter.external_storage
        assert worker_storage
        worker_cache = worker_storage._payload_cache
        assert isinstance(worker_cache, _PayloadCacheWithMetrics)
        assert worker_cache._cache is cache

        result = await client.execute_workflow(
            ExtStoreWorkflow.run,
            ExtStoreWorkflowInput(
                input_data="wi" * 512,
                activity_input_size=1024,
                activity_output_size=1024,
                output_size=1024,
            ),
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )

    assert result == "wo" * 512
    assert driver._retrieve_calls == 0
    hits = [
        update
        for update in buffer.retrieve_updates()
        if update.metric.name == hit_metric_name
    ]
    worker_hits = [update for update in hits if "task_queue" in update.attributes]
    client_hits = [update for update in hits if "task_queue" not in update.attributes]
    assert sum(update.value for update in worker_hits) == 3
    for update in worker_hits:
        assert update.attributes["namespace"] == client.namespace
        assert update.attributes["task_queue"] == worker.task_queue
    assert sum(update.value for update in client_hits) == 1
    for update in client_hits:
        assert update.attributes["namespace"] == client.namespace


@activity.defn
async def fetch_result_with_activity_client(workflow_id: str) -> int:
    """Activity that fetches a workflow result with the activity's client."""
    result = await activity.client().get_workflow_handle(workflow_id).result()
    return len(result)


@workflow.defn
class FetchResultWithActivityClientWorkflow:
    """Workflow that runs an activity which fetches another workflow's result."""

    @workflow.run
    async def run(self, workflow_id: str) -> int:
        return await workflow.execute_activity(
            fetch_result_with_activity_client,
            workflow_id,
            schedule_to_close_timeout=timedelta(seconds=10),
        )


async def test_extstore_activity_client_records_payload_cache_metrics(
    env: WorkflowEnvironment,
):
    """A client used inside an activity records cache hits tagged with the
    namespace only."""
    buffer = MetricBuffer(10000)
    runtime = Runtime(telemetry=TelemetryConfig(metrics=buffer))
    driver = InMemoryTestDriver()
    client = await _connect_client_with_payload_cache(
        env, driver, InMemoryPayloadCache(), runtime=runtime
    )

    async with new_worker(
        client,
        ExtStoreWorkflow,
        FetchResultWithActivityClientWorkflow,
        activities=[ext_store_activity, fetch_result_with_activity_client],
    ) as worker:
        handle = await client.start_workflow(
            ExtStoreWorkflow.run,
            ExtStoreWorkflowInput(
                input_data="wi" * 512,
                activity_input_size=10,
                activity_output_size=10,
                output_size=1024,
            ),
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        while (await handle.describe()).status != WorkflowExecutionStatus.COMPLETED:
            await asyncio.sleep(0.1)
        buffer.retrieve_updates()

        length = await client.execute_workflow(
            FetchResultWithActivityClientWorkflow.run,
            handle.id,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )

    assert length == 1024
    assert driver._retrieve_calls == 0
    hits = [
        update
        for update in buffer.retrieve_updates()
        if update.metric.name == "temporal_payload_cache_lookup_hit"
    ]
    assert sum(update.value for update in hits) == 1
    assert hits[0].attributes["namespace"] == client.namespace
    assert "task_queue" not in hits[0].attributes
