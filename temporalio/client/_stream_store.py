"""Send the Stream calls of client and Activity code to a Store.

The server doesn't run Stream calls, so they end here, at the end of the client's
interceptor chain. A create, read, describe or append calls a Store of the client's
``StreamConfig``. A flush makes no Store call, and waits for the appends before it. This
module checks each request, and the response to a create, a read, an append and a
describe, with the same rules as the Stream runtime in Core's ``temporalio-streams``
crate.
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

import temporalio.activity
import temporalio.api.sdk.v1 as sdk
import temporalio.bridge.streams

# Worker modules import this module, so pydoctor can read it before the client package.
# A `from` import of a sibling here would then lose the package's re-exports.
import temporalio.client
import temporalio.nexus.system
import temporalio.nexus.system._support
import temporalio.streams
import temporalio.streams._store
from temporalio.api.enums.v1 import StreamErrorReason, StreamIdConflictPolicy
from temporalio.api.stream.v1 import (
    LocalActivityProducer,
    Producer,
    StandaloneActivityProducer,
    StreamRecord,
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
    DueWatch,
    DueWatchesRequest,
    ReadRecordsRequest,
    ReadRecordsResponse,
    RemoveWatchesRequest,
    RemoveWatchesResponse,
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
from temporalio.nexus.system.stream_service._item_iterator import ItemIterator
from temporalio.streams import StreamError

_ModelT = TypeVar("_ModelT")
_ResponseT = TypeVar("_ResponseT", bound=google.protobuf.message.Message)

logger = logging.getLogger(__name__)

_READ_WAIT = timedelta(minutes=1)
"""Maximum time that a client read waits for new Records on each page after the first.
Without this wait, a reader at the end of a Stream would call the Store in a busy
loop."""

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
    # Only Core sets the `sequence` of a Workflow Producer's append. Without it, a Store
    # could mistake a new append for a repeat and not write its Records.
    of_workflow = request.producer.HasField("workflow")
    if of_workflow and request.sequence < 1:
        raise _invalid(
            f"The append of a Workflow Producer has the sequence {request.sequence}, "
            "and it must be 1 or more"
        )
    if not of_workflow and request.sequence != 0:
        raise _invalid(
            f"The append has the sequence {request.sequence}, and only a Workflow "
            "Producer sets one"
        )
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


def _check_read_answer(
    request: ReadRecordsRequest, response: ReadRecordsResponse
) -> None:
    newest = request.after_offset
    for at, record in enumerate(response.records):
        if len(record.offset) > _MAX_OFFSET_BYTES:
            raise _corrupt(
                f"The offset of Record {at} exceeds {_MAX_OFFSET_BYTES} bytes"
            )
        if not record.HasField("body") or not record.HasField("producer"):
            raise _corrupt(f"Record {at} is missing its body or Producer")
        # Repeated or decreasing offsets can make the reader return duplicates
        # indefinitely.
        if record.offset <= newest:
            before = "the one before it" if at else "the after_offset of the read"
            raise _corrupt(
                f"The Store returned Record {at} of a page with an offset that is not "
                f"higher than {before}"
            )
        newest = record.offset


def _check_last_offset(
    response: DescribeStreamResponse | AppendRecordsResponse,
) -> None:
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


@contextlib.contextmanager
def _store_errors(
    store: temporalio.streams.StreamStore, operation: str
) -> Iterator[None]:
    """Turn an unknown exception of a Store method into ``STORE_UNAVAILABLE``."""
    task = asyncio.current_task()
    # If the task caught a cancel without calling `uncancel`, its count is above zero.
    cancels = task.cancelling() if task else 0
    try:
        yield
    except StreamError:
        raise
    except (Exception, asyncio.CancelledError) as err:
        # Propagate caller cancellation. Treat a cancelled Store call
        # (e.g. a cancelled gRPC request) as an outage.
        if isinstance(err, asyncio.CancelledError) and (
            task is None or task.cancelling() > cancels
        ):
            raise
        raise StreamError(
            f"The Stream Store '{store.name()}' failed the {operation} call "
            f"with {type(err).__name__}: {err}",
            reason=StreamErrorReason.STREAM_ERROR_REASON_STORE_UNAVAILABLE,
        ) from err


async def _call_method(
    store: temporalio.streams.StreamStore,
    operation: str,
    call: Callable[[], Awaitable[object]],
    response_type: type[_ResponseT],
    timeout: timedelta | None,
) -> _ResponseT:
    """Call one Store method, and turn what goes wrong into a ``StreamError``.

    An unknown exception, or no answer within ``timeout``, becomes
    ``STORE_UNAVAILABLE``. A response of the wrong type becomes ``STORE_CORRUPT``.
    """
    try:
        # A timeout of zero is no timeout, as for an RPC of the client.
        async with asyncio.timeout(timeout.total_seconds() if timeout else None):
            with _store_errors(store, operation):
                # A Store method that fails before its first await gets the same
                # reason as one that fails later, so the call starts here.
                response = await call()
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
    _check_read_answer(read, response)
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
    _check_last_offset(response)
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
    """Return the proto message of a system Nexus model. The converters encode the
    user values inside the model, such as Record bodies.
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
    request_id = str(uuid.uuid4())
    response = await _create_stream(store, request, request_id, context, rpc_timeout)
    return _client_model(client, response, output_type or models.CreateStreamResult)


