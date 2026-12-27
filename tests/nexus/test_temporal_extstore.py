"""Integration tests for external storage with Nexus task processing.

Mirrors sdk-typescript's test-integration-extstore-nexus. A caller workflow
invokes a Nexus operation whose input and/or result is large enough to be
offloaded to external storage. Verifies that the offloaded input is retrieved
before the handler runs, that a large synchronous result is offloaded when
completing the task (and retrieved by the caller), and that a transient
storage-driver failure fails the Nexus task retryably and then recovers.
"""

from __future__ import annotations

import dataclasses
import json
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import nexusrpc
import pytest
from nexusrpc.handler import (
    StartOperationContext,
    service_handler,
    sync_operation,
)

import temporalio.converter
import temporalio.worker
from temporalio import activity, nexus, workflow
from temporalio.api.common.v1 import Payload
from temporalio.client import Client, WorkflowUpdateStage
from temporalio.converter import (
    ExternalStorage,
    NexusSerializationContext,
    PayloadCodec,
    StorageDriverClaim,
    StorageDriverNexusInfo,
    StorageDriverRetrieveContext,
    StorageDriverStoreContext,
    StorageDriverWorkflowInfo,
)
from temporalio.testing import WorkflowEnvironment
from temporalio.types import MethodAsyncSingleParam
from temporalio.worker import UnsandboxedWorkflowRunner, Worker
from tests.helpers import assert_eq_eventually
from tests.helpers.nexus import make_nexus_endpoint_name
from tests.test_extstore import InMemoryTestDriver, RecordingPayloadCodec


def _extstore_replayer(
    driver: InMemoryTestDriver, *, payload_codec: PayloadCodec | None = None
) -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[BigResultOpCallerWorkflow, SizeOpCallerWorkflow],
        data_converter=temporalio.converter.DataConverter(
            payload_codec=payload_codec,
            external_storage=temporalio.converter.ExternalStorage(
                drivers=[driver],
                payload_size_threshold=PAYLOAD_SIZE_THRESHOLD,
            ),
        ),
        workflow_runner=temporalio.worker.UnsandboxedWorkflowRunner(),
    )


def make_nexus_operation_input_offloaded_and_retrieved_replayer() -> (
    temporalio.worker.Replayer
):
    return _extstore_replayer(InMemoryTestDriver())


def make_nexus_operation_input_reference_encoded_with_codec_replayer() -> (
    temporalio.worker.Replayer
):
    return _extstore_replayer(
        InMemoryTestDriver(),
        payload_codec=RecordingPayloadCodec("binary/test-encoded"),
    )


def make_nexus_operation_transient_retrieve_failure_recovers_replayer() -> (
    temporalio.worker.Replayer
):
    return _extstore_replayer(TransientFailureDriver(fail_first_retrieve=True))


def make_nexus_operation_transient_store_failure_recovers_replayer() -> (
    temporalio.worker.Replayer
):
    return _extstore_replayer(TransientFailureDriver(fail_first_store=True))


# Cloud CI's namespace credentials cannot manage Nexus endpoints.
# See https://github.com/temporalio/sdk-python/issues/1704.
pytestmark = pytest.mark.requires_local_server

PAYLOAD_SIZE = 4096
PAYLOAD_SIZE_THRESHOLD = 1024


@nexusrpc.service
class ExtStoreNexusService:
    size_op: nexusrpc.Operation[str, int]
    big_result_op: nexusrpc.Operation[int, str]


@service_handler(service=ExtStoreNexusService)
class ExtStoreNexusServiceHandler:
    @sync_operation
    async def size_op(self, _ctx: StartOperationContext, data: str) -> int:
        return len(data)

    @sync_operation
    async def big_result_op(self, _ctx: StartOperationContext, size: int) -> str:
        return "x" * size


@workflow.defn
class SizeOpCallerWorkflow:
    """Calls ``size_op`` with a large input (offloaded) and returns its length."""

    @workflow.run
    async def run(self, task_queue: str) -> int:
        nexus_client = workflow.create_nexus_client(
            service=ExtStoreNexusService,
            endpoint=make_nexus_endpoint_name(task_queue),
        )
        return await nexus_client.execute_operation(
            ExtStoreNexusService.size_op, "x" * PAYLOAD_SIZE
        )


