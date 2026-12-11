"""Worker using SDK Core. (unstable)

Nothing in this module should be considered stable. The API may change.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import (
    Any,
    TypeAlias,
)

import nexusrpc

import temporalio.bridge.client
import temporalio.bridge.proto
import temporalio.bridge.proto.activity_task
import temporalio.bridge.proto.nexus
import temporalio.bridge.proto.workflow_activation
import temporalio.bridge.proto.workflow_completion
import temporalio.bridge.runtime
import temporalio.bridge.streams
import temporalio.bridge.temporal_sdk_bridge
import temporalio.converter
import temporalio.converter._extstore
import temporalio.nexus.system
from temporalio.bridge._visitor_functions import PayloadTransformVisitor
from temporalio.bridge.temporal_sdk_bridge import (
    CustomSlotSupplier as BridgeCustomSlotSupplier,
)
from temporalio.bridge.temporal_sdk_bridge import (
    PollShutdownError,  # type: ignore # noqa: F401
)
from temporalio.nexus.system.stream_service import StreamService
from temporalio.worker._command_aware_visitor import CommandAwarePayloadVisitor

_definition = nexusrpc.get_service_definition(StreamService)
assert _definition
_STREAM_SERVICE: nexusrpc.ServiceDefinition = _definition


@dataclass
class WorkerConfig:
    """Python representation of the Rust struct for configuring a worker."""

    namespace: str
    task_queue: str
    versioning_strategy: WorkerVersioningStrategy
    identity_override: str | None
    max_cached_workflows: int
    tuner: TunerHolder
    workflow_task_poller_behavior: PollerBehavior | None
    nonsticky_to_sticky_poll_ratio: float
    activity_task_poller_behavior: PollerBehavior | None
    no_remote_activities: bool
    task_types: WorkerTaskTypes
    sticky_queue_schedule_to_start_timeout_millis: int
    max_heartbeat_throttle_interval_millis: int
    default_heartbeat_throttle_interval_millis: int
    max_activities_per_second: float | None
    max_task_queue_activities_per_second: float | None
    max_eager_activity_reservations_per_workflow_task: int
    graceful_shutdown_period_millis: int
    nondeterminism_as_workflow_fail: bool
    nondeterminism_as_workflow_fail_for_types: set[str]
    nexus_task_poller_behavior: PollerBehavior | None
    plugins: Sequence[tuple[str, str]]
    storage_drivers: set[str]
    disable_payload_error_limit: bool
    streams: temporalio.bridge.streams.WorkerStreams
    stream_replay_as_workflow_fail: bool
    stream_replay_as_workflow_fail_for_types: set[str]


@dataclass
class PollerBehaviorSimpleMaximum:
    """Python representation of the Rust struct for simple poller behavior."""

    simple_maximum: int


@dataclass
class PollerBehaviorAutoscaling:
    """Python representation of the Rust struct for autoscaling poller behavior."""

    minimum: int
    maximum: int
    initial: int


PollerBehavior: TypeAlias = PollerBehaviorSimpleMaximum | PollerBehaviorAutoscaling


@dataclass
class WorkerDeploymentVersion:
    """Python representation of the Rust struct for configuring a worker deployment version."""

    deployment_name: str
    build_id: str


@dataclass
class WorkerDeploymentOptions:
    """Python representation of the Rust struct for configuring a worker deployment options."""

    version: WorkerDeploymentVersion
    use_worker_versioning: bool
    default_versioning_behavior: int
    """An enums.v1.VersioningBehavior as an int"""


@dataclass
class WorkerVersioningStrategyNone:
    """Python representation of the Rust struct for configuring a worker versioning strategy None."""

    build_id_no_versioning: str


@dataclass
class WorkerVersioningStrategyLegacyBuildIdBased:
    """Python representation of the Rust struct for configuring a worker versioning strategy legacy Build ID-based."""

    build_id_with_versioning: str


WorkerVersioningStrategy: TypeAlias = (
    WorkerVersioningStrategyNone
    | WorkerDeploymentOptions
    | WorkerVersioningStrategyLegacyBuildIdBased
)


@dataclass
class ResourceBasedTunerConfig:
    """Python representation of the Rust struct for configuring a resource-based tuner."""

    target_memory_usage: float
    target_cpu_usage: float


@dataclass
class ResourceBasedSlotSupplier:
    """Python representation of the Rust struct for a resource-based slot supplier."""

    minimum_slots: int
    maximum_slots: int
    ramp_throttle_ms: int
    tuner_config: ResourceBasedTunerConfig


@dataclass(frozen=True)
class FixedSizeSlotSupplier:
    """Python representation of the Rust struct for a fixed-size slot supplier."""

    num_slots: int


SlotSupplier: TypeAlias = (
    FixedSizeSlotSupplier | ResourceBasedSlotSupplier | BridgeCustomSlotSupplier
)


@dataclass
class TunerHolder:
    """Python representation of the Rust struct for a tuner holder."""

    workflow_slot_supplier: SlotSupplier
    activity_slot_supplier: SlotSupplier
    local_activity_slot_supplier: SlotSupplier
    nexus_slot_supplier: SlotSupplier


@dataclass
class WorkerTaskTypes:
    """Python representation of the Rust struct for worker task types"""

    enable_workflows: bool
    enable_local_activities: bool
    enable_remote_activities: bool
    enable_nexus: bool


class Worker:
    """SDK Core worker."""

    @staticmethod
    def create(client: temporalio.bridge.client.Client, config: WorkerConfig) -> Worker:
        """Create a bridge worker from a bridge client."""
        return Worker(
            temporalio.bridge.temporal_sdk_bridge.new_worker(
                client._runtime._ref, client._ref, config
            )
        )

    @staticmethod
    def for_replay(
        runtime: temporalio.bridge.runtime.Runtime,
        config: WorkerConfig,
    ) -> tuple[Worker, temporalio.bridge.temporal_sdk_bridge.HistoryPusher]:
        """Create a bridge replay worker."""
        [
            replay_worker,
            pusher,
        ] = temporalio.bridge.temporal_sdk_bridge.new_replay_worker(
            runtime._ref, config
        )
        return Worker(replay_worker), pusher

    def __init__(self, ref: temporalio.bridge.temporal_sdk_bridge.WorkerRef) -> None:
        """Create SDK core worker from a bridge worker."""
        self._ref = ref

    async def validate(
        self,
    ) -> temporalio.bridge.proto.NamespaceInfo:
        """Validate the bridge worker."""
        return temporalio.bridge.proto.NamespaceInfo.FromString(
            await self._ref.validate()  # type: ignore[reportOptionalMemberAccess]
        )

    async def poll_workflow_activation(
        self,
    ) -> temporalio.bridge.proto.workflow_activation.WorkflowActivation:
        """Poll for a workflow activation."""
        return (
            temporalio.bridge.proto.workflow_activation.WorkflowActivation.FromString(
                await self._ref.poll_workflow_activation()  # type: ignore[reportOptionalMemberAccess]
            )
        )

    async def poll_activity_task(
        self,
    ) -> temporalio.bridge.proto.activity_task.ActivityTask:
        """Poll for an activity task."""
        return temporalio.bridge.proto.activity_task.ActivityTask.FromString(
            await self._ref.poll_activity_task()  # type: ignore[reportOptionalMemberAccess]
        )

    async def poll_nexus_task(
        self,
    ) -> temporalio.bridge.proto.nexus.NexusTask:
        """Poll for a nexus task."""
        return temporalio.bridge.proto.nexus.NexusTask.FromString(
            await self._ref.poll_nexus_task()  # type: ignore[reportOptionalMemberAccess]
        )

    async def complete_workflow_activation(
        self,
        comp: temporalio.bridge.proto.workflow_completion.WorkflowActivationCompletion,
    ) -> None:
        """Complete a workflow activation."""
        await self._ref.complete_workflow_activation(comp.SerializeToString())  # type: ignore[reportOptionalMemberAccess]

    async def complete_activity_task(
        self, comp: temporalio.bridge.proto.ActivityTaskCompletion
    ) -> None:
        """Complete an activity task."""
        await self._ref.complete_activity_task(comp.SerializeToString())  # type: ignore[reportOptionalMemberAccess]

    async def complete_nexus_task(
        self, comp: temporalio.bridge.proto.nexus.NexusTaskCompletion
    ) -> None:
        """Complete a nexus task."""
        await self._ref.complete_nexus_task(comp.SerializeToString())  # type: ignore[reportOptionalMemberAccess]

    def record_activity_heartbeat(
        self, comp: temporalio.bridge.proto.ActivityHeartbeat
    ) -> None:
        """Record an activity heartbeat."""
        self._ref.record_activity_heartbeat(comp.SerializeToString())  # type: ignore[reportOptionalMemberAccess]

    def request_workflow_eviction(self, run_id: str) -> None:
        """Request a workflow be evicted."""
        self._ref.request_workflow_eviction(run_id)  # type: ignore[reportOptionalMemberAccess]

    def replace_client(self, client: temporalio.bridge.client.Client) -> None:
        """Replace the worker client."""
        self._ref.replace_client(client._ref)  # type: ignore[reportOptionalMemberAccess]

    def initiate_shutdown(self) -> None:
        """Start shutdown of the worker."""
        self._ref.initiate_shutdown()  # type: ignore[reportOptionalMemberAccess]

    async def finalize_shutdown(self) -> None:
        """Finalize the worker.

        This will fail if shutdown hasn't completed fully due to internal
        reference count checks.
        """
        ref = self._ref
        self._ref = None
        await ref.finalize_shutdown()  # type: ignore[reportOptionalMemberAccess]


async def decode_activation(
    activation: temporalio.bridge.proto.workflow_activation.WorkflowActivation,
    data_converter: temporalio.converter.DataConverter,
    decode_headers: bool,
    storage_concurrency_limit: int,
    *,
    context_free_data_converter: temporalio.converter.DataConverter,
) -> temporalio.converter._extstore.StorageOperationMetrics:
    """Decode all payloads in the activation.

    The Record bodies of Stream jobs are decoded with
    ``context_free_data_converter``, which must have no serialization context.

    Returns:
        Metrics from any external storage retrieval operations that occurred.
    """
    await CommandAwarePayloadVisitor(
        skip_search_attributes=True,
        skip_stream_bodies=True,
    ).visit(
        PayloadTransformVisitor(data_converter._decode_reference_payload_sequence),
        activation,
    )

    metrics = temporalio.converter._extstore.StorageOperationMetrics()
    with metrics.track():
        await CommandAwarePayloadVisitor(
            skip_search_attributes=True,
            skip_stream_bodies=True,
            concurrency_limit=storage_concurrency_limit,
        ).visit(
            PayloadTransformVisitor(data_converter._external_retrieve_payload_sequence),
            activation,
        )

    if data_converter.payload_codec:
        await CommandAwarePayloadVisitor(
            skip_search_attributes=True,
            skip_headers=not decode_headers,
            skip_stream_bodies=True,
        ).visit(
            PayloadTransformVisitor(data_converter._decode_payload_sequence), activation
        )

    with metrics.track():
        await _decode_stream_bodies(activation, context_free_data_converter)

    return metrics


async def _decode_stream_bodies(
    activation: temporalio.bridge.proto.workflow_activation.WorkflowActivation,
    data_converter: temporalio.converter.DataConverter,
) -> None:
    """Decode the Record bodies of each job that resolves a Stream read.

    Any client or Workflow can read a Record, so its body can't depend on Workflow
    context. A body gets the serialization context and the storage target that the
    generated definition of the Stream operation declares. Each body gets its own codec
    call, as in client code.
    """
    for job in activation.jobs:
        if not job.HasField("resolve_stream_read"):
            continue
        read = job.resolve_stream_read
        # The lookup takes the request model of the operation. The job carries neither
        # that model nor the Stream, so the lookup gets the job.
        converter, target = _stream_data_converter(
            data_converter, StreamService.read_records, read
        )
        for record in read.page.records:
            if not record.HasField("body"):
                continue
            decoded = record.body
            if target is not None:
                [decoded] = await converter._decode_reference_payload_sequence(
                    [decoded]
                )
                [decoded] = await converter._external_retrieve_payload_sequence(
                    [decoded]
                )
            [decoded] = await converter._decode_payload_sequence([decoded])
            record.body.CopyFrom(decoded)


async def encode_completion(
    completion: temporalio.bridge.proto.workflow_completion.WorkflowActivationCompletion,
    data_converter: temporalio.converter.DataConverter,
    encode_headers: bool,
    storage_concurrency_limit: int,
    *,
    context_free_data_converter: temporalio.converter.DataConverter,
    namespace: str,
) -> temporalio.converter._extstore.StorageOperationMetrics:
    """Encode all payloads in the completion.

    The Record bodies of Stream commands are encoded with
    ``context_free_data_converter``, which must have no serialization context.
    ``namespace`` is the namespace of the Worker, for the store context of a body that
    external storage applies to.

    Returns:
        Metrics from any external storage store operations that occurred.
    """
    metrics = temporalio.converter._extstore.StorageOperationMetrics()
    if not data_converter._has_codec_or_external_storage:
        return metrics

    await CommandAwarePayloadVisitor(
        skip_search_attributes=True,
        skip_headers=not encode_headers,
        skip_stream_bodies=True,
    ).visit(
        PayloadTransformVisitor(data_converter._encode_payload_sequence),
        completion,
    )

    with metrics.track():
        await _encode_stream_bodies(completion, context_free_data_converter, namespace)

    if data_converter.external_storage:
        with metrics.track():
            await CommandAwarePayloadVisitor(
                skip_search_attributes=True,
                skip_stream_bodies=True,
                concurrency_limit=storage_concurrency_limit,
            ).visit(
                PayloadTransformVisitor(
                    data_converter._external_store_payload_sequence
                ),
                completion,
            )

    await CommandAwarePayloadVisitor(
        skip_search_attributes=True,
        skip_stream_bodies=True,
    ).visit(
        PayloadTransformVisitor(data_converter._encode_reference_payload_sequence),
        completion,
    )

    return metrics


async def _encode_stream_bodies(
    completion: temporalio.bridge.proto.workflow_completion.WorkflowActivationCompletion,
    data_converter: temporalio.converter.DataConverter,
    namespace: str,
) -> None:
    """Encode the Record bodies of each command that appends to a Stream.

    Any client or Workflow can read a Record, so its body can't depend on Workflow
    context. A body gets the serialization context and the storage target that the
    generated definition of the Stream operation declares. Each body gets its own codec
    call, as in client code.
    """
    for command in completion.successful.commands:
        if not command.HasField("append_to_stream"):
            continue
        append = command.append_to_stream
        # The lookup takes the request model of the operation. The command doesn't
        # carry that model, so the lookup gets the command.
        converter, target = _stream_data_converter(
            data_converter, StreamService.append_records, append
        )
        if target is not None:
            converter = converter._with_store_context(
                temporalio.converter.StorageDriverStoreContext(
                    namespace=namespace, target=target
                )
            )
        for body in append.bodies:
            [encoded] = await converter._encode_payload_sequence([body])
            if target is not None:
                [encoded] = await converter._external_store_payload_sequence([encoded])
                [encoded] = await converter._encode_reference_payload_sequence(
                    [encoded]
                )
            body.CopyFrom(encoded)


def _stream_data_converter(
    data_converter: temporalio.converter.DataConverter,
    operation: nexusrpc.Operation[Any, Any],
    request: Any,
) -> tuple[
    temporalio.converter.DataConverter,
    temporalio.converter.StorageDriverWorkflowInfo | None,
]:
    """Return the converter and the storage target for a Stream operation's bodies.

    ``data_converter`` has no serialization context. With no storage target, external
    storage doesn't apply.
    """
    context = temporalio.nexus.system._get_serialization_context(
        _STREAM_SERVICE.name, operation.name, request
    )
    if context is not None:
        data_converter = data_converter.with_context(context)
    target = temporalio.nexus.system._get_storage_target(
        _STREAM_SERVICE.name, operation.name, request
    )
    return data_converter, target
