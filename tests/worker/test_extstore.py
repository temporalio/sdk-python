import asyncio
import contextlib
import dataclasses
import json
import uuid
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from unittest import mock

import nexusrpc
import pytest
from google.protobuf import json_format
from nexusrpc.handler import StartOperationContext, service_handler, sync_operation

import temporalio
import temporalio.bridge.client
import temporalio.bridge.proto.workflow_completion
import temporalio.bridge.worker
import temporalio.client
import temporalio.converter
import temporalio.worker
from temporalio import activity, workflow
from temporalio.api.common.v1 import Payload
from temporalio.client import (
    Client,
    WorkflowFailureError,
    WorkflowHandle,
    WorkflowHistory,
)
from temporalio.common import RetryPolicy
from temporalio.converter import (
    ActivitySerializationContext,
    ExternalStorage,
    ExternalStorageConcurrency,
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
from temporalio.exceptions import ActivityError, ApplicationError
from temporalio.testing._workflow import WorkflowEnvironment
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner
from tests.helpers import assert_task_fail_eventually, new_worker
from tests.helpers.nexus import make_nexus_endpoint_name
from tests.test_extstore import InMemoryTestDriver, RecordingPayloadCodec, _settle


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


async def test_extstore_activity_input_no_retrieve(
    env: WorkflowEnvironment,
):
    """When the driver's retrieve returns no payloads for an externalized
    activity input, the activity fails and the workflow terminates with a
    WorkflowFailureError wrapping an ActivityError."""
    driver = BadTestDriver(no_retrieve=True)

    client = await env.connect_client(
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
        assert err.value.cause.cause.message == "Failed decoding arguments"


async def test_extstore_activity_result_no_store(
    env: WorkflowEnvironment,
):
    """When the driver's store returns no claims for an activity result that
    exceeds the size threshold, the activity fails to complete and the workflow
    terminates with a WorkflowFailureError wrapping an ActivityError."""
    driver = BadTestDriver(no_store=True)

    client = await env.connect_client(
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
        assert (
            err.value.cause.cause.message
            == "Driver 'bad-driver' returned 0 claims, expected 1"
        )
        assert err.value.cause.cause.type == "ValueError"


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

    worker_client = await env.connect_client()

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

        await assert_task_fail_eventually(handle)


async def test_extstore_payload_not_found_fails_workflow(
    env: WorkflowEnvironment,
):
    """When a non-retryable ApplicationError is raised while retrieving workflow input,
    the workflow must fail terminally (not retry as a task failure).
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

        with pytest.raises(WorkflowFailureError) as exc_info:
            await handle.result()

        assert isinstance(exc_info.value.cause, ApplicationError)
        assert (
            exc_info.value.cause.message
            == "Payload not found because the bucket does not exist."
        )
        assert exc_info.value.cause.type == "BucketNotFoundError"
        assert exc_info.value.cause.non_retryable is True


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


@pytest.mark.usefixtures("encode_storage_references")
async def test_extstore_reference_payloads_codec_encoded_in_history(
    env: WorkflowEnvironment,
) -> None:
    """Every reference payload written to history by the client, workflow
    worker, and activity worker is codec-encoded and marked, and the history
    replays."""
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
        assert payload.metadata["encoding"] == b"binary/test-encoded"
        assert payload.metadata["__temporal_external_storage_reference"] == b"true"
        assert payload.external_payloads[0].size_bytes > 0

    await Replayer(
        workflows=[ExtStoreWorkflow], data_converter=data_converter
    ).replay_workflow(history)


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


@pytest.mark.usefixtures("encode_storage_references")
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


async def test_replay_decodes_encoded_references_while_writing_them_is_off() -> None:
    """A history whose references were codec-encoded and marked replays while
    writing encoded references is off. It was recorded from this branch with
    writing turned on, as a later release will write them."""
    history, driver, references = _load_recorded_history("encoded_references")
    for reference in references:
        assert reference.metadata["encoding"] == b"binary/test-encoded"
        assert reference.metadata["__temporal_external_storage_reference"] == b"true"

    await _replay_recorded_history(history, driver)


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
    # InMemoryTestDriver raises ApplicationError for absent keys.
    # ApplicationError is re-raised without wrapping, so it propagates
    # through decode_activation (before the workflow task runs).  The core SDK
    # receives an activation failure, issues a FailWorkflow command, but the
    # next history event is ActivityTaskScheduled — causing a NondeterminismError.
    assert isinstance(result.replay_failure, workflow.NondeterminismError)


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


class ContextTrackingStorageDriver(StorageDriver):
    """In-memory driver that records the store context on each store/retrieve."""

    def __init__(self) -> None:
        self._storage: dict[str, bytes] = {}
        self.store_contexts: list[StorageDriverStoreContext] = []

    def name(self) -> str:
        return "context-tracking"

    async def store(
        self,
        context: StorageDriverStoreContext,
        payloads: Sequence[Payload],
    ) -> list[StorageDriverClaim]:
        self.store_contexts.append(context)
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


@workflow.defn
class ContinueAsNewExtStoreWorkflow:
    """Workflow that continues-as-new once with a large payload.

    Run 1: called with large_payload, waits for signal, calls continue_as_new with same payload.
    Run 2: called with large_payload again (from CaN), returns immediately.
    """

    def __init__(self) -> None:
        self._proceed = False

    @workflow.run
    async def run(self, large_payload: str) -> str:
        if workflow.info().continued_run_id is None:
            await workflow.wait_condition(lambda: self._proceed)
            workflow.continue_as_new(large_payload)
        return "done"

    @workflow.signal
    def proceed(self) -> None:
        self._proceed = True


async def test_extstore_continue_as_new_result_stored_under_current_run(
    env: WorkflowEnvironment,
) -> None:
    """A CaN continuation's result payloads are stored under the continuation's
    own run_id, not under the originating run's run_id.
    """
    client, driver = await _make_tracking_client(env)

    async with new_worker(client, ContinueAsNewExtStoreWorkflow) as worker:
        handle = await client.start_workflow(
            ContinueAsNewExtStoreWorkflow.run,
            "x" * 1024,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        # Capture the first run_id before signalling the workflow to proceed.
        first_run_id = (await handle.describe()).run_id
        await handle.signal(ContinueAsNewExtStoreWorkflow.proceed)
        await handle.result()
        last_run_id = (await handle.describe()).run_id
    assert len(driver.store_contexts) == 3

    # [0] Client starts workflow
    client_ctx = driver.store_contexts[0]
    assert isinstance(client_ctx.target, StorageDriverWorkflowInfo)
    assert client_ctx.target.run_id is None

    # [1] Workflow 1 encodes CaN args
    can_args_ctx = driver.store_contexts[1]
    assert isinstance(can_args_ctx.target, StorageDriverWorkflowInfo)
    assert can_args_ctx.target.run_id == first_run_id

    # [2] Workflow 2 encodes result in its own context
    result_ctx = driver.store_contexts[2]
    assert isinstance(result_ctx.target, StorageDriverWorkflowInfo)
    assert result_ctx.target.run_id is not None
    assert result_ctx.target.run_id == last_run_id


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


@pytest.mark.usefixtures("encode_storage_references")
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


class _HeldStoreDriver(InMemoryTestDriver):
    """Holds every store inside its permit until released, recording how many
    stores have been requested and how many are in flight at once."""

    def __init__(self) -> None:
        super().__init__()
        self.requested = 0
        self.in_flight = 0
        self.peak = 0
        self._changed = asyncio.Event()
        self._released = asyncio.Event()

    def release(self) -> None:
        self._released.set()

    async def wait_until(self, condition: Callable[[], bool]) -> None:
        # The timeout only stops a broken limiter from hanging the test.
        async def wait() -> None:
            while not condition():
                self._changed.clear()
                await self._changed.wait()

        await asyncio.wait_for(wait(), timeout=10)

    async def store(
        self,
        context: StorageDriverStoreContext,
        payloads: Sequence[Payload],
    ) -> list[StorageDriverClaim]:
        async def one(payload: Payload) -> StorageDriverClaim:
            self.requested += 1
            self._changed.set()
            async with context.limiter.permit(payload):
                self.in_flight += 1
                self.peak = max(self.peak, self.in_flight)
                self._changed.set()
                try:
                    await self._released.wait()
                    claims = await InMemoryTestDriver.store(self, context, [payload])
                    return claims[0]
                finally:
                    self.in_flight -= 1

        return list(await asyncio.gather(*[one(p) for p in payloads]))

    async def retrieve(
        self,
        context: StorageDriverRetrieveContext,
        claims: Sequence[StorageDriverClaim],
    ) -> list[Payload]:
        async def one(claim: StorageDriverClaim) -> Payload:
            async with context.limiter.permit(claim):
                payloads = await InMemoryTestDriver.retrieve(self, context, [claim])
                return payloads[0]

        return list(await asyncio.gather(*[one(c) for c in claims]))


@activity.defn
async def large_input_length(data: str) -> int:
    return len(data)


@workflow.defn
class ManyLargeActivityInputsWorkflow:
    """Schedules every activity in one workflow task, so a single completion
    carries all of their large inputs."""

    @workflow.run
    async def run(self, activity_count: int) -> list[int]:
        return list(
            await asyncio.gather(
                *[
                    workflow.execute_activity(
                        large_input_length,
                        "x" * 2048,
                        schedule_to_close_timeout=timedelta(seconds=10),
                    )
                    for _ in range(activity_count)
                ]
            )
        )


async def _connect_with_held_driver(
    env: WorkflowEnvironment,
    driver: _HeldStoreDriver,
    concurrency: ExternalStorageConcurrency,
) -> Client:
    return await env.connect_client(
        data_converter=dataclasses.replace(
            temporalio.converter.default(),
            external_storage=ExternalStorage(
                drivers=[driver],
                payload_size_threshold=1024,
                concurrency=concurrency,
            ),
        ),
    )


async def test_extstore_workflow_completion_respects_max_operations_per_message(
    env: WorkflowEnvironment,
) -> None:
    driver = _HeldStoreDriver()
    client = await _connect_with_held_driver(
        env,
        driver,
        ExternalStorageConcurrency(
            max_driver_operations=100, max_operations_per_message=2
        ),
    )

    async with new_worker(
        client, ManyLargeActivityInputsWorkflow, activities=[large_input_length]
    ) as worker:
        handle = await client.start_workflow(
            ManyLargeActivityInputsWorkflow.run,
            5,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        # The payload visitor also caps visits per message, so the other stores
        # wait before reaching the driver.
        await driver.wait_until(lambda: driver.in_flight == 2)
        await _settle()
        assert driver.in_flight == 2

        driver.release()
        assert await handle.result() == [2048] * 5

    assert driver.peak == 2


async def test_extstore_max_driver_operations_shared_across_workflows(
    env: WorkflowEnvironment,
) -> None:
    """Each completion stores 2 payloads and the worker allows 3 at once, so the
    second workflow's completion can only start one store until the first
    finishes."""
    driver = _HeldStoreDriver()
    client = await _connect_with_held_driver(
        env,
        driver,
        ExternalStorageConcurrency(
            max_driver_operations=3, max_operations_per_message=10
        ),
    )

    async with new_worker(
        client, ManyLargeActivityInputsWorkflow, activities=[large_input_length]
    ) as worker:
        handles = [
            await client.start_workflow(
                ManyLargeActivityInputsWorkflow.run,
                2,
                id=f"workflow-{uuid.uuid4()}",
                task_queue=worker.task_queue,
            )
            for _ in range(2)
        ]
        await driver.wait_until(lambda: driver.requested == 4)
        await _settle()
        assert driver.in_flight == 3

        driver.release()
        for handle in handles:
            assert await handle.result() == [2048, 2048]

    assert driver.peak == 3


_LARGE_DATA = "x" * 2048


@activity.defn
async def large_result() -> str:
    return _LARGE_DATA


@workflow.defn
class LargeActivityResultWorkflow:
    @workflow.run
    async def run(self) -> int:
        result = await workflow.execute_activity(
            large_result, schedule_to_close_timeout=timedelta(seconds=10)
        )
        return len(result)


@nexusrpc.service
class LargeResultNexusService:
    large_result_op: nexusrpc.Operation[None, str]


@service_handler(service=LargeResultNexusService)
class LargeResultNexusServiceHandler:
    @sync_operation
    async def large_result_op(self, _ctx: StartOperationContext, _input: None) -> str:
        return _LARGE_DATA


@workflow.defn
class LargeNexusResultWorkflow:
    @workflow.run
    async def run(self, task_queue: str) -> int:
        nexus_client = workflow.create_nexus_client(
            service=LargeResultNexusService,
            endpoint=make_nexus_endpoint_name(task_queue),
        )
        result = await nexus_client.execute_operation(
            LargeResultNexusService.large_result_op, None
        )
        return len(result)


def _start_unrun_workflow_with_large_input(client: Client) -> asyncio.Task:
    """Starts a workflow no worker polls for, so the only store is the client's
    store of its input."""
    return asyncio.create_task(
        client.start_workflow(
            "UnregisteredWorkflow",
            _LARGE_DATA,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=f"tq-{uuid.uuid4()}",
        )
    )


@pytest.mark.parametrize("active_config", [False, True])
async def test_extstore_client_rebuilt_from_config_gets_its_own_driver_operation_limit(
    env: WorkflowEnvironment, active_config: bool
) -> None:
    driver = _HeldStoreDriver()
    client = await _connect_with_held_driver(
        env, driver, ExternalStorageConcurrency(max_driver_operations=1)
    )
    rebuilt_client = Client(**client.config(active_config=active_config))

    starts = [
        _start_unrun_workflow_with_large_input(client),
        _start_unrun_workflow_with_large_input(client),
        _start_unrun_workflow_with_large_input(rebuilt_client),
    ]
    await driver.wait_until(lambda: driver.requested == 3)
    await _settle()
    # One store from each client. The original's second store waits.
    assert driver.in_flight == 2

    driver.release()
    await asyncio.gather(*starts)
    assert driver.peak == 2


async def test_extstore_client_data_converter_is_the_one_passed_in(
    env: WorkflowEnvironment,
) -> None:
    """The client's driver operation limit stays internal, so the public
    converter holds no state tied to the client's event loop."""
    data_converter = dataclasses.replace(
        temporalio.converter.default(),
        external_storage=ExternalStorage(drivers=[InMemoryTestDriver()]),
    )
    client = await env.connect_client(data_converter=data_converter)
    assert client.data_converter is data_converter


async def test_extstore_worker_driver_operation_limit_is_separate_from_client(
    env: WorkflowEnvironment,
) -> None:
    driver = _HeldStoreDriver()
    client = await _connect_with_held_driver(
        env, driver, ExternalStorageConcurrency(max_driver_operations=1)
    )

    async with new_worker(
        client, LargeActivityResultWorkflow, activities=[large_result]
    ) as worker:
        handle = await client.start_workflow(
            LargeActivityResultWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        # The worker stores the activity result.
        await driver.wait_until(lambda: driver.requested == 1)
        client_start = _start_unrun_workflow_with_large_input(client)
        await driver.wait_until(lambda: driver.requested == 2)
        await _settle()
        assert driver.in_flight == 2

        driver.release()
        await client_start
        assert await handle.result() == len(_LARGE_DATA)

    assert driver.peak == 2


@pytest.mark.requires_local_server
async def test_extstore_workflow_activity_and_nexus_workers_share_driver_operation_limit(
    env: WorkflowEnvironment,
) -> None:
    if env.supports_time_skipping:
        pytest.skip("Nexus tests don't work with the Java test server")
    driver = _HeldStoreDriver()
    client = await _connect_with_held_driver(
        env, driver, ExternalStorageConcurrency(max_driver_operations=1)
    )

    async with new_worker(
        client,
        ManyLargeActivityInputsWorkflow,
        LargeActivityResultWorkflow,
        LargeNexusResultWorkflow,
        activities=[large_input_length, large_result],
        nexus_service_handlers=[LargeResultNexusServiceHandler()],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ) as worker:
        await env.create_nexus_endpoint(
            make_nexus_endpoint_name(worker.task_queue), worker.task_queue
        )
        # Each workflow causes exactly one store: a workflow completion, an
        # activity result and a Nexus operation result.
        handles = [
            await client.start_workflow(
                ManyLargeActivityInputsWorkflow.run,
                1,
                id=f"workflow-{uuid.uuid4()}",
                task_queue=worker.task_queue,
            ),
            await client.start_workflow(
                LargeActivityResultWorkflow.run,
                id=f"workflow-{uuid.uuid4()}",
                task_queue=worker.task_queue,
            ),
            await client.start_workflow(
                LargeNexusResultWorkflow.run,
                worker.task_queue,
                id=f"workflow-{uuid.uuid4()}",
                task_queue=worker.task_queue,
            ),
        ]
        await driver.wait_until(lambda: driver.requested == 3)
        await _settle()
        assert driver.in_flight == 1

        driver.release()
        assert [await handle.result() for handle in handles] == [
            [len(_LARGE_DATA)],
            len(_LARGE_DATA),
            len(_LARGE_DATA),
        ]

    assert driver.peak == 1