@workflow.defn
class BigResultOpCallerWorkflow:
    """Calls ``big_result_op`` (whose result is offloaded) and returns its length."""

    @workflow.run
    async def run(self, task_queue: str) -> int:
        nexus_client = workflow.create_nexus_client(
            service=ExtStoreNexusService,
            endpoint=make_nexus_endpoint_name(task_queue),
        )
        result = await nexus_client.execute_operation(
            ExtStoreNexusService.big_result_op, PAYLOAD_SIZE
        )
        return len(result)


class TransientFailureDriver(InMemoryTestDriver):
    """In-memory driver that fails the first store and/or retrieve call, then
    behaves normally. Simulates a transient storage-driver outage."""

    def __init__(
        self,
        *,
        fail_first_store: bool = False,
        fail_first_retrieve: bool = False,
        driver_name: str = "test-driver",
    ):
        super().__init__(driver_name=driver_name)
        self._fail_first_store = fail_first_store
        self._fail_first_retrieve = fail_first_retrieve
        self.store_attempts = 0
        self.retrieve_attempts = 0

    async def store(
        self,
        context: StorageDriverStoreContext,
        payloads: Sequence[Payload],
    ) -> list[StorageDriverClaim]:
        self.store_attempts += 1
        if self._fail_first_store and self.store_attempts == 1:
            raise RuntimeError("transient store failure")
        return await super().store(context, payloads)

    async def retrieve(
        self,
        context: StorageDriverRetrieveContext,
        claims: Sequence[StorageDriverClaim],
    ) -> list[Payload]:
        self.retrieve_attempts += 1
        if self._fail_first_retrieve and self.retrieve_attempts == 1:
            raise RuntimeError("transient retrieve failure")
        return await super().retrieve(context, claims)


def _client_with_extstore(
    env: WorkflowEnvironment,
    driver: InMemoryTestDriver,
    payload_codec: PayloadCodec | None = None,
    payload_size_threshold: int = PAYLOAD_SIZE_THRESHOLD,
) -> Client:
    config = env.client.config()
    config["data_converter"] = dataclasses.replace(
        temporalio.converter.default(),
        payload_codec=payload_codec,
        external_storage=ExternalStorage(
            drivers=[driver],
            payload_size_threshold=payload_size_threshold,
        ),
    )
    return Client(**config)


async def _run_caller(
    env: WorkflowEnvironment,
    driver: InMemoryTestDriver,
    workflow_run: MethodAsyncSingleParam[Any, str, int],
    *,
    payload_codec: PayloadCodec | None = None,
    workflow_id: str | None = None,
) -> int:
    client = _client_with_extstore(env, driver, payload_codec)
    task_queue = str(uuid.uuid4())
    async with Worker(
        client,
        task_queue=task_queue,
        workflows=[SizeOpCallerWorkflow, BigResultOpCallerWorkflow],
        nexus_service_handlers=[ExtStoreNexusServiceHandler()],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ):
        await env.create_nexus_endpoint(
            make_nexus_endpoint_name(task_queue), task_queue
        )
        return await client.execute_workflow(
            workflow_run,
            task_queue,
            id=workflow_id or str(uuid.uuid4()),
            task_queue=task_queue,
            execution_timeout=timedelta(seconds=30),
        )


@pytest.mark.export_history(
    replay_factory=make_nexus_operation_input_offloaded_and_retrieved_replayer
)
async def test_nexus_operation_input_offloaded_and_retrieved(env: WorkflowEnvironment):
    """The offloaded operation input is retrieved before the handler runs."""
    if env.supports_time_skipping_v1:
        pytest.skip("Nexus tests don't work with the Java test server")

    driver = InMemoryTestDriver()
    result = await _run_caller(env, driver, SizeOpCallerWorkflow.run)

    assert result == PAYLOAD_SIZE
    assert driver._store_calls >= 1
    assert driver._retrieve_calls >= 1


