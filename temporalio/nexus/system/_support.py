import asyncio
import collections.abc
import dataclasses
import typing
import uuid
from datetime import datetime, timedelta

import google.protobuf.duration_pb2
import google.protobuf.timestamp_pb2

import temporalio.api.common.v1.message_pb2 as common_pb2
import temporalio.api.enums.v1.workflow_pb2 as workflow_enums_pb2
import temporalio.api.failure.v1.message_pb2 as failure_pb2
import temporalio.api.taskqueue.v1.message_pb2 as taskqueue_pb2
import temporalio.api.workflow.v1
import temporalio.common
import temporalio.converter
import temporalio.nexus.system

if typing.TYPE_CHECKING:
    import temporalio.activity
    import temporalio.client
    import temporalio.workflow
    from temporalio.nexus.system.stream_service.models import (
        AppendRecordsRequest,
        AppendRecordsResponse,
        Producer,
        ReadRecordsRequest,
        ReadRecordsResponse,
        StreamRecord,
        Timestamp,
    )

    _NexusClient: typing.TypeAlias = (
        temporalio.workflow.NexusClient[typing.Any]
        | temporalio.client.NexusClient[typing.Any]
    )
    _AppendHandle: typing.TypeAlias = (
        temporalio.workflow.NexusOperationHandle[AppendRecordsResponse]
        | temporalio.client.NexusOperationHandle[AppendRecordsResponse]
    )

_BodyT = typing.TypeVar("_BodyT")


class SignalWithStartWorkflowModelRequest(typing.Protocol):
    namespace: str
    id: str
    workflow: str | collections.abc.Callable[..., collections.abc.Awaitable[object]]


def default_producer(
    nexus_client: "temporalio.client.NexusClient[typing.Any]",
) -> "Producer":
    """Return the Producer for a write from Activity code or from a client.

    In an Activity, the write belongs to the current attempt of that Activity. Outside
    one, it belongs to the client. A client has one random Producer id for its whole
    life, and no attempt, so a Store never fences its writes.
    """
    import temporalio.activity
    from temporalio.nexus.system.stream_service import models

    if temporalio.activity.in_activity():
        return activity_producer(temporalio.activity.info())
    client: temporalio.client.Client = nexus_client._client  # type: ignore[attr-defined]
    return models.Producer(
        kind=models.ProducerKindClient(
            models.ClientProducer(
                namespace=client.namespace, id=client._stream_producer_id
            )
        )
    )


def workflow_producer() -> "Producer":
    """Return the Producer for a write from Workflow code.

    It leaves the Workflow Task id at zero and the attempt empty. Only Core knows the
    current Workflow Task, so Core fills them in when it sends the write.
    """
    from temporalio.nexus.system.stream_service import models
    from temporalio.workflow import info

    return models.Producer(
        kind=models.ProducerKindWorkflow(
            models.WorkflowProducer(
                namespace=info().namespace,
                workflow_id=info().workflow_id,
                run_id=info().run_id,
                workflow_task_id=0,
            )
        )
    )


def activity_producer(info: "temporalio.activity.Info") -> "Producer":
    """Return the Producer for the current attempt of an Activity.

    Local, Workflow and Standalone Activities each have their own kind of Producer,
    because each kind has different ids that stay the same across retries.
    """
    from temporalio.nexus.system.stream_service import models

    workflow_id, run_id = info.workflow_id or "", info.workflow_run_id or ""
    if info.is_local:
        task = info._workflow_task
        if task is None:
            raise RuntimeError(
                "Local Activity has no Workflow Task, which its Producer requires"
            )
        origin = info._local_activity_origin  # pyright: ignore[reportPrivateUsage]
        if origin is None:
            raise RuntimeError(
                "Local Activity has no scheduling origin for its Producer"
            )
        seq, activity_id = origin
        local_attempt = models.LocalActivityAttempt(
            task=models.WorkflowTaskAttempt(
                started_event_id=task.started_event_id,
                attempt=task.attempt,
                started_time=_timestamp(task.started_time)
                if task.started_time
                else None,
            ),
            attempt=info.attempt,
        )
        return models.Producer(
            kind=models.ProducerKindLocalActivity(
                models.LocalActivityProducer(
                    namespace=info.namespace,
                    workflow_id=workflow_id,
                    run_id=run_id,
                    seq=seq,
                    activity_id=activity_id,
                    attempt=local_attempt,
                )
            )
        )
    attempt = models.ActivityAttempt(
        attempt_scheduled_time=_timestamp(info.current_attempt_scheduled_time),
        attempt=info.attempt,
    )
    if run_id:
        # Core leaves zero when it couldn't read the scheduled event. The model has no
        # id for that case, so pass None.
        scheduled_event_id = info._scheduled_event_id or None  # pyright: ignore[reportPrivateUsage]
        return models.Producer(
            kind=models.ProducerKindWorkflowActivity(
                models.WorkflowActivityProducer(
                    namespace=info.namespace,
                    workflow_id=workflow_id,
                    run_id=run_id,
                    activity_id=info.activity_id,
                    scheduled_event_id=scheduled_event_id,
                    attempt=attempt,
                )
            )
        )
    if not info.activity_run_id:
        raise RuntimeError(
            "Standalone Activity has no run id, which its Producer requires"
        )
    return models.Producer(
        kind=models.ProducerKindStandaloneActivity(
            models.StandaloneActivityProducer(
                namespace=info.namespace,
                activity_id=info.activity_id,
                run_id=info.activity_run_id,
                attempt=attempt,
            )
        )
    )


