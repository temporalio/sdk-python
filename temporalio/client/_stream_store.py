"""Send the Stream calls of client and Activity code to a Store.

The server doesn't run Stream calls. The generated Stream client starts each call
as a system Nexus operation, and the end of the client's interceptor chain sends it
here instead, to a Store of the client's ``StreamConfig``. This module checks each
request the way Core checks the calls of Workflow code, so both paths refuse the
same requests.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import google.protobuf.message
import nexusrpc

import temporalio.api.sdk.v1 as sdk

# Worker modules import this module, so pydoctor can read it before the client package.
# A `from` import of a sibling here would then lose the package's re-exports.
import temporalio.client
import temporalio.nexus.system._support
import temporalio.streams
from temporalio.api.enums.v1 import StreamErrorReason, StreamIdConflictPolicy
from temporalio.api.stream.v1 import (
    LocalActivityProducer,
    StandaloneActivityProducer,
    WorkflowActivityProducer,
    WorkflowProducer,
    WorkflowTaskAttempt,
)
from temporalio.api.streamservice.v1 import (
    AppendRecordsRequest,
    AppendRecordsResponse,
    CreateStreamRequest,
    CreateStreamResponse,
    DescribeStreamRequest,
    DescribeStreamResponse,
    ReadRecordsRequest,
    ReadRecordsResponse,
)
from temporalio.converter import PayloadCodec
from temporalio.converter._payload_converter import _get_transfer_type_converter
from temporalio.nexus.system.stream_service import StreamService
from temporalio.streams import StreamError
from temporalio.types import ReturnType

logger = logging.getLogger(__name__)

_definition = nexusrpc.get_service_definition(StreamService)
assert _definition
_STREAM_SERVICE: nexusrpc.ServiceDefinition = _definition

_READ_ANSWER_TIME = timedelta(seconds=1)
"""How much of a client read's ``rpc_timeout`` the client keeps for the Store's
answer, so that a Store that waits the whole ``wait`` still answers in time. A
timeout under ten seconds keeps a tenth of itself."""


def _request_ref(request: google.protobuf.message.Message) -> sdk.StreamRef:
    if isinstance(request, sdk.CreateStreamRequest):
        return request.new_stream_ref
    assert isinstance(
        request,
        (sdk.AppendRecordsRequest, sdk.ReadRecordsRequest, sdk.DescribeStreamRequest),
    )
    return request.stream_ref


_Message = type[google.protobuf.message.Message]

_STORE_OPERATIONS: dict[str, tuple[str, _Message, _Message]] = {
    "CreateStream": ("create_stream", CreateStreamRequest, CreateStreamResponse),
    "AppendRecords": ("append_records", AppendRecordsRequest, AppendRecordsResponse),
    "ReadRecords": ("read_records", ReadRecordsRequest, ReadRecordsResponse),
    "DescribeStream": (
        "describe_stream",
        DescribeStreamRequest,
        DescribeStreamResponse,
    ),
}


def _store_operation(name: str) -> tuple[str, _Message, _Message]:
    return _STORE_OPERATIONS[name]


def _sdk_request_type(  # pyright: ignore[reportUnusedFunction]
    name: str,
) -> _Message:
    operation = _STREAM_SERVICE.operation_definitions[name]
    converter = _get_transfer_type_converter(operation.input_type)
    assert converter and converter.transfer_type
    return converter.transfer_type


def _store_request(
    request: google.protobuf.message.Message,
) -> google.protobuf.message.Message:
    stream_id = _request_ref(request).id
    if isinstance(request, sdk.CreateStreamRequest):
        return CreateStreamRequest(
            stream_id=stream_id, id_conflict_policy=request.id_conflict_policy
        )
    if isinstance(request, sdk.AppendRecordsRequest):
        append = AppendRecordsRequest(stream_id=stream_id, records=request.records)
        if request.HasField("producer"):
            append.producer.CopyFrom(request.producer)
        return append
    if isinstance(request, sdk.ReadRecordsRequest):
        read = ReadRecordsRequest(
            stream_id=stream_id,
            after_offset=request.after_offset,
            max_records=request.max_records,
            max_bytes=request.max_bytes,
        )
        # A Store may take a zero wait as one with no end, such as Redis BLOCK 0.
        if request.HasField("wait") and (request.wait.seconds or request.wait.nanos):
            read.wait.CopyFrom(request.wait)
        return read
    return DescribeStreamRequest(stream_id=stream_id)


_MAX_STREAM_ID_BYTES = 4096
"""Maximum length of a Stream id in bytes, as set by the Stream service API."""

_MAX_OFFSET_BYTES = 1024
"""The maximum length of an offset in bytes. Offsets go into Workflow History."""

_MAX_NANOS = 999_999_999
"""The maximum nanos of a ``Timestamp`` or a ``Duration``, whose whole seconds are
in a separate field."""

_MAX_DURATION_SECONDS = 315_576_000_000
"""The maximum seconds of a protobuf ``Duration``."""

_PRODUCER_IDS: dict[str, tuple[tuple[str, str], ...]] = {
    "workflow": (
        ("namespace", "namespace"),
        ("workflow_id", "Workflow id"),
        ("run_id", "run id"),
        ("workflow_task_id", "Workflow Task id"),
    ),
    "local_activity": (
        ("namespace", "namespace"),
        ("workflow_id", "Workflow id"),
        ("run_id", "run id"),
        ("activity_id", "Activity id"),
        ("seq", "Local Activity seq"),
    ),
    "workflow_activity": (
        ("namespace", "namespace"),
        ("workflow_id", "Workflow id"),
        ("run_id", "run id"),
        ("activity_id", "Activity id"),
        ("scheduled_event_id", "scheduled event id"),
    ),
    "standalone_activity": (
        ("namespace", "namespace"),
        ("activity_id", "Activity id"),
        ("run_id", "run id"),
    ),
    "client": (("namespace", "namespace"), ("id", "client id")),
}
"""The ids of each kind of Producer, with the words that name each id in an error."""


def _check_request(
    request: google.protobuf.message.Message, limits: tuple[int, int, int]
) -> None:
    """Check a Store request the way SDK Core's Stream runtime does, so that client
    and Workflow code get the same error for the same request.

    ``limits`` are the ``max_record_bytes``, ``max_batch_bytes`` and
    ``max_batch_records`` of a Stream config.

    Raises:
        temporalio.streams.StreamError: The check refuses the request.
    """
    if isinstance(request, CreateStreamRequest):
        _check_stream_id(request.stream_id)
        policy = request.id_conflict_policy
        if policy not in StreamIdConflictPolicy.values():
            raise _invalid(f"The conflict policy {policy} is unknown")
    elif isinstance(request, AppendRecordsRequest):
        _check_append(request, *limits)
    elif isinstance(request, ReadRecordsRequest):
        _check_read(request)
    else:
        assert isinstance(request, DescribeStreamRequest)
        _check_stream_id(request.stream_id)


def _check_append(
    request: AppendRecordsRequest,
    max_record_bytes: int,
    max_batch_bytes: int,
    max_batch_records: int,
) -> None:
    _check_stream_id(request.stream_id)
    _check_producer(request)
    records = request.records
    if not records:
        raise _invalid("The batch has no Record")
    for at, record in enumerate(records):
        if not record.HasField("body"):
            raise _invalid(f"Record {at} of the batch has no body")
    if len(records) > max_batch_records:
        raise _too_large(
            f"The batch has {len(records)} Records, more than {max_batch_records}"
        )
    # The limits count a Record in its stored form: a `StreamRecord` with no offset.
    producer_bytes = _field_bytes(request.producer.ByteSize())
    total = 0
    for at, record in enumerate(records):
        size = producer_bytes + _field_bytes(record.body.ByteSize())
        if size > max_record_bytes:
            raise _too_large(
                f"Record {at} of the batch has {size} bytes, more than "
                f"{max_record_bytes}"
            )
        total += size
    if total > max_batch_bytes:
        raise _too_large(f"The batch has {total} bytes, more than {max_batch_bytes}")


def _check_read(request: ReadRecordsRequest) -> None:
    _check_stream_id(request.stream_id)
    if len(request.after_offset) > _MAX_OFFSET_BYTES:
        raise _invalid(
            f"The after_offset of the read has {len(request.after_offset)} bytes, "
            f"more than {_MAX_OFFSET_BYTES}"
        )
    if request.max_records < 0:
        raise _invalid("max_records must be 0 or more")
    if request.max_bytes < 0:
        raise _invalid("max_bytes must be 0 or more")
    if request.HasField("wait"):
        wait = request.wait
        if wait.seconds < 0 or wait.nanos < 0:
            raise _invalid("wait must be 0 or more")
        if wait.seconds > _MAX_DURATION_SECONDS or wait.nanos > _MAX_NANOS:
            raise _invalid("wait exceeds the protobuf Duration range")


def _check_stream_id(stream_id: str) -> None:
    if not stream_id:
        raise _invalid("The Stream id is empty")
    size = len(stream_id.encode())
    if size > _MAX_STREAM_ID_BYTES:
        raise _invalid(
            f"The Stream id has {size} bytes, more than {_MAX_STREAM_ID_BYTES}"
        )


def _check_producer(request: AppendRecordsRequest) -> None:
    """Refuse a Producer whose identity or attempt is incomplete, since a Store
    keeps the retry state of each Producer and orders its attempts.
    """
    if not request.HasField("producer"):
        raise _invalid("The request has no Producer")
    name = request.producer.WhichOneof("kind")
    if name is None:
        raise _missing("kind")
    kind = getattr(request.producer, name)
    for field_name, words in _PRODUCER_IDS[name]:
        value = getattr(kind, field_name)
        if value == "":
            raise _missing(words)
        if isinstance(value, int) and value < 0:
            raise _invalid(f"The {words} is {value}, and it must be 0 or more")
    if isinstance(kind, WorkflowProducer):
        if not kind.HasField("attempt"):
            raise _missing("Workflow Task attempt")
        _check_task(kind.attempt)
    elif isinstance(kind, LocalActivityProducer):
        if not kind.HasField("attempt"):
            raise _missing("attempt")
        if not kind.attempt.HasField("task"):
            raise _missing("Workflow Task that dispatched it")
        _check_task(kind.attempt.task)
        _check_attempt_number(kind.attempt.attempt, "Local Activity")
    elif isinstance(kind, (WorkflowActivityProducer, StandaloneActivityProducer)):
        if not kind.HasField("attempt"):
            raise _missing("attempt")
        if not kind.attempt.HasField("attempt_scheduled_time"):
            raise _missing("attempt scheduled time")
        scheduled = kind.attempt.attempt_scheduled_time
        _check_time(scheduled.seconds, scheduled.nanos, "attempt scheduled time")
        _check_attempt_number(kind.attempt.attempt, "Activity")


def _check_task(task: WorkflowTaskAttempt) -> None:
    # Stores order tasks by their started event id first, so an attempt without one
    # would sort below every real task.
    if task.started_event_id <= 0:
        raise _invalid("The Workflow Task attempt has no started event id")
    if task.HasField("started_time"):
        started = task.started_time
        _check_time(started.seconds, started.nanos, "started time of the Workflow Task")
    _check_attempt_number(task.attempt, "Workflow Task")


def _check_time(seconds: int, nanos: int, time: str) -> None:
    # Stores order the attempts of a Producer by these times, and a time before 1970
    # or with a second or more of nanos would sort in the wrong place.
    if seconds < 0:
        raise _invalid(f"The {time} is before the Unix epoch")
    if nanos < 0 or nanos > _MAX_NANOS:
        raise _invalid(
            f"The {time} has {nanos} nanos, and it must have 0 to {_MAX_NANOS}"
        )


def _check_attempt_number(number: int, of: str) -> None:
    if number < 1:
        raise _invalid(f"The {of} attempt number is {number}, and it must be 1 or more")


def _field_bytes(size: int) -> int:
    """Return the encoded size of a length-delimited field whose content has
    ``size`` bytes. The field number must be below 16, so that its tag is one byte.
    """
    return 1 + max(1, (size.bit_length() + 6) // 7) + size


def _missing(field_name: str) -> StreamError:
    return _invalid(f"The Producer has no {field_name}")


def _invalid(message: str) -> StreamError:
    return StreamError(
        message, reason=StreamErrorReason.STREAM_ERROR_REASON_INVALID_ARGUMENT
    )


def _too_large(message: str) -> StreamError:
    return StreamError(message, reason=StreamErrorReason.STREAM_ERROR_REASON_TOO_LARGE)


async def _call_method(
    store: temporalio.streams.StreamStore,
    operation: str,
    request: google.protobuf.message.Message,
    request_id: str | None,
    context: temporalio.streams.StreamStoreCallContext,
) -> google.protobuf.message.Message:
    """Call one Store method, and turn what goes wrong into a ``StreamError``.

    Three callers retry on ``STORE_UNAVAILABLE`` and on no other reason:

    * Core resends a Workflow append.
    * An Activity's retry policy runs the Activity again.
    * A Workflow create or describe runs as a Local Activity with one attempt, so the
      SDK fails the Workflow Task instead, and the task's next attempt calls the
      Store again.

    So an unknown exception becomes ``STORE_UNAVAILABLE``, which they retry, and a
    response of the wrong type becomes ``STORE_CORRUPT``, which they don't.
    """
    method, _, response_type = _store_operation(operation)
    call = getattr(store, method)
    try:
        if request_id is None:
            response = await call(request, context=context)
        else:
            response = await call(request, request_id=request_id, context=context)
    except StreamError:
        raise
    except Exception as err:
        raise StreamError(
            f"The Stream Store '{store.name()}' failed the {operation} call "
            f"with {type(err).__name__}: {err}",
            reason=StreamErrorReason.STREAM_ERROR_REASON_STORE_UNAVAILABLE,
        ) from err
    if not isinstance(response, response_type):
        raise StreamError(
            f"The Stream Store '{store.name()}' answered the {operation} call with "
            f"{type(response).__name__}, not with {response_type.__name__}",
            reason=StreamErrorReason.STREAM_ERROR_REASON_STORE_CORRUPT,
        )
    return response


async def _call_store(  # pyright: ignore[reportUnusedFunction]
    store: temporalio.streams.StreamStore,
    limits: tuple[int, int, int],
    codec: PayloadCodec | None,
    operation: str,
    request: google.protobuf.message.Message,
    request_id: str | None,
    context: temporalio.streams.StreamStoreCallContext,
    timeout: timedelta | None = None,
) -> google.protobuf.message.Message:
    """Run one Stream call of client or Activity code against ``store``.

    Records have no serialization context, because any client or Workflow can read
    them. The codec gets one Record body per call.
    """
    store_request = _store_request(request)
    if codec and isinstance(store_request, AppendRecordsRequest):
        for appended in store_request.records:
            # An encoded empty body would hide a Record with no body from the check.
            if appended.HasField("body"):
                [body] = await codec.encode([appended.body])
                appended.body.CopyFrom(body)
    # SDK Core checks the appends and reads of Workflow code the same way, so each
    # path refuses the same requests before its Store gets them.
    _check_request(store_request, limits)
    if (
        isinstance(store_request, ReadRecordsRequest)
        and store_request.HasField("wait")
        and timeout is not None
        and timeout > timedelta(0)
    ):
        # A wait is only a bound, and a Store that waits all of it must still answer
        # before the timeout fails the read.
        longest = timeout - min(_READ_ANSWER_TIME, timeout / 10)
        if store_request.wait.ToTimedelta() > longest:
            store_request.wait.FromTimedelta(longest)
    try:
        # A timeout of zero is no timeout, as for an RPC of the client.
        async with asyncio.timeout(timeout.total_seconds() if timeout else None):
            response = await _call_method(
                store, operation, store_request, request_id, context
            )
    except TimeoutError as err:
        raise StreamError(
            f"The Stream Store '{store.name()}' didn't answer the {operation} call "
            "within its rpc_timeout",
            reason=StreamErrorReason.STREAM_ERROR_REASON_STORE_UNAVAILABLE,
        ) from err
    if codec and isinstance(response, ReadRecordsResponse):
        for record in response.records:
            [body] = await codec.decode([record.body])
            record.body.CopyFrom(body)
    if isinstance(response, CreateStreamResponse):
        # Each later call of the created Stream goes to this Store, whatever the
        # selector picks then.
        stream_ref = sdk.StreamRef(id=_request_ref(request).id, store=store.name())
        return sdk.CreateStreamResponse(stream_ref=stream_ref, created=response.created)
    return response


async def _call_stream_store(  # pyright: ignore[reportUnusedFunction]
    client: temporalio.client.Client,
    input: temporalio.client.StartNexusOperationInput[Any, ReturnType],
) -> temporalio.client.NexusOperationHandle[ReturnType]:
    stream_config = client._config["stream_config"]
    if stream_config is None:
        raise ValueError(
            "Client has no stream_config, which every Stream call requires."
        )
    data_converter = client.data_converter
    converters = (
        data_converter.payload_converter,
        data_converter.failure_converter,
    )
    request = temporalio.nexus.system._support.model_to_proto(input.arg, *converters)
    store = stream_config._store_for(_request_ref(request), client.namespace)
    request_id = None
    if isinstance(request, (sdk.CreateStreamRequest, sdk.AppendRecordsRequest)):
        request_id = str(input._stream_request_id)
    response = await _call_store(
        store,
        stream_config._limits(),
        data_converter.payload_codec,
        input.operation,
        request,
        request_id,
        temporalio.streams.StreamStoreCallContext(rpc_metadata=input.rpc_metadata),
        input.rpc_timeout,
    )
    result_type = (
        input.result_type
        or _STREAM_SERVICE.operation_definitions[input.operation].output_type
    )
    handle: temporalio.client.NexusOperationHandle[ReturnType] = (
        temporalio.client.NexusOperationHandle(
            client,
            input.id,
            result_type=result_type,
            endpoint=input.endpoint,
            service=input.service,
            operation=input.operation,
        )
    )
    handle._known_outcome = temporalio.nexus.system._support.model_from_proto(
        response, result_type, *converters
    )
    return handle


class _StoreCaller:  # pyright: ignore[reportUnusedClass]
    """Run Core's calls of a Python Store on the Worker's event loop, where Core can
    cancel them.
    """

    def __init__(self, store: Callable[[], temporalio.streams.StreamStore]) -> None:
        """``store`` returns the Store at each call, so a Worker's new client takes
        effect.
        """
        self._store = store

    async def call(
        self,
        operation: str,
        request: bytes,
        request_id: str | None,
        on_task: Callable[[asyncio.Task[Any]], None],
    ) -> bytes:
        """Give Core the Python task before any Store work starts, so Core can cancel
        it.

        ``on_task`` raises :py:class:`asyncio.CancelledError` if Core already
        dropped the call.
        """
        task = asyncio.current_task()
        assert task
        on_task(task)
        _, request_type, _ = _store_operation(operation)
        try:
            response = await _call_method(
                self._store(),
                operation,
                request_type.FromString(request),
                request_id,
                temporalio.streams.StreamStoreCallContext(),
            )
        except StreamError as err:
            unavailable = StreamErrorReason.STREAM_ERROR_REASON_STORE_UNAVAILABLE
            if err.reason == unavailable and err.__cause__:
                # Core keeps only the text of the error, so log the traceback here.
                logger.warning(
                    "Stream Store failed the %s call", operation, exc_info=err.__cause__
                )
            raise
        return response.SerializeToString()