@pytest.mark.export_history(
    replay_factory=make_nexus_operation_input_offloaded_and_retrieved_replayer
)
async def test_nexus_operation_sync_result_offloaded_and_retrieved(
    env: WorkflowEnvironment,
):
    """A large synchronous result is offloaded and retrieved by the caller."""
    if env.supports_time_skipping_v1:
        pytest.skip("Nexus tests don't work with the Java test server")

    driver = InMemoryTestDriver()
    result = await _run_caller(env, driver, BigResultOpCallerWorkflow.run)

    assert result == PAYLOAD_SIZE
    assert driver._store_calls >= 1
    assert driver._retrieve_calls >= 1


def _assert_encoded_reference(payload: Payload) -> None:
    assert payload.metadata["encoding"] == b"binary/test-encoded"
    assert payload.metadata["__temporal_external_storage_reference"] == b"true"


@pytest.mark.export_history(
    replay_factory=make_nexus_operation_input_reference_encoded_with_codec_replayer
)
async def test_nexus_operation_input_reference_encoded_with_codec(
    env: WorkflowEnvironment,
):
    """With a codec, the operation input reference is encoded, and the Nexus
    worker decodes it before retrieving the input."""
    if env.supports_time_skipping:
        pytest.skip("Nexus tests don't work with the Java test server")

    driver = InMemoryTestDriver()
    workflow_id = str(uuid.uuid4())
    result = await _run_caller(
        env,
        driver,
        SizeOpCallerWorkflow.run,
        payload_codec=RecordingPayloadCodec("binary/test-encoded"),
        workflow_id=workflow_id,
    )

    assert result == PAYLOAD_SIZE
    history = await env.client.get_workflow_handle(workflow_id).fetch_history()
    [scheduled] = [
        e.nexus_operation_scheduled_event_attributes
        for e in history.events
        if e.HasField("nexus_operation_scheduled_event_attributes")
    ]
    _assert_encoded_reference(scheduled.input)


@pytest.mark.export_history(
    replay_factory=make_nexus_operation_input_reference_encoded_with_codec_replayer
)
async def test_nexus_operation_result_reference_encoded_with_codec(
    env: WorkflowEnvironment,
):
    """With a codec, the Nexus worker encodes the reference to an offloaded
    operation result, and the caller decodes it."""
    if env.supports_time_skipping:
        pytest.skip("Nexus tests don't work with the Java test server")

    driver = InMemoryTestDriver()
    workflow_id = str(uuid.uuid4())
    result = await _run_caller(
        env,
        driver,
        BigResultOpCallerWorkflow.run,
        payload_codec=RecordingPayloadCodec("binary/test-encoded"),
        workflow_id=workflow_id,
    )

    assert result == PAYLOAD_SIZE
    history = await env.client.get_workflow_handle(workflow_id).fetch_history()
    [completed] = [
        e.nexus_operation_completed_event_attributes
        for e in history.events
        if e.HasField("nexus_operation_completed_event_attributes")
    ]
    _assert_encoded_reference(completed.result)


@pytest.mark.export_history(
    replay_factory=make_nexus_operation_transient_retrieve_failure_recovers_replayer
)
async def test_nexus_operation_transient_retrieve_failure_recovers(
    env: WorkflowEnvironment,
):
    """A transient retrieve failure fails the task retryably; it then recovers."""
    if env.supports_time_skipping_v1:
        pytest.skip("Nexus tests don't work with the Java test server")

    driver = TransientFailureDriver(fail_first_retrieve=True)
    result = await _run_caller(env, driver, SizeOpCallerWorkflow.run)

    assert result == PAYLOAD_SIZE
    assert driver.retrieve_attempts >= 2


@pytest.mark.export_history(
    replay_factory=make_nexus_operation_transient_store_failure_recovers_replayer
)
async def test_nexus_operation_transient_store_failure_recovers(
    env: WorkflowEnvironment,
):
    """A transient store failure fails the task retryably; it then recovers."""
    if env.supports_time_skipping_v1:
        pytest.skip("Nexus tests don't work with the Java test server")

    driver = TransientFailureDriver(fail_first_store=True)
    result = await _run_caller(env, driver, BigResultOpCallerWorkflow.run)

    assert result == PAYLOAD_SIZE
    assert driver.store_attempts >= 2


