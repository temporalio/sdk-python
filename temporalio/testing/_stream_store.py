"""Stream Store that keeps its Streams in memory."""

from __future__ import annotations

import asyncio
import bisect
import math
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import timedelta
from typing import NamedTuple

import google.protobuf.message

import temporalio.api.enums.v1
import temporalio.api.stream.v1
import temporalio.api.streamservice.v1
import temporalio.streams

_Attempt = tuple[int, ...]


@dataclass
class _Written:
    """The Records that one Workflow Task attempt wrote to a Stream. Their positions go
    from ``first`` to ``last``, with none missing.
    """

    first: int
    last: int
    last_offset: bytes
    """The offset of the Record at ``last``."""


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

    @property
    def last_offset(self) -> bytes:
        return self.records[-1].offset if self.records else b""


class _Watch(NamedTuple):
    """The values that identify a watch."""

    notifier: str
    id: str
    stream_id: str
    after_offset: bytes


class MemoryStreamStore(temporalio.streams.StreamStore):
    """Stream Store that keeps its Streams in the memory of this process.

    Use it for tests and local runs. It keeps asyncio objects of one event loop
    and isn't thread-safe, so share one instance only between clients and Workers
    on the same event loop.

    The Store has no batch limit of its own. The limits come from the caller's
    :py:class:`temporalio.streams.StreamConfig`. A read with no ``max_records`` or
    no ``max_bytes`` has no limit of that kind.

    An append writes its Records before its first ``await``, so concurrent appends keep
    their call order. A call that is cancelled before it starts writes nothing. The
    Store doesn't batch calls and has no outages. It doesn't retry a request either, so
    it doesn't keep the request id of an append.

    The Store has watches, so Workflow code can read its Streams. If several watches are
    due, the Streams don't take turns.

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
                that wrote a Record. Defaults to 7 days. An append that the Store
                wrote before, or a create of an existing Stream, doesn't restart it.
            fence: Whether the Store fences. If true, an append fails with
                ``STREAM_ERROR_REASON_FENCED`` once a later attempt of its
                Producer has written to the Stream.
        """
        self._name = name
        self._retention = timedelta(days=7) if retention is None else retention
        self._fence = fence
        self._streams: dict[str, _Stream] = {}
        self._watches: dict[_Watch, float] = {}
        """Last delivery time for each watch on the event loop clock.
        Negative infinity means the watch hasn't been sent."""
        self._changed = asyncio.Event()
        """Event that wakes the waiting reads and watch iterators when an append writes
        Records. The append also replaces the event, so a new wait lasts until the next
        write."""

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
        last = sequence + len(request.records) - 1
        repeated = 0
        if written:
            if sequence < written.first or sequence > written.last + 1:
                raise temporalio.streams.StreamError(
                    f"The append has the Records {sequence} to {last} of its Workflow "
                    f"Task attempt, and the Store wrote {written.first} to "
                    f"{written.last} to the Stream '{request.stream_id}'",
                    reason=temporalio.api.enums.v1.StreamErrorReason.STREAM_ERROR_REASON_OUT_OF_SEQUENCE,
                )
            if last <= written.last:
                return temporalio.api.streamservice.v1.AppendRecordsResponse(
                    last_offset=written.last_offset if last == written.last else b""
                )
            # A replay can send written Records and new ones in one batch.
            repeated = written.last + 1 - sequence
        first = len(stream.records) + 1
        stream.records.extend(
            temporalio.api.stream.v1.StreamRecord(
                producer=request.producer,
                body=record.body,
                offset=(first + at).to_bytes(8, "big"),
            )
            for at, record in enumerate(request.records[repeated:])
        )
        # Only a Workflow Producer has a `sequence`.
        if sequence:
            writer.written[attempt] = _Written(
                written.first if written else sequence, last, stream.last_offset
            )
        writer.newest = max(writer.newest, attempt)
        stream.expires_at = self._expiry()
        self._changed.set()
        self._changed = asyncio.Event()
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
        # Avoid an `await` between checking for Records and registering the
        # watch. An intervening append could leave the reader waiting.
        if request.HasField("watch") and start == len(stream.records):
            watch = _Watch(
                request.watch.notifier,
                request.watch.id,
                request.stream_id,
                request.after_offset,
            )
            self._watches.setdefault(watch, -math.inf)
            return temporalio.api.streamservice.v1.ReadRecordsResponse(watched=True)
        wait = request.wait.ToTimedelta().total_seconds()
        until = self._now() + wait
        while start == len(stream.records) and self._now() < until:
            try:
                async with asyncio.timeout_at(min(until, stream.expires_at)):
                    await self._changed.wait()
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

    async def due_watches(
        self,
        request: temporalio.api.streamservice.v1.DueWatchesRequest,
        *,
        context: temporalio.streams.StreamStoreCallContext,
    ) -> AsyncIterator[temporalio.api.streamservice.v1.DueWatch]:
        """See base class."""
        redeliver_after = 10.0
        if request.HasField("redeliver_after"):
            redeliver_after = request.redeliver_after.ToTimedelta().total_seconds()
        while True:
            # Another iterator may deliver a watch while this one waits.
            # Recheck delivery times before choosing the next watch.
            due = [
                (sent_at + redeliver_after, watch)
                for watch, sent_at in self._watches.items()
                if watch.notifier == request.notifier
                and self._streams[watch.stream_id].last_offset > watch.after_offset
            ]
            first = min(due, key=lambda at: at[0], default=None)
            if first and first[0] <= self._now():
                watch = first[1]
                self._watches[watch] = self._now()
                yield temporalio.api.streamservice.v1.DueWatch(
                    id=watch.id,
                    stream_id=watch.stream_id,
                    after_offset=watch.after_offset,
                )
                continue
            try:
                async with asyncio.timeout_at(first[0] if first else None):
                    await self._changed.wait()
            except TimeoutError:
                pass

    async def remove_watches(
        self,
        request: temporalio.api.streamservice.v1.RemoveWatchesRequest,
        *,
        context: temporalio.streams.StreamStoreCallContext,
    ) -> temporalio.api.streamservice.v1.RemoveWatchesResponse:
        """See base class."""
        for due in request.watches:
            watch = _Watch(request.notifier, due.id, due.stream_id, due.after_offset)
            self._watches.pop(watch, None)
        return temporalio.api.streamservice.v1.RemoveWatchesResponse()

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