def _timestamp(time: datetime) -> "Timestamp":
    from temporalio.nexus.system.stream_service import models

    proto = google.protobuf.timestamp_pb2.Timestamp()
    proto.FromDatetime(time)
    return models.Timestamp(seconds=proto.seconds, nanos=proto.nanos)


DEFAULT_READ_WAIT = timedelta(minutes=1)
"""How long ``read`` and ``read_pages`` wait for new records after the first page, if
the caller sets no wait. Without it, a reader at the end of a Stream would poll in a
busy loop."""


def next_read_request(
    request: "ReadRecordsRequest[_BodyT]", response: "ReadRecordsResponse[_BodyT]"
) -> "ReadRecordsRequest[_BodyT] | None":
    # An empty page doesn't end a Stream, so the next read starts after the same offset.
    return dataclasses.replace(
        request,
        after_offset=response.records[-1].offset
        if response.records
        else request.after_offset,
        wait=DEFAULT_READ_WAIT if request.wait is None else request.wait,
    )


def resume_read_request(
    request: "ReadRecordsRequest[_BodyT]", item: "StreamRecord[_BodyT]"
) -> "ReadRecordsRequest[_BodyT]":
    return dataclasses.replace(request, after_offset=item.offset)


_APPEND_RECORDS = "AppendRecords"
_FLUSH_STREAM = "FlushStream"

# Stored on the Nexus client object, so it's freed with that object.
_LAST_WRITE = "_temporal_stream_last_write"
# The event loop keeps only weak references to tasks.
_pending_writes: "set[asyncio.Task[BaseException | None]]" = set()


@typing.overload
def append_records(
    nexus_client: "temporalio.workflow.NexusClient[typing.Any]",
    request: "AppendRecordsRequest[typing.Any]",
) -> "temporalio.workflow.NexusOperationHandle[AppendRecordsResponse]": ...


@typing.overload
def append_records(
    nexus_client: "temporalio.client.NexusClient[typing.Any]",
    request: "AppendRecordsRequest[typing.Any]",
    *,
    rpc_metadata: collections.abc.Mapping[str, str | bytes] | None = None,
    rpc_timeout: timedelta | None = None,
) -> "temporalio.client.NexusOperationHandle[AppendRecordsResponse]": ...


def append_records(
    nexus_client: "_NexusClient",
    request: "AppendRecordsRequest[typing.Any]",
    *,
    rpc_metadata: collections.abc.Mapping[str, str | bytes] | None = None,
    rpc_timeout: timedelta | None = None,
) -> "_AppendHandle":
    """Start an append without a wait and return its handle.

    In client code, a later :py:func:`flush_stream` with the same Nexus client object
    waits for this append.
    """
    import temporalio.workflow
    from temporalio.nexus.system.stream_service.models import AppendRecordsResponse

    if isinstance(nexus_client, temporalio.workflow.NexusClient):
        return nexus_client.start_operation_nowait(
            _APPEND_RECORDS, request, output_type=AppendRecordsResponse
        )
    handle = nexus_client.start_operation_nowait(
        _APPEND_RECORDS,
        request,
        id=str(uuid.uuid4()),
        result_type=AppendRecordsResponse,
        rpc_metadata=rpc_metadata or {},
        rpc_timeout=rpc_timeout,
    )
    _add_write(nexus_client, _append_written(_last_write(nexus_client), handle))
    return handle