class TargetRecordingDriver(InMemoryTestDriver):
    """In-memory driver that records the target each payload was stored under."""

    def __init__(self) -> None:
        super().__init__()
        self.stored: list[tuple[bytes, Any]] = []

    async def store(
        self,
        context: StorageDriverStoreContext,
        payloads: Sequence[Payload],
    ) -> list[StorageDriverClaim]:
        self.stored.extend((payload.data, context.target) for payload in payloads)
        return await super().store(context, payloads)

    def targets_of(self, value: str) -> list[Any]:
        data = json.dumps(value).encode()
        return [target for stored, target in self.stored if stored == data]


@nexusrpc.service
class TargetNexusService:
    echo_op: nexusrpc.Operation[str, str]


@service_handler(service=TargetNexusService)
class TargetNexusServiceHandler:
    @sync_operation
    async def echo_op(self, _ctx: StartOperationContext, value: str) -> str:
        return f"{value}-result"


@workflow.defn
class TargetCallerWorkflow:
    @workflow.run
    async def run(self, task_queue: str) -> None:
        nexus_client = workflow.create_nexus_client(
            service=TargetNexusService,
            endpoint=make_nexus_endpoint_name(task_queue),
        )
        await nexus_client.execute_operation(
            TargetNexusService.echo_op, "nexus-input", summary="nexus-summary"
        )


async def test_nexus_operation_payloads_stored_under_nexus_target(
    env: WorkflowEnvironment,
):
    """The caller's input and the handler's result are stored under the operation, while
    the summary the caller gives the operation stays with the calling workflow."""
    if env.supports_time_skipping_v1:
        pytest.skip("Nexus tests don't work with the Java test server")

    driver = TargetRecordingDriver()
    client = _client_with_extstore(env, driver, payload_size_threshold=0)
    task_queue = str(uuid.uuid4())
    endpoint = make_nexus_endpoint_name(task_queue)
    workflow_id = str(uuid.uuid4())
    async with Worker(
        client,
        task_queue=task_queue,
        workflows=[TargetCallerWorkflow],
        nexus_service_handlers=[TargetNexusServiceHandler()],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ):
        await env.create_nexus_endpoint(endpoint, task_queue)
        await client.execute_workflow(
            TargetCallerWorkflow.run,
            task_queue,
            id=workflow_id,
            task_queue=task_queue,
            execution_timeout=timedelta(seconds=30),
        )

    operation = StorageDriverNexusInfo(
        endpoint=endpoint, service="TargetNexusService", operation="echo_op"
    )
    assert driver.targets_of("nexus-input") == [operation]
    assert driver.targets_of("nexus-input-result") == [operation]
    [summary_target] = driver.targets_of("nexus-summary")
    assert isinstance(summary_target, StorageDriverWorkflowInfo)
    assert summary_target.id == workflow_id


@workflow.defn
class HandlerStartedWorkflow:
    @workflow.run
    async def run(self, value: str) -> str:
        return f"{value}-result"


@workflow.defn
class HandlerUpdatedWorkflow:
    def __init__(self) -> None:
        self.finished = False

    @workflow.run
    async def run(self) -> None:
        await workflow.wait_condition(lambda: self.finished)

    @workflow.update
    async def update(self, value: str) -> str:
        return f"{value}-result"

    @workflow.signal
    def finish(self) -> None:
        self.finished = True


handler_started_async_completions: list[
    tuple[bytes, NexusSerializationContext | None]
] = []


@activity.defn
async def handler_started_activity(value: str) -> str:
    if value == "async":
        info = activity.info()
        handler_started_async_completions.append(
            (info.task_token, info.nexus_serialization_context)
        )
        activity.raise_complete_async()
    return f"{value}-result"


@dataclass
class HandlerUpdateInput:
    workflow_id: str
    value: str