class _ClientStreamRead(  # pyright: ignore[reportUnusedClass]
    ItemIterator[models.StreamRecord[Any]]
):
    """Async iterator over the Records of a Stream, for client and Activity code.

    After an error or a cancel, the next ``anext`` resumes after the last Record that
    the iterator returned. An async generator can't do that, because an error ends it.
    """

    def __init__(
        self,
        client: temporalio.client.Client,
        request: models.ReadRecordsRequest[Any],
        item_type: type[models.StreamRecord[Any]],
        rpc_metadata: Mapping[str, str | bytes] | None,
        rpc_timeout: timedelta | None,
    ) -> None:
        self._client = client
        # The caller can change its ref while the iterator is open, and the offset of the
        # last Record is valid only for this Stream.
        self._request = dataclasses.replace(
            request, stream_ref=dataclasses.replace(request.stream_ref)
        )
        self._item_type = item_type
        self._rpc_metadata = rpc_metadata
        self._rpc_timeout = rpc_timeout
        self._after_offset = request.after_offset
        """Offset of the last Record that the iterator returned. Before the first one,
        the ``after_offset`` of the request."""
        self._call: (
            tuple[
                temporalio.streams.StreamStore,
                temporalio.streams.StreamStoreCallContext,
            ]
            | None
        ) = None
        self._wait: timedelta | None = None
        self._page: collections.deque[StreamRecord] = collections.deque()
        self._running = False
        self._closed = False

    def __aiter__(self) -> _ClientStreamRead:
        return self

    async def __anext__(self) -> models.StreamRecord[Any]:
        self._assert_not_running("anext")
        if self._closed:
            raise StopAsyncIteration
        self._running = True
        try:
            while not self._page:
                await self._read_page()
        finally:
            self._running = False
        # Convert before removing the Record so a failed conversion can be retried.
        record = self._page[0]
        converted = _client_model(self._client, record, self._item_type)
        self._page.popleft()
        self._after_offset = record.offset
        return converted

    async def aclose(self) -> None:
        """Close the iterator. Any unread Records of the page are dropped."""
        self._assert_not_running("aclose")
        self._closed = True
        self._page.clear()

    async def _read_page(self) -> None:
        client = self._client
        # An offset is only valid in its own Store, and a selector can change its choice.
        if self._call is None:
            self._call = _client_call(
                client, self._request.stream_ref, self._rpc_metadata
            )
        store, context = self._call
        request = dataclasses.replace(
            self._request, after_offset=self._after_offset, wait=self._wait
        )
        response = await _read_records(
            store,
            client.data_converter.payload_codec,
            request,
            context,
            self._rpc_timeout,
        )
        self._page.extend(response.records)
        self._wait = _READ_WAIT

    def _assert_not_running(self, method: str) -> None:
        if self._running:
            raise RuntimeError(f"{method}(): the iterator is already running")


