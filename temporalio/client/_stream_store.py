"""Send the Stream calls of client and Activity code to a Store.

The server doesn't run Stream calls. The generated Stream client starts each call
as a system Nexus operation, and the end of the client's interceptor chain sends it
here instead, to a Store of the client's ``StreamConfig``. This module checks each
request, and the answer to a create and to a describe, the way the Stream runtime in
Core's ``temporalio-streams`` crate does.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any, TypeVar

import google.protobuf.message
import nexusrpc

import temporalio.api.sdk.v1 as sdk

# Worker modules import this module, so pydoctor can read it before the client package.
# A `from` import of a sibling here would then lose the package's re-exports.
import temporalio.client
import temporalio.nexus.system
import temporalio.streams
import temporalio.streams._store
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
from temporalio.bridge._visitor import PayloadVisitor
from temporalio.bridge._visitor_functions import PayloadTransformVisitor
from temporalio.converter import (
    DataConverter,
    FailureConverter,
    PayloadCodec,
    PayloadConverter,
)
from temporalio.converter._payload_converter import _get_transfer_type_converter
from temporalio.nexus.system.stream_service import StreamService, models
from temporalio.streams import StreamError
from temporalio.types import ReturnType

_ModelT = TypeVar("_ModelT")
_RequestT = TypeVar("_RequestT", bound=google.protobuf.message.Message)
_ResponseT = TypeVar("_ResponseT", bound=google.protobuf.message.Message)

_definition = nexusrpc.get_service_definition(StreamService)
assert _definition
_STREAM_SERVICE: nexusrpc.ServiceDefinition = _definition

_READ_ANSWER_MARGIN = timedelta(seconds=1)
"""The longest time that a Store gets to answer a client read after the read's wait
ends."""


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


def _check_create(request: CreateStreamRequest) -> None:
    _check_stream_id(request.stream_id)
    policy = request.id_conflict_policy
    if policy not in StreamIdConflictPolicy.values():
        raise _invalid(f"The conflict policy {policy} is unknown")


def _check_append(
    request: AppendRecordsRequest, limits: temporalio.streams._store._StreamLimits
) -> None:
    _check_stream_id(request.stream_id)
    _check_producer(request)
    records = request.records
    if not records:
        raise _invalid("The batch has no Record")
    for at, record in enumerate(records):
        if not record.HasField("body"):
            raise _invalid(f"Record {at} of the batch has no body")
    if len(records) > limits.max_batch_records:
        raise _too_large(
            f"The batch has {len(records)} Records, more than "
            f"{limits.max_batch_records}"
        )
    # The limits count a Record in its stored form: a `StreamRecord` with no offset.
    producer_bytes = _field_bytes(request.producer.ByteSize())
    total = 0
    for at, record in enumerate(records):
        size = producer_bytes + _field_bytes(record.body.ByteSize())
        if size > limits.max_record_bytes:
            raise _too_large(
                f"Record {at} of the batch has {size} bytes, more than "
                f"{limits.max_record_bytes}"
            )
        total += size
    if total > limits.max_batch_bytes:
        raise _too_large(
            f"The batch has {total} bytes, more than {limits.max_batch_bytes}"
        )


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


def _check_create_answer(
    request: CreateStreamRequest, response: CreateStreamResponse
) -> None:
    # Without the use-existing policy, a create gives its caller a new Stream or an
    # error, so an existing Stream must not pass as a new one.
    use_existing = StreamIdConflictPolicy.STREAM_ID_CONFLICT_POLICY_USE_EXISTING
    if not response.created and request.id_conflict_policy != use_existing:
        raise _corrupt(
            "The Store returned an existing Stream without the UseExisting policy"
        )


def _check_describe_answer(response: DescribeStreamResponse) -> None:
    size = len(response.last_offset)
    if size > _MAX_OFFSET_BYTES:
        raise _corrupt(
            f"The last offset from the Store has {size} bytes, more than "
            f"{_MAX_OFFSET_BYTES}"
        )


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


def _corrupt(message: str) -> StreamError:
    return StreamError(
        message, reason=StreamErrorReason.STREAM_ERROR_REASON_STORE_CORRUPT
    )


async def _call_method(
    store: temporalio.streams.StreamStore,
    operation: str,
    request: _RequestT,
    call: Callable[[_RequestT], Awaitable[object]],
    response_type: type[_ResponseT],
    *,
    check: Callable[[_RequestT], None],
    codec: PayloadCodec | None,
    timeout: timedelta | None,
) -> _ResponseT:
    """Encode ``request``, check it, send it to one Store method, and decode the
    answer. Turn what goes wrong in the Store call into a ``StreamError``.

    Every Store request and answer goes through the codec, so no code depends on which
    messages carry payloads. ``check`` gets the encoded request, so the append limits
    count encoded bytes. It can also change the request, as the read does with its
    wait.

    An Activity's retry policy goes by the reason. So an unknown exception, or no
    answer within ``timeout``, becomes ``STORE_UNAVAILABLE``, which the policy
    retries. A response of the wrong type becomes ``STORE_CORRUPT``, which it doesn't.
    """
    if codec:
        await PayloadVisitor().visit(PayloadTransformVisitor(codec.encode), request)
    check(request)
    try:
        # A timeout of zero is no timeout, as for an RPC of the client.
        async with asyncio.timeout(timeout.total_seconds() if timeout else None):
            try:
                # A Store method that fails before its first await gets the same
                # reason as one that fails later, so the call starts here.
                response = await call(request)
            except StreamError:
                raise
            except Exception as err:
                raise StreamError(
                    f"The Stream Store '{store.name()}' failed the {operation} call "
                    f"with {type(err).__name__}: {err}",
                    reason=StreamErrorReason.STREAM_ERROR_REASON_STORE_UNAVAILABLE,
                ) from err
    except TimeoutError as err:
        raise StreamError(
            f"The Stream Store '{store.name()}' didn't answer the {operation} call "
            "within its rpc_timeout",
            reason=StreamErrorReason.STREAM_ERROR_REASON_STORE_UNAVAILABLE,
        ) from err
    if not isinstance(response, response_type):
        raise _corrupt(
            f"The Stream Store '{store.name()}' answered the {operation} call with "
            f"{type(response).__name__}, not with {response_type.__name__}"
        )
    if codec:
        await PayloadVisitor().visit(PayloadTransformVisitor(codec.decode), response)
    return response


async def _create_stream(
    store: temporalio.streams.StreamStore,
    codec: PayloadCodec | None,
    request: models.CreateStreamRequest[Any],
    request_id: str,
    context: temporalio.streams.StreamStoreCallContext,
    timeout: timedelta | None,
) -> sdk.CreateStreamResponse:
    stream_id = request.new_stream_ref.id
    create = CreateStreamRequest(
        stream_id=stream_id,
        id_conflict_policy=StreamIdConflictPolicy.ValueType(
            request.id_conflict_policy or 0
        ),
    )
    response = await _call_method(
        store,
        "CreateStream",
        create,
        lambda create: store.create_stream(
            create, request_id=request_id, context=context
        ),
        CreateStreamResponse,
        check=_check_create,
        codec=codec,
        timeout=timeout,
    )
    _check_create_answer(create, response)
    # Each later call of the created Stream goes to this Store, whatever the
    # selector picks then.
    return sdk.CreateStreamResponse(
        stream_ref=sdk.StreamRef(id=stream_id, store=store.name()),
        created=response.created,
    )


async def _append_records(
    store: temporalio.streams.StreamStore,
    limits: temporalio.streams._store._StreamLimits,
    converter: DataConverter,
    request: models.AppendRecordsRequest[Any],
    request_id: str,
    context: temporalio.streams.StreamStoreCallContext,
    timeout: timedelta | None,
) -> AppendRecordsResponse:
    """Append the Records of ``request`` to ``store``.

    Records have no serialization context, because any client or Workflow can read
    them. The codec gets one Record body per call.
    """
    # The generated converter makes the Records and the Producer, and it encodes
    # each Record body with the payload converter, as a Nexus call does.
    message = _model_to_proto(
        request, converter.payload_converter, converter.failure_converter
    )
    assert isinstance(message, sdk.AppendRecordsRequest)
    append = AppendRecordsRequest(
        stream_id=request.stream_ref.id,
        records=message.records,
        producer=message.producer,
    )
    return await _call_method(
        store,
        "AppendRecords",
        append,
        lambda append: store.append_records(
            append, request_id=request_id, context=context
        ),
        AppendRecordsResponse,
        check=lambda append: _check_append(append, limits),
        codec=converter.payload_codec,
        timeout=timeout,
    )


async def _read_records(
    store: temporalio.streams.StreamStore,
    codec: PayloadCodec | None,
    request: models.ReadRecordsRequest[Any],
    context: temporalio.streams.StreamStoreCallContext,
    timeout: timedelta | None,
) -> ReadRecordsResponse:
    read = ReadRecordsRequest(
        stream_id=request.stream_ref.id,
        after_offset=request.after_offset or b"",
        max_records=request.max_records or 0,
        max_bytes=request.max_bytes or 0,
    )
    # A Store may take a zero wait as one with no end, such as Redis BLOCK 0.
    if request.wait:
        read.wait.FromTimedelta(request.wait)

    def check_and_shorten(read: ReadRecordsRequest) -> None:
        # The check gets the caller's wait, so a shorter wait can't hide a bad one.
        _check_read(read)
        _shorten_wait(read, timeout)

    return await _call_method(
        store,
        "ReadRecords",
        read,
        lambda read: store.read_records(read, context=context),
        ReadRecordsResponse,
        check=check_and_shorten,
        codec=codec,
        timeout=timeout,
    )


async def _describe_stream(
    store: temporalio.streams.StreamStore,
    codec: PayloadCodec | None,
    request: models.DescribeStreamRequest[Any],
    context: temporalio.streams.StreamStoreCallContext,
    timeout: timedelta | None,
) -> DescribeStreamResponse:
    response = await _call_method(
        store,
        "DescribeStream",
        DescribeStreamRequest(stream_id=request.stream_ref.id),
        lambda describe: store.describe_stream(describe, context=context),
        DescribeStreamResponse,
        check=lambda describe: _check_stream_id(describe.stream_id),
        codec=codec,
        timeout=timeout,
    )
    _check_describe_answer(response)
    return response


def _shorten_wait(read: ReadRecordsRequest, timeout: timedelta | None) -> None:
    """Shorten the wait of ``read`` so that a Store that waits all of it still answers
    before ``timeout`` fails the read.

    The Store gets ``_READ_ANSWER_MARGIN`` to answer. A timeout under ten seconds
    gives it a tenth of the timeout, so that the Store can wait for most of it.
    """
    if not read.HasField("wait") or timeout is None or timeout <= timedelta(0):
        return
    longest = timeout - min(_READ_ANSWER_MARGIN, timeout / 10)
    if read.wait.ToTimedelta() > longest:
        read.wait.FromTimedelta(longest)


def _model_to_proto(
    model: object,
    payload_converter: PayloadConverter,
    failure_converter: FailureConverter,
) -> google.protobuf.message.Message:
    """Convert a system Nexus model straight to its proto message.

    A Nexus call would wrap the model in a payload first. A Store takes the proto
    itself, so this skips the payload. The converters still encode the user values
    inside the model, such as Record bodies.
    """
    converter = _get_transfer_type_converter(type(model))
    if converter is None:
        raise TypeError(f"{type(model).__name__} is not a system Nexus model")
    with temporalio.nexus.system._user_converter_context(
        temporalio.nexus.system._SystemNexusUserConverters(
            payload_converter, failure_converter
        )
    ):
        return converter.to_transfer_type(model)


def _model_from_proto(
    proto: google.protobuf.message.Message,
    model_type: type[_ModelT],
    payload_converter: PayloadConverter,
    failure_converter: FailureConverter,
) -> _ModelT:
    """Convert a proto message back to a ``model_type`` model."""
    converter = _get_transfer_type_converter(model_type)
    if converter is None:
        raise TypeError(f"{model_type.__name__} is not a system Nexus model")
    with temporalio.nexus.system._user_converter_context(
        temporalio.nexus.system._SystemNexusUserConverters(
            payload_converter, failure_converter
        )
    ):
        return converter.from_transfer_type(proto, model_type)


async def _call_stream_store(  # pyright: ignore[reportUnusedFunction]
    client: temporalio.client.Client,
    input: temporalio.client.StartNexusOperationInput[Any, ReturnType],
) -> temporalio.client.NexusOperationHandle[ReturnType]:
    """Run one Stream call of client or Activity code against a Store of the
    client's Stream config.
    """
    stream_config = client._config["stream_config"]
    if stream_config is None:
        raise ValueError(
            "Client has no stream_config, which every Stream call requires."
        )
    converter = client.data_converter
    codec = converter.payload_codec
    request = input.arg
    request_id = str(input._stream_request_id)
    context = temporalio.streams.StreamStoreCallContext(rpc_metadata=input.rpc_metadata)
    timeout = input.rpc_timeout
    response: google.protobuf.message.Message
    if isinstance(request, models.CreateStreamRequest):
        store = stream_config._store_for(request.new_stream_ref, client.namespace)
        response = await _create_stream(
            store, codec, request, request_id, context, timeout
        )
    elif isinstance(request, models.AppendRecordsRequest):
        store = stream_config._store_for(request.stream_ref, client.namespace)
        response = await _append_records(
            store,
            stream_config._limits(),
            converter,
            request,
            request_id,
            context,
            timeout,
        )
    elif isinstance(request, models.ReadRecordsRequest):
        store = stream_config._store_for(request.stream_ref, client.namespace)
        response = await _read_records(store, codec, request, context, timeout)
    elif isinstance(request, models.DescribeStreamRequest):
        store = stream_config._store_for(request.stream_ref, client.namespace)
        response = await _describe_stream(store, codec, request, context, timeout)
    else:
        raise TypeError(f"{type(request).__name__} is not a Stream request")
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
    # Each response is the proto of its result model, which the generated converter
    # reads. It decodes the Record bodies with the client's payload converter.
    handle._known_outcome = _model_from_proto(
        response,
        result_type,
        converter.payload_converter,
        converter.failure_converter,
    )
    return handle