# The Stream service has no FlushStream models, so the flush request and answer are `Any`.
@typing.overload
async def flush_stream(
    nexus_client: "temporalio.workflow.NexusClient[typing.Any]",
    request: typing.Any,
) -> typing.Any: ...


@typing.overload
async def flush_stream(
    nexus_client: "temporalio.client.NexusClient[typing.Any]",
    request: typing.Any,
    *,
    rpc_metadata: collections.abc.Mapping[str, str | bytes] | None = None,
    rpc_timeout: timedelta | None = None,
) -> typing.Any: ...


async def flush_stream(
    nexus_client: "_NexusClient",
    request: typing.Any,
    *,
    rpc_metadata: collections.abc.Mapping[str, str | bytes] | None = None,
    rpc_timeout: timedelta | None = None,
) -> typing.Any:
    """Flush after the earlier appends of a Nexus client, and return the answer.

    In Workflow code, command order puts the flush after the appends. In client code,
    the flush waits until each earlier :py:func:`append_records` with the same Nexus
    client object has finished its start. If one of them failed since the last flush,
    the flush raises the first error and doesn't call the operation. A flush that's
    cancelled while it waits leaves that error to the next flush.

    asyncio doesn't log an append error that no flush raises. Only the append's handle
    raises it.
    """
    import temporalio.workflow

    if isinstance(nexus_client, temporalio.workflow.NexusClient):
        return await nexus_client.execute_operation(_FLUSH_STREAM, request)
    failure = await _take_append_failure(nexus_client)
    if failure is not None:
        raise failure
    return await nexus_client.execute_operation(
        _FLUSH_STREAM,
        request,
        id=str(uuid.uuid4()),
        rpc_metadata=rpc_metadata or {},
        rpc_timeout=rpc_timeout,
    )


def _last_write(
    nexus_client: "temporalio.client.NexusClient[typing.Any]",
) -> "asyncio.Task[BaseException | None] | None":
    return getattr(nexus_client, _LAST_WRITE, None)


def _add_write(
    nexus_client: "temporalio.client.NexusClient[typing.Any]",
    write: collections.abc.Coroutine[typing.Any, typing.Any, BaseException | None],
) -> "asyncio.Task[BaseException | None]":
    task = asyncio.get_running_loop().create_task(write)
    setattr(nexus_client, _LAST_WRITE, task)
    _pending_writes.add(task)
    task.add_done_callback(_pending_writes.discard)
    return task


async def _append_written(
    previous: "asyncio.Task[BaseException | None] | None",
    handle: "temporalio.client.NexusOperationHandle[typing.Any]",
) -> BaseException | None:
    """Return the first append error since the last flush, after this append's start."""
    failure = await _failure_of(previous)
    # The traceback of a failed append holds this frame. The frame must not hold the
    # earlier writes.
    del previous
    try:
        # A Stream append writes during its start, so `result()` doesn't wait longer.
        await handle.result()
    except Exception as err:
        return err if failure is None else failure
    return failure


async def _flushed(
    previous: "asyncio.Task[BaseException | None]",
    window: "asyncio.Future[BaseException | None]",
) -> BaseException | None:
    """Pass the first append error since the last flush to a flush. Later writes start
    with none.
    """
    failure = await _failure_of(previous)
    if window.cancelled():
        return failure
    window.set_result(failure)
    return None


async def _failure_of(
    previous: "asyncio.Task[BaseException | None] | None",
) -> BaseException | None:
    """Return the error that the previous write passes on. A cancelled write passes on
    none, so later writes don't stop.
    """
    if previous is None:
        return None
    await asyncio.wait([previous])
    return None if previous.cancelled() else previous.result()


async def _take_append_failure(
    nexus_client: "temporalio.client.NexusClient[typing.Any]",
) -> BaseException | None:
    previous = _last_write(nexus_client)
    if previous is None:
        return None
    window: asyncio.Future[BaseException | None] = (
        asyncio.get_running_loop().create_future()
    )
    link = _add_write(nexus_client, _flushed(previous, window))

    # A cancelled write never resolves the window, also when it's cancelled before it runs.
    def stop_waiting(link: "asyncio.Task[BaseException | None]") -> None:
        if link.cancelled():
            window.cancel()

    link.add_done_callback(stop_waiting)
    return await window


def retry_policy_from_proto(
    proto: common_pb2.RetryPolicy,
) -> temporalio.common.RetryPolicy:
    return temporalio.common.RetryPolicy.from_proto(proto)