async def _client_describe_stream(  # pyright: ignore[reportUnusedFunction]
    client: temporalio.client.Client,
    request: models.DescribeStreamRequest[Any],
    rpc_metadata: Mapping[str, str | bytes] | None,
    rpc_timeout: timedelta | None,
) -> models.DescribeStreamResponse:
    store, context = _client_call(client, request.stream_ref, rpc_metadata)
    response = await _describe_stream(store, request, context, rpc_timeout)
    return _client_model(client, response, models.DescribeStreamResponse)


_MAX_LINES = 1024
"""Maximum number of append lines that one client keeps. A line has the appends of one
Producer to one Stream. The key of a line includes the attempt of the Producer, so by
default each Activity attempt has separate lines.

A client with this many lines drops the least recently used idle line to make room for a
new one. An idle line has no pending append, and no failure that no flush raised. A line
of an ended Activity attempt is also idle if it has such a failure. If no line is idle,
the client refuses an append that needs a new line. A dropped line loses its last offset,
so the next flush of that Producer returns no offset if no new append comes before it."""


class _ClientStreamAppends:  # pyright: ignore[reportUnusedClass]
    """The appends of one client and its Activities, with a separate line for each
    Store, Stream and Producer.
    """

    def __init__(self, client: temporalio.client.Client) -> None:
        self._client = client
        self._lines: collections.OrderedDict[tuple[str, str, bytes], _Line] = (
            collections.OrderedDict()
        )

    def append(
        self,
        request: models.AppendRecordsRequest[Any],
        rpc_metadata: Mapping[str, str | bytes] | None,
        rpc_timeout: timedelta | None,
    ) -> None:
        """Start an append. The SDK calls the Store after encoding the Records.
        The next flush for this Producer and Stream reports the result.

        ``rpc_timeout`` limits the Store call of the append, and doesn't include the
        time of the codec. When it runs out, the SDK drops this append and the pending
        appends after it in the same line. It drops the newest first, as for a cancelled
        flush. The next flush reports the drop.
        """
        stream_config = _stream_config(self._client)
        store = stream_config._store_for(request.stream_ref, self._client.namespace)
        converter = self._client.data_converter
        # Snapshot the values before the caller can mutate them.
        message = _model_to_proto(
            request, converter.payload_converter, converter.failure_converter
        )
        assert isinstance(message, sdk.AppendRecordsRequest)
        limits, codec = stream_config._limits(), converter.payload_codec
        context = temporalio.streams.StreamStoreCallContext(
            rpc_metadata=dict(rpc_metadata or {})
        )
        request_id, stream_id = str(uuid.uuid4()), request.stream_ref.id

        async def encode() -> AppendRecordsRequest:
            # Records have no serialization context, because any client or Workflow
            # can read them. The visitor gives the codec one Record body per call.
            if codec:
                await PayloadVisitor().visit(
                    PayloadTransformVisitor(codec.encode), message
                )
            append = AppendRecordsRequest(
                stream_id=stream_id, records=message.records, producer=message.producer
            )
            # The limits count the encoded bytes of each Record.
            _check_append(append, limits)
            return append

        async def write(append: AppendRecordsRequest) -> AppendRecordsResponse:
            response = await _call_method(
                store,
                "AppendRecords",
                lambda: store.append_records(
                    append, request_id=request_id, context=context
                ),
                AppendRecordsResponse,
                None,
            )
            _check_last_offset(response)
            return response

        if temporalio.activity.in_activity():
            temporalio.activity._Context.current().stream_appends.add(self)
        self._line(store, stream_id, message.producer).append(
            encode,
            write,
            # A timeout of zero is no timeout, as for an RPC of the client.
            rpc_timeout.total_seconds() if rpc_timeout else None,
            _unavailable(
                f"The Stream Store '{store.name()}' didn't answer the AppendRecords "
                "call within its rpc_timeout"
            ),
        )

    async def flush(
        self, request: models.FlushStreamRequest[Any]
    ) -> models.FlushStreamResponse:
        store = _stream_config(self._client)._store_for(
            request.stream_ref, self._client.namespace
        )
        converter = self._client.data_converter
        message = _model_to_proto(
            request, converter.payload_converter, converter.failure_converter
        )
        assert isinstance(message, sdk.FlushStreamRequest)
        key = _line_key(store, request.stream_ref.id, message.producer)
        response = sdk.FlushStreamResponse()
        # Without a line, no append is pending and no failure is left to raise.
        if key in self._lines:
            self._lines.move_to_end(key)
            response = await self._lines[key].flush()
        return _model_from_proto(
            response,
            models.FlushStreamResponse,
            converter.payload_converter,
            converter.failure_converter,
        )

    def end_attempt(self) -> None:
        """Drop the lines of the current Activity attempt that have no pending append,
        and log a warning for each one that has a failure that no flush raised. The
        Worker calls this after the code of the attempt ended.

        A pending append goes on, because an Activity that ends right after an append
        would otherwise lose the Record. Its line stays until the append has a result
        and the client needs room. Nothing logs a failure of such a line, even if it
        came before the end of the attempt. A flush with the same Producer still raises
        the failure, as long as the client has the line.

        A new append with the same Producer undoes this, and its failure stays until a
        flush raises it. That includes an append of a task that outlives its attempt.
        The Worker doesn't call this for an Activity that completes asynchronously, and
        it can't clean up a client inside a process pool.

        The server can start the next attempt while the code of this one still runs. If that
        attempt made the last append of a line, the line stays as it is.

        This applies only to the default Producer of the attempt. If Activity code passed
        another Producer, its caller can still flush with that one.
        """
        info = temporalio.activity.info()
        converter = self._client.data_converter
        producer = _model_to_proto(
            temporalio.nexus.system._support.activity_producer(info),
            converter.payload_converter,
            converter.failure_converter,
        ).SerializeToString(deterministic=True)
        for key, line in list(self._lines.items()):
            if key[2] != producer or line._attempt != info.task_token:
                continue
            line._end()
            if not line._is_idle():
                continue
            if (err := line._failure) is not None:
                # The message of an error can have user data, so log only its type.
                reason = (
                    err.type if isinstance(err, StreamError) else type(err).__name__
                )
                temporalio.activity.logger.warning(
                    f"An append of the Activity attempt to the Stream '{key[1]}' failed "
                    f"with {reason}, and no flush raised the failure"
                )
            if self._lines.get(key) is line:
                del self._lines[key]

    def _line(
        self,
        store: temporalio.streams.StreamStore,
        stream_id: str,
        producer: Producer,
    ) -> _Line:
        key = _line_key(store, stream_id, producer)
        if key in self._lines:
            self._lines.move_to_end(key)
            return self._lines[key]
        if len(self._lines) >= _MAX_LINES:
            # A sync Activity can append from another thread, so scan a copy.
            for idle, line in list(self._lines.items()):
                if line._is_idle():
                    self._lines.pop(idle, None)
                    if len(self._lines) < _MAX_LINES:
                        break
            else:
                raise RuntimeError(
                    f"The client keeps at most {_MAX_LINES} append lines, one for each "
                    "Producer and Stream, and each of them has a pending append or a "
                    "failure that no flush raised. A flush of those Producers makes "
                    "room for a new line"
                )
        line = self._lines[key] = _Line()
        return line


