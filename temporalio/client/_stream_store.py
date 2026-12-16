"""Send the Stream calls of client and Activity code to a Store.

The server doesn't run Stream calls. A create, read, describe, append or flush reaches
the end of the client's interceptor chain, which sends it to a Store of the client's
``StreamConfig`` rather than to the server. An append queues here and a flush waits for
the queue. This module checks each request, and the answer to a create and to a
describe, the way the Stream runtime in Core's ``temporalio-streams`` crate does.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import contextvars
import dataclasses
import logging
import uuid
from collections.abc import Awaitable, Callable, Coroutine, Iterator, Mapping
from datetime import timedelta
from typing import Any, TypeVar

import google.protobuf.message

import temporalio.api.sdk.v1 as sdk
import temporalio.bridge.streams

# Worker modules import this module, so pydoctor can read it before the client package.
# A `from` import of a sibling here would then lose the package's re-exports.
import temporalio.client
import temporalio.nexus.system
import temporalio.streams
import temporalio.streams._store
from temporalio.api.enums.v1 import StreamErrorReason, StreamIdConflictPolicy
from temporalio.api.stream.v1 import (
    LocalActivityProducer,
    Producer,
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
    FailureConverter,
    PayloadCodec,
    PayloadConverter,
)
from temporalio.converter._payload_converter import _get_transfer_type_converter
from temporalio.nexus.system.stream_service import models
from temporalio.streams import StreamError

_ModelT = TypeVar("_ModelT")
_ResponseT = TypeVar("_ResponseT", bound=google.protobuf.message.Message)
_Write = Callable[[], Coroutine[Any, Any, AppendRecordsResponse]]

logger = logging.getLogger(__name__)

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
    call: Callable[[], Awaitable[object]],
    response_type: type[_ResponseT],
    timeout: timedelta | None,
) -> _ResponseT:
    """Call one Store method, and turn what goes wrong into a ``StreamError``.

    Three callers retry on ``STORE_UNAVAILABLE`` and on no other reason:

    * Core resends a Workflow append.
    * An Activity's retry policy runs the Activity again when the error fails it.
      The error of a client append reaches the Activity only from a later flush.
    * A Workflow create or describe runs as a Local Activity with one attempt. Its
      outage raises an error that fails the Workflow Task by default, and the task's
      next attempt calls the Store again.

    The SDK doesn't resend a client append.

    An unknown exception, or no answer within ``timeout``, becomes
    ``STORE_UNAVAILABLE``, which the callers above retry. A response of the wrong
    type becomes ``STORE_CORRUPT``, which they don't.
    """
    try:
        # A timeout of zero is no timeout, as for an RPC of the client.
        async with asyncio.timeout(timeout.total_seconds() if timeout else None):
            try:
                # A Store method that fails before its first await gets the same
                # reason as one that fails later, so the call starts here.
                response = await call()
            except StreamError:
                raise
            except (Exception, asyncio.CancelledError) as err:
                # A Store that cancels its own call, as a cancelled gRPC call does,
                # didn't serve it. A cancel of the caller stays a cancel.
                task = asyncio.current_task()
                if isinstance(err, asyncio.CancelledError) and (
                    task is None or task.cancelling()
                ):
                    raise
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
    return response


async def _create_stream(
    store: temporalio.streams.StreamStore,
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
    _check_create(create)
    response = await _call_method(
        store,
        "CreateStream",
        lambda: store.create_stream(create, request_id=request_id, context=context),
        CreateStreamResponse,
        timeout,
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
    codec: PayloadCodec | None,
    stream_id: str,
    message: sdk.AppendRecordsRequest,
    request_id: str,
    context: temporalio.streams.StreamStoreCallContext,
    timeout: timedelta | None,
) -> AppendRecordsResponse:
    """Append the converted Records of ``message`` to ``store``.

    Records have no serialization context, because any client or Workflow can read
    them. The codec gets one Record body per call.
    """
    # The visitor finds each payload of the request, so the codec can't miss one.
    if codec:
        await PayloadVisitor().visit(PayloadTransformVisitor(codec.encode), message)
    append = AppendRecordsRequest(
        stream_id=stream_id,
        records=message.records,
        producer=message.producer,
    )
    # The limits count the encoded bytes of each Record.
    _check_append(append, limits)
    return await _call_method(
        store,
        "AppendRecords",
        lambda: store.append_records(append, request_id=request_id, context=context),
        AppendRecordsResponse,
        timeout,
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
    _check_read(read)
    _shorten_wait(read, timeout)
    response = await _call_method(
        store,
        "ReadRecords",
        lambda: store.read_records(read, context=context),
        ReadRecordsResponse,
        timeout,
    )
    if codec:
        await PayloadVisitor().visit(PayloadTransformVisitor(codec.decode), response)
    return response


async def _describe_stream(
    store: temporalio.streams.StreamStore,
    request: models.DescribeStreamRequest[Any],
    context: temporalio.streams.StreamStoreCallContext,
    timeout: timedelta | None,
) -> DescribeStreamResponse:
    describe = DescribeStreamRequest(stream_id=request.stream_ref.id)
    _check_stream_id(describe.stream_id)
    response = await _call_method(
        store,
        "DescribeStream",
        lambda: store.describe_stream(describe, context=context),
        DescribeStreamResponse,
        timeout,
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

    A Nexus call would wrap the model in a payload first. A Store and a Core command
    of Workflow code take the proto itself, so this skips the payload. The converters
    still encode the user values inside the model, such as Record bodies.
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


def _stream_config(client: temporalio.client.Client) -> temporalio.streams.StreamConfig:
    stream_config = client._config["stream_config"]
    if stream_config is None:
        raise ValueError(
            "Client has no stream_config, which every Stream call requires."
        )
    return stream_config


_create_request_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "_create_request_id", default=None
)


@contextlib.contextmanager
def _create_call() -> Iterator[None]:  # pyright: ignore[reportUnusedFunction]
    """Give one create call one request id, so the Store writes a resend of an
    interceptor once.
    """
    token = _create_request_id.set(str(uuid.uuid4()))
    try:
        yield
    finally:
        _create_request_id.reset(token)


def _client_call(
    client: temporalio.client.Client,
    ref: models.StreamRef[Any],
    rpc_metadata: Mapping[str, str | bytes] | None,
) -> tuple[temporalio.streams.StreamStore, temporalio.streams.StreamStoreCallContext]:
    store = _stream_config(client)._store_for(ref, client.namespace)
    return store, temporalio.streams.StreamStoreCallContext(
        rpc_metadata=rpc_metadata or {}
    )


def _client_model(
    client: temporalio.client.Client,
    response: google.protobuf.message.Message,
    model_type: type[_ModelT],
) -> _ModelT:
    # Each response is the proto of its result model, which the generated converter
    # reads. It decodes the Record bodies with the client's payload converter.
    converter = client.data_converter
    return _model_from_proto(
        response, model_type, converter.payload_converter, converter.failure_converter
    )


async def _client_create_stream(  # pyright: ignore[reportUnusedFunction]
    client: temporalio.client.Client,
    request: models.CreateStreamRequest[Any],
    output_type: type[models.CreateStreamResult[Any]] | None,
    rpc_metadata: Mapping[str, str | bytes] | None,
    rpc_timeout: timedelta | None,
) -> models.CreateStreamResult[Any]:
    store, context = _client_call(client, request.new_stream_ref, rpc_metadata)
    request_id = _create_request_id.get() or str(uuid.uuid4())
    response = await _create_stream(store, request, request_id, context, rpc_timeout)
    return _client_model(client, response, output_type or models.CreateStreamResult)


async def _client_read_records(  # pyright: ignore[reportUnusedFunction]
    client: temporalio.client.Client,
    request: models.ReadRecordsRequest[Any],
    output_type: type[models.ReadRecordsResponse[Any]] | None,
    rpc_metadata: Mapping[str, str | bytes] | None,
    rpc_timeout: timedelta | None,
) -> models.ReadRecordsResponse[Any]:
    store, context = _client_call(client, request.stream_ref, rpc_metadata)
    response = await _read_records(
        store, client.data_converter.payload_codec, request, context, rpc_timeout
    )
    return _client_model(client, response, output_type or models.ReadRecordsResponse)


async def _client_describe_stream(  # pyright: ignore[reportUnusedFunction]
    client: temporalio.client.Client,
    request: models.DescribeStreamRequest[Any],
    rpc_metadata: Mapping[str, str | bytes] | None,
    rpc_timeout: timedelta | None,
) -> models.DescribeStreamResponse:
    store, context = _client_call(client, request.stream_ref, rpc_metadata)
    response = await _describe_stream(store, request, context, rpc_timeout)
    return _client_model(client, response, models.DescribeStreamResponse)


_MAX_ACTIVE_STREAMS = 1024
"""Most Streams one client keeps an append queue for. A queue with nothing pending
is dropped once the client has more, so appending to many Streams stays bounded."""

_MAX_PRODUCER_OFFSETS = 1024
"""Most Producers whose last offset one Stream's queue keeps. Each Activity attempt
is its own Producer, so a Stream fed by many attempts drops the coldest. A later
flush of a dropped Producer with no new append returns an empty offset."""


class _ClientStreamAppends:  # pyright: ignore[reportUnusedClass]
    """The appends of one client or its Activities, with one queue for each Store
    and Stream.
    """

    def __init__(self, client: temporalio.client.Client) -> None:
        self._client = client
        self._queues: collections.OrderedDict[tuple[str, str], _StreamAppends] = (
            collections.OrderedDict()
        )

    def append(
        self,
        request: models.AppendRecordsRequest[Any],
        rpc_metadata: Mapping[str, str | bytes] | None,
        rpc_timeout: timedelta | None,
    ) -> None:
        stream_config = _stream_config(self._client)
        store = stream_config._store_for(request.stream_ref, self._client.namespace)
        converter = self._client.data_converter
        # This runs at the call, so a later change to a body doesn't reach the Store.
        message = _model_to_proto(
            request, converter.payload_converter, converter.failure_converter
        )
        assert isinstance(message, sdk.AppendRecordsRequest)
        limits, codec = stream_config._limits(), converter.payload_codec
        context = temporalio.streams.StreamStoreCallContext(
            rpc_metadata=dict(rpc_metadata or {})
        )
        request_id, stream_id = str(uuid.uuid4()), request.stream_ref.id
        self._queue(store, stream_id).append(
            lambda: _append_records(
                store,
                limits,
                codec,
                stream_id,
                message,
                request_id,
                context,
                rpc_timeout,
            ),
            _producer_key(message.producer),
        )

    async def flush(
        self, request: models.FlushStreamRequest[Any], rpc_timeout: timedelta | None
    ) -> models.FlushStreamResponse:
        store = _stream_config(self._client)._store_for(
            request.stream_ref, self._client.namespace
        )
        queue = self._queue(store, request.stream_ref.id)
        converter = self._client.data_converter
        message = _model_to_proto(
            request, converter.payload_converter, converter.failure_converter
        )
        assert isinstance(message, sdk.FlushStreamRequest)
        try:
            # A timeout of zero is no timeout, as for an RPC of the client.
            async with asyncio.timeout(
                rpc_timeout.total_seconds() if rpc_timeout else None
            ):
                flushed = await queue.flush(_producer_key(message.producer))
        except TimeoutError as err:
            raise StreamError(
                f"The Stream Store '{store.name()}' didn't answer the appends before "
                "the flush within its rpc_timeout",
                reason=StreamErrorReason.STREAM_ERROR_REASON_STORE_UNAVAILABLE,
            ) from err
        return _model_from_proto(
            flushed,
            models.FlushStreamResponse,
            converter.payload_converter,
            converter.failure_converter,
        )

    def _queue(
        self, store: temporalio.streams.StreamStore, stream_id: str
    ) -> _StreamAppends:
        key = (store.name(), stream_id)
        queue = self._queues.get(key)
        if queue is None:
            queue = self._queues[key] = _StreamAppends()
            self._evict_idle(key)
        else:
            self._queues.move_to_end(key)
        return queue

    def _evict_idle(self, keep: tuple[str, str]) -> None:
        # Drop the least-recently-used Streams that have nothing pending, so a client
        # that appends to many Streams doesn't keep a queue for each one forever.
        for key in list(self._queues):
            if len(self._queues) <= _MAX_ACTIVE_STREAMS:
                break
            if key != keep and self._queues[key]._is_idle():
                del self._queues[key]


@dataclasses.dataclass(frozen=True)
class _Append:
    write: _Write
    # The Store call runs in the context of the caller, as a Store call of a create
    # does.
    context: contextvars.Context
    producer: bytes


@dataclasses.dataclass(frozen=True)
class _Flush:
    answer: asyncio.Future[sdk.FlushStreamResponse]
    producer: bytes


class _StreamAppends:
    """The appends and flushes of one client to one Stream, run in call order.

    One task writes the appends one at a time, so the Store gets them in call order.
    It answers a flush when it reaches it, after the appends before it. As in Core,
    a flush reports the first failure of its Producer's appends that no earlier flush
    reported, or else the last offset of its Producer. The Producer's appends after a
    failure are refused with no Store call until a flush reports it, so the Records
    of a Producer have no gap.
    """

    def __init__(self) -> None:
        # A step stays first in the queue until it is done.
        self._steps: collections.deque[_Append | _Flush] = collections.deque()
        self._consumer: asyncio.Task[None] | None = None
        self._failures: dict[bytes, BaseException] = {}
        self._last_offsets: collections.OrderedDict[bytes, bytes] = (
            collections.OrderedDict()
        )
        # Steps queued per Producer, so its offset isn't dropped while one of its
        # appends or flushes is still in flight.
        self._pending: collections.Counter[bytes] = collections.Counter()

    def _is_idle(self) -> bool:
        return not self._steps and self._consumer is None and not self._failures

    def append(self, write: _Write, producer: bytes) -> None:
        self._push(_Append(write, contextvars.copy_context(), producer))

    async def flush(self, producer: bytes) -> sdk.FlushStreamResponse:
        answer = asyncio.get_running_loop().create_future()
        self._push(_Flush(answer, producer))
        try:
            # A cancelled answer leaves its failure to the next flush.
            return await answer
        except asyncio.CancelledError:
            # A cancel in the step that answers the flush reaches the caller after it.
            if (
                answer.done()
                and not answer.cancelled()
                and (failure := answer.exception()) is not None
            ):
                self._failures[producer] = failure
            raise

    def _push(self, step: _Append | _Flush) -> None:
        loop = asyncio.get_running_loop()
        consumer = self._consumer
        # A consumer cancelled before its first step doesn't run its handler.
        if consumer is not None and (
            consumer.done() or consumer.get_loop().is_closed()
        ):
            self._lose()
        elif consumer is not None and consumer.get_loop() is not loop:
            raise RuntimeError(
                "The earlier appends of this Stream still run on another event loop, "
                "and a client's appends to a Stream run on one loop at a time"
            )
        self._steps.append(step)
        self._pending[step.producer] += 1
        if self._consumer is None:
            self._consumer = loop.create_task(self._consume())

    async def _consume(self) -> None:
        consumer, steps = asyncio.current_task(), self._steps
        try:
            while steps:
                step = steps[0]
                if isinstance(step, _Flush):
                    self._answer(step)
                else:
                    await self._write(step)
                steps.popleft()
                self._unpend(step.producer)
        except BaseException:
            # The coroutine of a consumer whose loop closed can end much later, after
            # a new consumer took over.
            if self._consumer is consumer:
                self._lose()
            raise
        self._consumer = None

    def _lose(self) -> None:
        """Answer the steps of a consumer that stopped. Its appends become the
        failure, since the Store may not have written them.
        """
        for step in self._steps:
            if isinstance(step, _Append):
                self._failures.setdefault(
                    step.producer,
                    RuntimeError(
                        "The task that writes a client's appends to a Stream stopped "
                        "before the Store answered them"
                    ),
                )
            elif not step.answer.get_loop().is_closed():
                self._answer(step)
        self._steps.clear()
        self._pending.clear()
        self._consumer = None

    def _unpend(self, producer: bytes) -> None:
        if self._pending[producer] <= 1:
            del self._pending[producer]
        else:
            self._pending[producer] -= 1

    def _evict_offsets(self) -> None:
        # Keep a bounded number of Producer offsets. Drop the least-recently-written
        # Producer that has no step in flight, since only a later flush of it with no
        # new append would still read its offset.
        while len(self._last_offsets) > _MAX_PRODUCER_OFFSETS:
            for producer in self._last_offsets:
                if producer not in self._pending:
                    del self._last_offsets[producer]
                    break
            else:
                return

    async def _write(self, step: _Append) -> None:
        if step.producer in self._failures:
            return
        loop = asyncio.get_running_loop()
        try:
            response = await loop.create_task(step.write(), context=step.context)
        except Exception as err:
            self._failures[step.producer] = err
            return
        if response.last_offset:
            self._last_offsets[step.producer] = response.last_offset
            self._last_offsets.move_to_end(step.producer)
            self._evict_offsets()

    def _answer(self, step: _Flush) -> None:
        if step.answer.done():
            return
        failure = self._failures.pop(step.producer, None)
        if failure is not None:
            step.answer.set_exception(failure)
        else:
            last_offset = self._last_offsets.get(step.producer, b"")
            if step.producer in self._last_offsets:
                self._last_offsets.move_to_end(step.producer)
            step.answer.set_result(sdk.FlushStreamResponse(last_offset=last_offset))


def _producer_key(producer: Producer) -> bytes:
    return producer.SerializeToString(deterministic=True)


class _StoreCaller:  # pyright: ignore[reportUnusedClass]
    """Run Core's calls of a Python Store on the Worker's event loop, where Core can
    cancel them.
    """

    def __init__(self, store: temporalio.streams.StreamStore) -> None:
        self._store = store

    async def create_stream(
        self, request: bytes, request_id: str, on_task: temporalio.bridge.streams.OnTask
    ) -> bytes:
        create = CreateStreamRequest.FromString(request)
        return await self._call(
            on_task,
            "CreateStream",
            lambda: self._store.create_stream(
                create,
                request_id=request_id,
                context=temporalio.streams.StreamStoreCallContext(),
            ),
            CreateStreamResponse,
        )

    async def append_records(
        self, request: bytes, request_id: str, on_task: temporalio.bridge.streams.OnTask
    ) -> bytes:
        append = AppendRecordsRequest.FromString(request)
        return await self._call(
            on_task,
            "AppendRecords",
            lambda: self._store.append_records(
                append,
                request_id=request_id,
                context=temporalio.streams.StreamStoreCallContext(),
            ),
            AppendRecordsResponse,
        )

    async def read_records(
        self, request: bytes, on_task: temporalio.bridge.streams.OnTask
    ) -> bytes:
        read = ReadRecordsRequest.FromString(request)
        return await self._call(
            on_task,
            "ReadRecords",
            lambda: self._store.read_records(
                read, context=temporalio.streams.StreamStoreCallContext()
            ),
            ReadRecordsResponse,
        )

    async def describe_stream(
        self, request: bytes, on_task: temporalio.bridge.streams.OnTask
    ) -> bytes:
        describe = DescribeStreamRequest.FromString(request)
        return await self._call(
            on_task,
            "DescribeStream",
            lambda: self._store.describe_stream(
                describe, context=temporalio.streams.StreamStoreCallContext()
            ),
            DescribeStreamResponse,
        )

    async def _call(
        self,
        on_task: temporalio.bridge.streams.OnTask,
        operation: str,
        call: Callable[[], Awaitable[object]],
        response_type: type[google.protobuf.message.Message],
    ) -> bytes:
        # Core gets the Python task before any Store work starts, so that it can
        # cancel the call.
        task = asyncio.current_task()
        assert task
        on_task(task)
        try:
            response = await _call_method(
                self._store, operation, call, response_type, None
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
