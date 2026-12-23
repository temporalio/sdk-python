"""Stream Store that keeps its Streams in memory."""

from __future__ import annotations

import asyncio
import bisect
from dataclasses import dataclass, field
from datetime import timedelta

import google.protobuf.message

import temporalio.api.enums.v1
import temporalio.api.stream.v1
import temporalio.api.streamservice.v1
import temporalio.streams

_Attempt = tuple[int, ...]


@dataclass
class _Written:
    """The appends that one Workflow Task attempt wrote to a Stream. They are all the
    appends from ``first`` to ``highest``.
    """

    first: int
    """The first ``sequence`` that the attempt wrote."""

    highest: int
    """The highest ``sequence`` that the attempt wrote."""

    last_offset: bytes
    """The last offset of the batch with the highest ``sequence``."""


@dataclass
class _Writer:
    newest: _Attempt = ()
    """The latest attempt that wrote."""

    written: dict[_Attempt, _Written] = field(default_factory=dict)
    """What each attempt of a Workflow Producer wrote. It's empty for any other
    Producer."""


@dataclass
class _Stream:
    request_id: str
    """The request id of the create that made the Stream."""

    expires_at: float
    """Event loop time at which the Stream expires."""

    records: list[temporalio.api.stream.v1.StreamRecord] = field(default_factory=list)
    writers: dict[bytes, _Writer] = field(default_factory=dict)
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    """The next append that writes sets this event and puts a new one here, so
    that each wait ends at the first append after it starts."""

    @property
    def last_offset(self) -> bytes:
        return self.records[-1].offset if self.records else b""