def retry_policy_to_proto(
    retry_policy: temporalio.common.RetryPolicy,
) -> common_pb2.RetryPolicy:
    proto = common_pb2.RetryPolicy()
    retry_policy.apply_to_proto(proto)
    return proto


def workflow_function_name(
    value: str | collections.abc.Callable[..., collections.abc.Awaitable[object]],
) -> str:
    from temporalio.workflow import _Definition  # pyright: ignore[reportPrivateUsage]

    name, _result_type = _Definition.get_name_and_result_type(value)
    return name


def signal_function_to_proto(
    value: str | collections.abc.Callable[..., typing.Any],
) -> str:
    from temporalio.workflow import (
        _SignalDefinition,  # pyright: ignore[reportPrivateUsage]
    )

    return _SignalDefinition.must_name_from_fn_or_str(value)  # pyright: ignore[reportUnknownMemberType]


def workflow_type_to_proto(
    workflow_type: str
    | collections.abc.Callable[..., collections.abc.Awaitable[object]],
) -> common_pb2.WorkflowType:
    return common_pb2.WorkflowType(name=workflow_function_name(workflow_type))


def workflow_type_from_proto(
    proto: common_pb2.WorkflowType,
) -> str:
    return proto.name


def task_queue_from_proto(
    proto: taskqueue_pb2.TaskQueue,
) -> str:
    return proto.name


def task_queue_to_proto(
    task_queue: str,
) -> taskqueue_pb2.TaskQueue:
    return taskqueue_pb2.TaskQueue(name=task_queue)


def workflow_namespace() -> str:
    from temporalio.workflow import info

    return info().namespace


def workflow_task_queue() -> str:
    from temporalio.workflow import info

    return info().task_queue


def signal_with_start_workflow_serialization_context(
    request: SignalWithStartWorkflowModelRequest,
) -> temporalio.converter.WorkflowSerializationContext:
    return temporalio.converter.WorkflowSerializationContext(
        namespace=request.namespace,
        workflow_id=request.id,
    )


def signal_with_start_workflow_storage_target(
    request: SignalWithStartWorkflowModelRequest,
) -> temporalio.converter.StorageDriverWorkflowInfo:
    return temporalio.converter.StorageDriverWorkflowInfo(
        namespace=request.namespace,
        id=request.id,
        type=workflow_function_name(request.workflow),
    )


def payloads_to_proto(
    values: collections.abc.Sequence[typing.Any],
) -> common_pb2.Payloads:
    return (
        temporalio.nexus.system._current_user_payload_converter().to_payloads_wrapper(
            values
        )
    )


def payloads_from_proto(
    proto: common_pb2.Payloads,
) -> list[object]:
    return list(
        temporalio.nexus.system._current_user_payload_converter().from_payloads_wrapper(
            proto
        )
    )


def _clone_payload(payload: common_pb2.Payload) -> common_pb2.Payload:
    clone = common_pb2.Payload()
    clone.CopyFrom(payload)
    return clone


def _value_to_payload(value: object | common_pb2.Payload) -> common_pb2.Payload:
    if isinstance(value, common_pb2.Payload):
        return _clone_payload(value)
    payloads = (
        temporalio.nexus.system._current_user_payload_converter().to_payloads_wrapper(
            [value]
        )
    )
    return _clone_payload(payloads.payloads[0])


def _payload_to_value(
    payload: common_pb2.Payload, type_hint: typing.Any = None
) -> object:
    return temporalio.nexus.system._current_user_payload_converter().from_payloads(
        [_clone_payload(payload)], [type_hint] if type_hint is not None else None
    )[0]


def payload_from_proto(
    proto: common_pb2.Payload,
    type_hint: typing.Any = None,
) -> object:
    return _payload_to_value(proto, type_hint)


def payload_to_proto(
    payload: object,
) -> common_pb2.Payload:
    return _value_to_payload(payload)


def failure_from_proto(
    proto: failure_pb2.Failure,
) -> BaseException:
    return temporalio.nexus.system._current_user_failure_converter().from_failure(
        proto, temporalio.nexus.system._current_user_payload_converter()
    )


def failure_to_proto(
    failure: BaseException,
) -> failure_pb2.Failure:
    proto = failure_pb2.Failure()
    temporalio.nexus.system._current_user_failure_converter().to_failure(
        failure, temporalio.nexus.system._current_user_payload_converter(), proto
    )
    return proto


def memo_from_proto(
    proto: common_pb2.Memo,
) -> collections.abc.Mapping[str, object]:
    return {key: _payload_to_value(value) for key, value in proto.fields.items()}