@dataclasses.dataclass(eq=False)
class _Call:
    """One append of a line. The line keeps it until it has processed the result."""

    seq: int
    encode: Callable[[], Coroutine[Any, Any, AppendRecordsRequest]]
    """Runs the codec and the checks, and returns the request for the Store."""
    write: Callable[[AppendRecordsRequest], Awaitable[AppendRecordsResponse]]
    timeout: float | None
    """The seconds that the Store call may take, or ``None`` for no bound."""
    timed_out: StreamError
    caller: contextvars.Context
    """The context of the caller. The codec and the Store call run in it, as for a
    create."""
    task: asyncio.Task[Any] | None = None
    result: AppendRecordsResponse | BaseException | None = None


@dataclasses.dataclass(eq=False)
class _Flush:
    answer: asyncio.Future[sdk.FlushStreamResponse]
    through: int
    """The ``seq`` of the last append before the flush."""
    failure: BaseException | None
    """The first failure among the appends that the flush reports."""


class _Line:
    """The appends of one Producer, with its attempt, to one Stream of a Store.

    The line encodes the appends one at a time, and starts each Store call without
    waiting for the results of the calls before it. A refusal doesn't stop the appends
    after it. A flush waits until each append before it has a result. It reports the
    first failure among them that no flush reported, or else the last offset of the
    line.

    An append stays pending until the Store responds. If a waiting flush is cancelled,
    the line drops all its pending appends. If the ``rpc_timeout`` of an append runs
    out, the line drops that append and the pending ones after it. It drops the newest
    first, so the Store doesn't write an append without the ones before it. The next
    flush reports the drop.
    """

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._next_seq = 1
        # The appends whose result isn't processed yet, in call order. The Store can
        # respond out of order, so the line processes results only from the front.
        self._calls: collections.deque[_Call] = collections.deque()
        # The appends that wait for the codec before their Store call.
        self._unstarted: collections.deque[_Call] = collections.deque()
        self._starter: asyncio.Task[None] | None = None
        self._flushes: collections.deque[_Flush] = collections.deque()
        # The flushes with a failure that their caller hasn't received yet. If the caller
        # is cancelled, the line needs the failure for the next flush, so it isn't idle.
        self._failed_flushes: set[_Flush] = set()
        # The first failure among the appends after the last flush.
        self._failure: BaseException | None = None
        self._last_offset = b""
        # The task token of the Activity attempt that made the last append, if one did.
        self._attempt: bytes | None = None
        # Whether that attempt ended.
        self._ended = False

    def _is_idle(self) -> bool:
        """Whether the client can drop the line."""
        return (
            not self._calls
            and not self._flushes
            and not self._failed_flushes
            and (self._ended or self._failure is None)
        )

    def _end(self) -> None:
        """Mark the line as one of an ended Activity attempt.

        Nothing can answer the appends of a closed event loop, such as one that a sync
        Activity made for its calls, so this fails them. A loop that stopped but isn't
        closed can run again, so its appends stay pending, and the line stays too.
        """
        self._ended = True
        if self._loop is not None and self._loop.is_closed():
            self._lose()

    def append(
        self,
        encode: Callable[[], Coroutine[Any, Any, AppendRecordsRequest]],
        write: Callable[[AppendRecordsRequest], Awaitable[AppendRecordsResponse]],
        timeout: float | None,
        timed_out: StreamError,
    ) -> None:
        loop = self._enter()
        in_activity = temporalio.activity.in_activity()
        self._attempt = temporalio.activity.info().task_token if in_activity else None
        self._ended = False
        call = _Call(
            self._next_seq,
            encode,
            write,
            timeout,
            timed_out,
            contextvars.copy_context(),
        )
        self._next_seq += 1
        self._calls.append(call)
        self._unstarted.append(call)
        if self._starter is None:
            self._starter = loop.create_task(self._start_calls())

    async def flush(self) -> sdk.FlushStreamResponse:
        loop = self._enter()
        flush = _Flush(loop.create_future(), self._next_seq - 1, self._failure)
        self._failure = None
        self._flushes.append(flush)
        self._fold()
        try:
            # Without the shield, a cancel of the caller cancels the answer too, and a
            # refusal that arrives right then would be lost.
            return await asyncio.shield(flush.answer)
        except asyncio.CancelledError:
            # Cancelling a flush that already has its answer must not drop any append.
            waits = flush in self._flushes
            self._abandon(flush)
            if waits:
                self._drop(
                    _unavailable(
                        "A flush was cancelled before the Store answered the append, "
                        "so the SDK dropped it"
                    )
                )
            raise
        finally:
            self._failed_flushes.discard(flush)

    def _enter(self) -> asyncio.AbstractEventLoop:
        loop = asyncio.get_running_loop()
        if self._loop is not None and self._loop is not loop:
            tasks = [self._starter, *(call.task for call in self._calls)]
            runs = bool(self._flushes) or any(
                task is not None and not task.done() for task in tasks
            )
            if not self._loop.is_closed() and runs:
                raise RuntimeError(
                    "The earlier appends of this Stream still run on another event "
                    "loop, and a client's appends to a Stream run on one loop at a time"
                )
            self._lose()
        elif self._starter is not None and self._starter.done():
            # An eager task can finish starting the writes before create_task returns.
            if self._starter.cancelled() or self._starter.exception() is not None:
                self._lose()
            else:
                self._starter = None
        self._loop = loop
        return loop

    def _lose(self) -> None:
        """Fail the pending appends after their tasks or event loop stopped.

        The Store may have written some of them.
        """
        lost = RuntimeError(
            "The task that writes a client's appends to a Stream stopped before the "
            "Store answered them"
        )
        # The flushes of a closed loop have no caller left.
        for flush in [f for f in self._flushes if f.answer.get_loop().is_closed()]:
            self._abandon(flush)
        for call in self._calls:
            if call.result is None:
                call.result = lost
        self._starter = None
        self._fold()

    async def _start_calls(self) -> None:
        starter = asyncio.current_task()
        try:
            while self._unstarted:
                await self._start(self._unstarted[0])
                self._unstarted.popleft()
        except BaseException:
            # A starter of a closed loop can end after a new one took over the line.
            if self._starter is starter:
                self._lose()
            raise
        self._starter = None

    async def _start(self, call: _Call) -> None:
        # The append can be dropped before the codec runs or while it runs.
        if call.result is not None:
            return
        loop = asyncio.get_running_loop()
        try:
            encoding = loop.create_task(call.encode(), context=call.caller)
            call.task = encoding
            append = await encoding
        except asyncio.CancelledError:
            # Dropping an append cancels its codec. Keep starting the remaining calls.
            starter = asyncio.current_task()
            if call.result is not None and starter and not starter.cancelling():
                return
            raise
        except Exception as err:
            self._resolve(call, err)
            return
        if call.result is not None:
            return
        call.task = loop.create_task(self._write(call, append), context=call.caller)

    async def _write(self, call: _Call, append: AppendRecordsRequest) -> None:
        timer = None
        if call.timeout is not None:
            timer = asyncio.get_running_loop().call_later(
                call.timeout, self._drop, call.timed_out, call
            )
        try:
            self._resolve(call, await call.write(append))
        except asyncio.CancelledError:
            # `asyncio.run` cancels an outstanding write when it ends. If `_drop`
            # cancelled the write, the call already has a result.
            self._resolve(
                call,
                RuntimeError(
                    "The task that writes a client's appends to a Stream stopped "
                    "before the Store answered them"
                ),
            )
            raise
        except Exception as err:
            self._resolve(call, err)
        finally:
            if timer is not None:
                timer.cancel()

    def _resolve(
        self, call: _Call, result: AppendRecordsResponse | BaseException
    ) -> None:
        if call.result is None:
            call.result = result
            self._fold()

    def _drop(self, error: StreamError, since: _Call | None = None) -> None:
        """Drop the pending appends from ``since`` on, or all of them for ``None``.
        Once ``since`` has a result, its timeout drops nothing.
        """
        if since is not None and since.result is not None:
            return
        # Cancel the newest first, so the Store doesn't write an append without the
        # ones before it.
        for call in reversed(self._calls):
            if call.result is None:
                if call.task is not None:
                    call.task.cancel()
                call.result = error
            if call is since:
                break
        self._fold()

    def _fold(self) -> None:
        """Process completed calls in order and resolve each flush once all
        its appends finish.
        """
        while self._calls and self._calls[0].result is not None:
            call = self._calls.popleft()
            self._answer_before(call.seq)
            if isinstance(call.result, BaseException):
                # The first flush that came after the append reports its failure.
                flush = next((f for f in self._flushes if call.seq <= f.through), None)
                if flush is not None and flush.failure is None:
                    flush.failure = call.result
                elif flush is None and self._failure is None:
                    self._failure = call.result
            elif call.result and call.result.last_offset:
                self._last_offset = call.result.last_offset
        self._answer_before(self._calls[0].seq if self._calls else self._next_seq)

    def _answer_before(self, seq: int) -> None:
        while self._flushes and self._flushes[0].through < seq:
            flush = self._flushes.popleft()
            if flush.failure is not None:
                self._failed_flushes.add(flush)
                flush.answer.set_exception(flush.failure)
            else:
                flush.answer.set_result(
                    sdk.FlushStreamResponse(last_offset=self._last_offset)
                )

    def _abandon(self, flush: _Flush) -> None:
        """Pass the failure of ``flush`` to the next flush, if its caller didn't receive
        it. If the next flush already has a failure, this one replaces it, because it
        came first.
        """
        if flush in self._flushes:
            at = self._flushes.index(flush)
            del self._flushes[at]
            failure = flush.failure
            later = self._flushes[at] if at < len(self._flushes) else None
        else:
            answered = flush.answer.done() and not flush.answer.cancelled()
            failure = flush.answer.exception() if answered else None
            later = self._flushes[0] if self._flushes else None
        if failure is None:
            return
        if later is not None:
            later.failure = failure
        else:
            self._failure = failure