@service_handler
class HandlerStartedService:
    @nexus.temporal_operation
    async def start_workflow(
        self, client: nexus.TemporalNexusClient, value: str
    ) -> nexus.TemporalOperationResult[str]:
        return await client.start_workflow(
            HandlerStartedWorkflow.run, value, id=str(uuid.uuid4())
        )

    @nexus.temporal_operation
    async def start_activity(
        self, client: nexus.TemporalNexusClient, value: str
    ) -> nexus.TemporalOperationResult[str]:
        return await client.start_activity(
            handler_started_activity,
            value,
            id=str(uuid.uuid4()),
            start_to_close_timeout=timedelta(seconds=10),
        )

    @nexus.temporal_operation
    async def update_workflow(
        self, client: nexus.TemporalNexusClient, input: HandlerUpdateInput
    ) -> nexus.TemporalOperationResult[str]:
        return await client.start_workflow_update(
            input.workflow_id,
            HandlerUpdatedWorkflow.update,
            input.value,
            wait_for_stage=WorkflowUpdateStage.ACCEPTED,
        )


async def test_outcomes_returned_to_a_nexus_caller_stored_under_nexus_target(
    env: WorkflowEnvironment,
):
    """The outcomes of executions a Nexus handler started, and of an update it sent, are
    stored under the operation, including an activity completed asynchronously with the
    activity's Nexus context."""
    if env.supports_time_skipping_v1:
        pytest.skip("Nexus tests don't work with the Java test server")

    driver = TargetRecordingDriver()
    client = _client_with_extstore(env, driver, payload_size_threshold=0)
    task_queue = str(uuid.uuid4())
    endpoint = make_nexus_endpoint_name(task_queue)
    handler_started_async_completions.clear()
    async with Worker(
        client,
        task_queue=task_queue,
        workflows=[HandlerStartedWorkflow, HandlerUpdatedWorkflow],
        activities=[handler_started_activity],
        nexus_service_handlers=[HandlerStartedService()],
    ):
        await env.create_nexus_endpoint(endpoint, task_queue)
        nexus_client = client.create_nexus_client(HandlerStartedService, endpoint)
        assert (
            await nexus_client.execute_operation(
                HandlerStartedService.start_workflow, "workflow", id=str(uuid.uuid4())
            )
            == "workflow-result"
        )
        assert (
            await nexus_client.execute_operation(
                HandlerStartedService.start_activity, "activity", id=str(uuid.uuid4())
            )
            == "activity-result"
        )
        updated = await client.start_workflow(
            HandlerUpdatedWorkflow.run, id=str(uuid.uuid4()), task_queue=task_queue
        )
        assert (
            await nexus_client.execute_operation(
                HandlerStartedService.update_workflow,
                HandlerUpdateInput(workflow_id=updated.id, value="update"),
                id=str(uuid.uuid4()),
            )
            == "update-result"
        )
        await updated.signal(HandlerUpdatedWorkflow.finish)

        operation = await nexus_client.start_operation(
            HandlerStartedService.start_activity, "async", id=str(uuid.uuid4())
        )

        async def activity_started() -> bool:
            return bool(handler_started_async_completions)

        await assert_eq_eventually(True, activity_started)
        [(task_token, context)] = handler_started_async_completions
        assert context is not None
        async_handle = client.get_async_activity_handle(
            task_token=task_token
        ).with_context(context)
        await async_handle.heartbeat("async-heartbeat")
        await async_handle.complete("async-result")
        assert await operation.result() == "async-result"

    def operation_target(name: str) -> StorageDriverNexusInfo:
        return StorageDriverNexusInfo(
            endpoint=endpoint, service="HandlerStartedService", operation=name
        )

    # The standalone client stores the operation's input under the operation too
    assert driver.targets_of("workflow")[0] == operation_target("start_workflow")
    assert driver.targets_of("workflow-result") == [operation_target("start_workflow")]
    assert driver.targets_of("activity-result") == [operation_target("start_activity")]
    # The update completes as it's accepted, so the handler also returns its result
    # synchronously and stores it again
    assert set(driver.targets_of("update-result")) == {
        operation_target("update_workflow")
    }
    assert driver.targets_of("async-result") == [operation_target("start_activity")]
    # A heartbeat keeps the target of the handle it was sent through
    assert driver.targets_of("async-heartbeat") == [None]