def memo_to_proto(
    memo: collections.abc.Mapping[str, object],
) -> common_pb2.Memo:
    message = common_pb2.Memo()
    for key, value in memo.items():
        message.fields[key].CopyFrom(_value_to_payload(value))
    return message


def header_from_proto(
    proto: common_pb2.Header,
) -> collections.abc.Mapping[str, object]:
    return {key: _payload_to_value(value) for key, value in proto.fields.items()}


def header_to_proto(
    header: collections.abc.Mapping[str, object],
) -> common_pb2.Header:
    message = common_pb2.Header()
    for key, value in header.items():
        message.fields[key].CopyFrom(_value_to_payload(value))
    return message


def duration_from_proto(proto: google.protobuf.duration_pb2.Duration) -> timedelta:
    return proto.ToTimedelta()


def duration_to_proto(
    duration: timedelta,
) -> google.protobuf.duration_pb2.Duration:
    proto = google.protobuf.duration_pb2.Duration()
    proto.FromTimedelta(duration)
    return proto


def workflow_id_reuse_policy_from_proto(
    policy: workflow_enums_pb2.WorkflowIdReusePolicy.ValueType,
) -> temporalio.common.WorkflowIDReusePolicy:
    return temporalio.common.WorkflowIDReusePolicy(int(policy))


def workflow_id_reuse_policy_to_proto(
    policy: temporalio.common.WorkflowIDReusePolicy,
) -> workflow_enums_pb2.WorkflowIdReusePolicy.ValueType:
    return typing.cast(workflow_enums_pb2.WorkflowIdReusePolicy.ValueType, int(policy))


def workflow_id_conflict_policy_from_proto(
    policy: workflow_enums_pb2.WorkflowIdConflictPolicy.ValueType,
) -> temporalio.common.WorkflowIDConflictPolicy:
    return temporalio.common.WorkflowIDConflictPolicy(int(policy))


def workflow_id_conflict_policy_to_proto(
    policy: temporalio.common.WorkflowIDConflictPolicy,
) -> workflow_enums_pb2.WorkflowIdConflictPolicy.ValueType:
    return typing.cast(
        workflow_enums_pb2.WorkflowIdConflictPolicy.ValueType, int(policy)
    )


def search_attributes_to_proto(
    search_attributes: temporalio.common.TypedSearchAttributes,
) -> common_pb2.SearchAttributes:
    proto = common_pb2.SearchAttributes()
    temporalio.converter.encode_search_attributes(search_attributes, proto)
    return proto


def search_attributes_from_proto(
    proto: common_pb2.SearchAttributes,
) -> temporalio.common.TypedSearchAttributes:
    return temporalio.converter.decode_typed_search_attributes(proto)


def priority_from_proto(
    proto: common_pb2.Priority,
) -> temporalio.common.Priority:
    return temporalio.common.Priority._from_proto(proto)  # pyright: ignore[reportPrivateUsage]


def priority_to_proto(
    priority: temporalio.common.Priority,
) -> common_pb2.Priority:
    return priority._to_proto()  # pyright: ignore[reportPrivateUsage]


def versioning_override_to_proto(
    versioning_override: temporalio.common.VersioningOverride,
) -> temporalio.api.workflow.v1.VersioningOverride:
    return versioning_override._to_proto()  # pyright: ignore[reportPrivateUsage]


def versioning_override_from_proto(
    proto: temporalio.api.workflow.v1.VersioningOverride,
) -> temporalio.common.VersioningOverride:
    if proto.HasField("pinned") and proto.pinned.HasField("version"):
        version = proto.pinned.version
        return temporalio.common.PinnedVersioningOverride(
            temporalio.common.WorkerDeploymentVersion(
                deployment_name=version.deployment_name,
                build_id=version.build_id,
            )
        )
    if proto.HasField("one_time") and proto.one_time.HasField(
        "target_deployment_version"
    ):
        version = proto.one_time.target_deployment_version
        return temporalio.common.OneTimeVersioningOverride(
            temporalio.common.WorkerDeploymentVersion(
                deployment_name=version.deployment_name,
                build_id=version.build_id,
            )
        )
    if proto.pinned_version:
        return temporalio.common.PinnedVersioningOverride(
            temporalio.common.WorkerDeploymentVersion.from_canonical_string(
                proto.pinned_version
            )
        )
    if proto.auto_upgrade:
        return temporalio.common.AutoUpgradeVersioningOverride()
    raise ValueError("unknown versioning override proto shape")