class MemoryStreamStore(temporalio.streams.StreamStore):
    """Stream Store that keeps its Streams in the memory of this process.

    Use it for tests and local runs. It keeps asyncio objects of one event loop
    and isn't thread-safe, so share one instance only between clients and Workers
    on the same event loop.

    The Store has no batch limit of its own. The limits come from the caller's
    :py:class:`temporalio.streams.StreamConfig`. A read with no ``max_records`` or
    no ``max_bytes`` has no limit of that kind.

    An append writes before its first ``await``, so concurrent appends keep the
    order of their calls, and a call cancelled before it starts writes nothing. The
    Store has no outage and doesn't batch. It never sends a request again, so it
    keeps no request id of an append.

    .. warning::
        This API is experimental and subject to change.
    """

    def __init__(
        self,
        *,
        name: str = "memory",
        retention: timedelta | None = None,
        fence: bool = False,
    ) -> None:
        """Create a memory Store.

        Args:
            name: The Store name in a :py:class:`temporalio.streams.StreamConfig`.
            retention: How long a Stream lives after its create or its last append
                that wrote a batch. Defaults to 7 days. An append that the Store
                wrote before, or a create of an existing Stream, doesn't restart it.
            fence: Whether the Store fences. If true, an append fails with
                ``STREAM_ERROR_REASON_FENCED`` once a later attempt of its
                Producer has written to the Stream.
        """
        self._name = name
        self._retention = timedelta(days=7) if retention is None else retention
        self._fence = fence
        self._streams: dict[str, _Stream] = {}

    def name(self) -> str:
        """See base class."""
        return self._name

    async def create_stream(
        self,
        request: temporalio.api.streamservice.v1.CreateStreamRequest,
        *,
        request_id: str,
        context: temporalio.streams.StreamStoreCallContext,
    ) -> temporalio.api.streamservice.v1.CreateStreamResponse:
        """See base class."""
        stream_id = request.stream_id
        if stream_id not in self._streams:
            self._streams[stream_id] = _Stream(request_id, self._expiry())
            return temporalio.api.streamservice.v1.CreateStreamResponse(created=True)
        stream = self._stream(stream_id)
        # An empty request id identifies no create, so it never matches.
        if request_id and request_id == stream.request_id:
            return temporalio.api.streamservice.v1.CreateStreamResponse(created=True)
        use_existing = temporalio.api.enums.v1.StreamIdConflictPolicy.STREAM_ID_CONFLICT_POLICY_USE_EXISTING
        if request.id_conflict_policy == use_existing:
            return temporalio.api.streamservice.v1.CreateStreamResponse(created=False)
        raise temporalio.streams.StreamError(
            f"The Stream '{stream_id}' already exists",
            reason=temporalio.api.enums.v1.StreamErrorReason.STREAM_ERROR_REASON_ALREADY_EXISTS,
        )

    async def append_records(
        self,
        request: temporalio.api.streamservice.v1.AppendRecordsRequest,
        *,
        request_id: str,
        context: temporalio.streams.StreamStoreCallContext,
    ) -> temporalio.api.streamservice.v1.AppendRecordsResponse:
        """See base class."""
        stream = self._stream(request.stream_id)
        attempt, sequence = _attempt(request.producer), request.sequence
        writer = stream.writers.setdefault(_producer_key(request.producer), _Writer())
        if self._fence and attempt < writer.newest:
            raise _fenced(request.stream_id)
        written = writer.written.get(attempt)
        if written and sequence != written.highest + 1:
            if sequence < written.first or sequence > written.highest:
                raise temporalio.streams.StreamError(
                    f"The append has the sequence {sequence}, and its Workflow Task "
                    f"attempt wrote {written.first} to {written.highest} to the Stream "
                    f"'{request.stream_id}'",
                    reason=temporalio.api.enums.v1.StreamErrorReason.STREAM_ERROR_REASON_OUT_OF_SEQUENCE,
                )
            # The Store wrote this append before.
            return temporalio.api.streamservice.v1.AppendRecordsResponse(
                last_offset=written.last_offset if sequence == written.highest else b""
            )
        first = len(stream.records) + 1
        stream.records.extend(
            temporalio.api.stream.v1.StreamRecord(
                producer=request.producer,
                body=record.body,
                offset=(first + at).to_bytes(8, "big"),
            )
            for at, record in enumerate(request.records)
        )
        # Only a Workflow Producer has a `sequence`.
        if sequence:
            # A Store that fences refuses the earlier attempts, so it forgets them.
            if self._fence:
                writer.written.clear()
            writer.written[attempt] = _Written(
                written.first if written else sequence, sequence, stream.last_offset
            )
        writer.newest = max(writer.newest, attempt)
        stream.expires_at = self._expiry()
        self._notify(stream)
        return temporalio.api.streamservice.v1.AppendRecordsResponse(
            last_offset=stream.last_offset
        )

    async def read_records(
        self,
        request: temporalio.api.streamservice.v1.ReadRecordsRequest,
        *,
        context: temporalio.streams.StreamStoreCallContext,
    ) -> temporalio.api.streamservice.v1.ReadRecordsResponse:
        """See base class."""
        stream = self._stream(request.stream_id)
        if request.after_offset > stream.last_offset:
            raise temporalio.streams.StreamError(
                f"The after_offset of the read is past the newest offset of the "
                f"Stream '{request.stream_id}'",
                reason=temporalio.api.enums.v1.StreamErrorReason.STREAM_ERROR_REASON_OFFSET_TOO_HIGH,
            )
        start = bisect.bisect_right(
            stream.records, request.after_offset, key=lambda record: record.offset
        )
        wait = request.wait.ToTimedelta().total_seconds()
        until = self._now() + wait
        while start == len(stream.records) and self._now() < until:
            try:
                async with asyncio.timeout_at(min(until, stream.expires_at)):
                    await stream.changed.wait()
            except TimeoutError:
                pass
            self._stream(request.stream_id)
        page: list[temporalio.api.stream.v1.StreamRecord] = []
        page_bytes = 0
        for record in stream.records[start:]:
            if request.max_records and len(page) == request.max_records:
                break
            page_bytes += record.ByteSize()
            # The first Record is always in the page, so a read makes progress.
            if request.max_bytes and page and page_bytes > request.max_bytes:
                break
            page.append(record)
        return temporalio.api.streamservice.v1.ReadRecordsResponse(records=page)

    async def describe_stream(
        self,
        request: temporalio.api.streamservice.v1.DescribeStreamRequest,
        *,
        context: temporalio.streams.StreamStoreCallContext,
    ) -> temporalio.api.streamservice.v1.DescribeStreamResponse:
        """See base class."""
        stream = self._stream(request.stream_id)
        return temporalio.api.streamservice.v1.DescribeStreamResponse(
            last_offset=stream.last_offset
        )

    def _stream(self, stream_id: str) -> _Stream:
        stream = self._streams.get(stream_id)
        if stream is None:
            raise temporalio.streams.StreamError(
                f"The Stream '{stream_id}' doesn't exist",
                reason=temporalio.api.enums.v1.StreamErrorReason.STREAM_ERROR_REASON_NOT_FOUND,
            )
        if self._now() >= stream.expires_at:
            raise temporalio.streams.StreamError(
                f"The Stream '{stream_id}' expired",
                reason=temporalio.api.enums.v1.StreamErrorReason.STREAM_ERROR_REASON_EXPIRED,
            )
        return stream

    def _now(self) -> float:
        return asyncio.get_running_loop().time()

    def _expiry(self) -> float:
        return self._now() + self._retention.total_seconds()

    def _notify(self, stream: _Stream) -> None:
        stream.changed.set()
        stream.changed = asyncio.Event()