def _unavailable(message: str) -> StreamError:
    return StreamError(
        message, reason=StreamErrorReason.STREAM_ERROR_REASON_STORE_UNAVAILABLE
    )


def _line_key(
    store: temporalio.streams.StreamStore, stream_id: str, producer: Producer
) -> tuple[str, str, bytes]:
    return store.name(), stream_id, producer.SerializeToString(deterministic=True)


class _StoreCaller:  # pyright: ignore[reportUnusedClass]
    """Adapter that runs Core's calls to a Python Store on the Worker's event loop,
    where Core can cancel them.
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

    async def due_watches(
        self,
        request: bytes,
        send: temporalio.bridge.streams.SendWatch,
        on_task: temporalio.bridge.streams.OnTask,
    ) -> None:
        due = DueWatchesRequest.FromString(request)
        with (
            self._core_call(on_task, "DueWatches"),
            _store_errors(self._store, "DueWatches"),
        ):
            watches = self._store.due_watches(
                due, context=temporalio.streams.StreamStoreCallContext()
            )
            try:
                async for watch in watches:
                    if not isinstance(watch, DueWatch):
                        raise _corrupt(
                            f"The Stream Store '{self._store.name()}' sent a "
                            f"{type(watch).__name__}, not a DueWatch"
                        )
                    await send(watch.SerializeToString())
            finally:
                # Close generators and other iterators that support `aclose`
                # without waiting for garbage collection.
                if aclose := getattr(watches, "aclose", None):
                    await aclose()

    async def remove_watches(
        self, request: bytes, on_task: temporalio.bridge.streams.OnTask
    ) -> bytes:
        remove = RemoveWatchesRequest.FromString(request)
        return await self._call(
            on_task,
            "RemoveWatches",
            lambda: self._store.remove_watches(
                remove, context=temporalio.streams.StreamStoreCallContext()
            ),
            RemoveWatchesResponse,
        )

    async def _call(
        self,
        on_task: temporalio.bridge.streams.OnTask,
        operation: str,
        call: Callable[[], Awaitable[object]],
        response_type: type[google.protobuf.message.Message],
    ) -> bytes:
        with self._core_call(on_task, operation):
            response = await _call_method(
                self._store, operation, call, response_type, None
            )
        return response.SerializeToString()

    @contextlib.contextmanager
    def _core_call(
        self, on_task: temporalio.bridge.streams.OnTask, operation: str
    ) -> Iterator[None]:
        # Core gets the Python task before any Store work starts, so that it can
        # cancel the call.
        task = asyncio.current_task()
        assert task
        on_task(task)
        try:
            yield
        except StreamError as err:
            unavailable = StreamErrorReason.STREAM_ERROR_REASON_STORE_UNAVAILABLE
            if err.reason == unavailable and err.__cause__:
                # Core keeps only the text of the error, so log the traceback here.
                logger.warning(
                    "Stream Store failed the %s call", operation, exc_info=err.__cause__
                )
            raise