def _fenced(stream_id: str) -> temporalio.streams.StreamError:
    return temporalio.streams.StreamError(
        f"A later attempt of the Producer has written to the Stream '{stream_id}'",
        reason=temporalio.api.enums.v1.StreamErrorReason.STREAM_ERROR_REASON_FENCED,
    )


def _kind(
    producer: temporalio.api.stream.v1.Producer,
) -> google.protobuf.message.Message:
    name = producer.WhichOneof("kind")
    assert name, "The SDK refuses a Producer with no kind before a Store gets it"
    return getattr(producer, name)


def _producer_key(producer: temporalio.api.stream.v1.Producer) -> bytes:
    """Return a Producer's identity, which is its kind and ids without its attempt."""
    key = temporalio.api.stream.v1.Producer()
    key.CopyFrom(producer)
    kind = _kind(key)
    if "attempt" in kind.DESCRIPTOR.fields_by_name:
        kind.ClearField("attempt")
    return key.SerializeToString(deterministic=True)


def _attempt(producer: temporalio.api.stream.v1.Producer) -> _Attempt:
    """Return a value that orders the attempts of one Producer.

    Attempts compare by the Workflow Task first (started event id, attempt
    number, started time), then by the Activity attempt (scheduled time, attempt
    number). A field that the Producer kind doesn't have, or that is negative,
    counts as zero. So every client write has the same attempt.
    """
    attempt = getattr(_kind(producer), "attempt", None)
    task, scheduled, number = (
        temporalio.api.stream.v1.WorkflowTaskAttempt(),
        temporalio.api.stream.v1.ActivityAttempt(),
        0,
    )
    if isinstance(attempt, temporalio.api.stream.v1.WorkflowTaskAttempt):
        task = attempt
    elif isinstance(attempt, temporalio.api.stream.v1.LocalActivityAttempt):
        task, number = attempt.task, attempt.attempt
    elif isinstance(attempt, temporalio.api.stream.v1.ActivityAttempt):
        scheduled, number = attempt, attempt.attempt
    fields = (
        task.started_event_id,
        task.attempt,
        task.started_time.seconds,
        task.started_time.nanos,
        scheduled.attempt_scheduled_time.seconds,
        scheduled.attempt_scheduled_time.nanos,
        number,
    )
    return tuple(max(0, value) for value in fields)
