"""A helper that batches the appends of one Stream.

.. warning::
    This module is experimental and subject to change.
"""

from __future__ import annotations

import asyncio
import contextlib
from types import TracebackType
from typing import TYPE_CHECKING, Generic, TypeVar

from typing_extensions import Self

import temporalio.nexus.system.stream_service.client
import temporalio.workflow

if TYPE_CHECKING:
    # The Workflow Stream class is in a private module of the generated code. The
    # appender only calls its `append`, as on a client Stream.
    import temporalio.nexus.system.stream_service.workflow._resources.stream

BodyT = TypeVar("BodyT")


class BufferedAppender(Generic[BodyT]):
    """A buffer that writes the appends to one Stream in batches.

    Each Stream append is one Store call. Code that appends often, such as an
    Activity that streams model tokens, would wait on a call for each token.

    :py:meth:`append` returns immediately. On the next turn of the event loop, a
    writer task writes everything buffered so far, and it keeps writing batches
    until the buffer is empty. Records that arrive during a write go into the next
    batch. Writes run one at a time, so Records keep their order. So the appender
    makes fewer, larger calls only when the code appends faster than the Store
    writes. When the code appends slower than the Store writes, each append gets a
    call of its own.

    With ``min_batch_records``, the writer starts only once that many Records are
    buffered, and it stops when fewer remain. Only a :py:meth:`flush` writes a
    smaller batch, so readers see the Records under the minimum only after more
    appends or a flush.

    Use it in ``async with``, or await :py:meth:`flush` before the appending code
    ends. Otherwise the last write runs later and nobody gets its error. For an
    Activity, that write can even come after a write of the next attempt.

    The buffer has no limit. Code that appends faster than the Store accepts
    Records must await :py:meth:`flush` from time to time.

    After a batch fails, the appender writes nothing more, so readers see no gap.
    Later :py:meth:`append` and :py:meth:`flush` calls raise that batch's error,
    or :exc:`RuntimeError` if the write was cancelled.

    In Workflow code, the appender takes a Workflow Stream. Use it when several
    coroutines or handlers each append to one Stream in the same activation. Their
    Records go out as one append, so one command, one Store call and one entry in
    the Stream marker. Code that has all its Records at hand passes them to one
    append call instead. The writer takes the next batch when the result of the
    previous one arrives, and on replay Core delivers that result in the same
    activation, so the replay of an unchanged History forms the same batches. In
    the first run, the batches depend on when the Store answers, so a code change
    that moves an append can change the number of appends.

    In Workflow code, :py:meth:`append` works only inside ``async with``. The
    command that ends the Workflow drops the appends that haven't finished, with no
    error, so Records still in the buffer would be lost. A handler that appends
    opens its own ``async with`` on the shared appender, since the block of the
    run method may not have started yet, or may have ended. A cancel during the
    exit of a block still writes the buffered Records, then goes on. Records under
    ``min_batch_records`` stay in Workflow state until more arrive or the block
    ends.

    .. warning::
        This API is experimental and subject to change.
    """

    def __init__(
        self,
        stream: temporalio.nexus.system.stream_service.client.Stream[BodyT]
        | temporalio.nexus.system.stream_service.workflow._resources.stream.Stream[
            BodyT
        ],
        *,
        min_batch_records: int | None = None,
        max_batch_records: int | None = None,
    ) -> None:
        """Create an appender. It doesn't write anything before the first append.

        Args:
            stream: The Stream to append to, from a client or an Activity's client,
                or a Workflow Stream in Workflow code.
            min_batch_records: Minimum number of Records in one batch. The
                writer waits until that many Records are buffered, and only a
                :py:meth:`flush` writes fewer. With ``None`` it writes as soon as
                it can.
            max_batch_records: Maximum number of Records in one batch. With
                ``None`` it sets no maximum, and a batch over a ``StreamConfig``
                limit fails.

        Raises:
            ValueError: A limit is below 1, or ``min_batch_records`` is above
                ``max_batch_records``.
        """
        if min_batch_records is not None and min_batch_records < 1:
            raise ValueError("min_batch_records must be 1 or more")
        if max_batch_records is not None and max_batch_records < 1:
            raise ValueError("max_batch_records must be 1 or more")
        if (
            min_batch_records is not None
            and max_batch_records is not None
            and min_batch_records > max_batch_records
        ):
            raise ValueError("min_batch_records must not be above max_batch_records")
        self._stream = stream
        self._min_batch_records = min_batch_records
        self._max_batch_records = max_batch_records
        self._buffer: list[BodyT] = []
        self._writer: asyncio.Task[None] | None = None
        self._in_flight = 0
        self._appended = 0
        # A failed batch settles the Records buffered behind it too, so flush can't
        # wait forever.
        self._settled = 0
        self._progress: asyncio.Future[None] | None = None
        # The Records up to this count go out even in batches under the minimum.
        self._flush_target = 0
        self._error: Exception | None = None
        self._last_offset: bytes | None = None
        self._unwritten = 0
        self._in_workflow = temporalio.workflow.in_workflow()
        self._open_blocks = 0

    def append(self, *records: BodyT) -> None:
        """Buffer one Record for each value and return immediately.

        Raises:
            temporalio.streams.StreamError: A batch failed, so the appender
                takes no more Records.
            RuntimeError: A batch write was cancelled, or Workflow code called
                this outside ``async with``.
        """
        if self._in_workflow and not self._open_blocks:
            raise RuntimeError(
                "In Workflow code, append to a BufferedAppender only inside its "
                "`async with` block. The end of the Workflow drops unfinished "
                "appends, so buffered Records would be lost."
            )
        if self._error:
            raise self._error
        loop = asyncio.get_running_loop()
        self._buffer.extend(records)
        self._appended += len(records)
        if not self._writer and self._ready():
            self._start(loop)

    async def flush(self) -> bytes | None:
        """Write every Record appended before the call.

        Returns:
            The offset of the last written Record, or ``None`` if nothing was
            written.

        Raises:
            temporalio.streams.StreamError: A batch failed.
            RuntimeError: A batch write was cancelled.
        """
        target = self._appended
        self._flush_target = max(self._flush_target, target)
        if not self._writer and self._ready():
            self._start(asyncio.get_running_loop())
        while self._settled < target:
            if not self._progress:
                self._progress = asyncio.get_running_loop().create_future()
            # Callers share the future, so a cancel of this caller only ends its own
            # wait.
            await asyncio.shield(self._progress)
        if self._error:
            raise self._error
        return self._last_offset

    @property
    def unwritten(self) -> int:
        """Number of Records in the failed batch and in the buffer behind it.

        The appender wrote none of the buffer. The Store may still have the failed
        batch, if only its answer got lost.
        """
        return self._unwritten

    async def __aenter__(self) -> Self:
        """Use the appender in ``async with``."""
        self._open_blocks += 1
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Write the buffered Records. If the block raised, its error wins."""
        # Closed before the flush, so that in Workflow code an append during the
        # flush raises rather than buffering a Record that no flush waits for.
        self._open_blocks -= 1
        try:
            await self.flush()
        except asyncio.CancelledError:
            if not self._in_workflow:
                raise
            # A cancelled Workflow would drop the unfinished writes when it ends, so
            # the buffered Records are written first. The cancel wins over their error.
            with contextlib.suppress(Exception):
                await self.flush()
            raise
        except Exception:
            if exc is None:
                raise

    def _ready(self) -> bool:
        return bool(self._buffer) and (
            not self._min_batch_records
            or len(self._buffer) >= self._min_batch_records
            or self._settled < self._flush_target
        )

    def _start(self, loop: asyncio.AbstractEventLoop) -> None:
        self._writer = loop.create_task(self._write(), name="BufferedAppender writer")
        self._writer.add_done_callback(self._on_writer_done)

    async def _write(self) -> None:
        # The Records that the caller appends before it yields join the first batch,
        # even when an eager task factory starts this task in `append`.
        await asyncio.sleep(0)
        while self._ready():
            batch = self._buffer[: self._max_batch_records]
            del self._buffer[: len(batch)]
            self._in_flight = len(batch)
            response = await self._stream.append(*batch)
            self._in_flight = 0
            self._last_offset = response.last_offset
            self._settle(len(batch))
        # Done callbacks run a turn later, so an append before then starts a new
        # writer.
        self._writer = None

    def _on_writer_done(self, writer: asyncio.Task[None]) -> None:
        # A callback, not a `finally`, so that a writer cancelled before its first
        # step also settles its Records.
        if self._writer is writer:
            self._writer = None
        if writer.cancelled():
            # Nobody cancelled the callers, so they get a `RuntimeError` rather than
            # a `CancelledError`.
            error: BaseException | None = RuntimeError(
                "The write of a batch was cancelled, so the appender takes no more "
                "Records."
            )
        else:
            error = writer.exception()
        if error is None:
            return
        self._error = (
            error
            if isinstance(error, Exception)
            else RuntimeError(f"The write of a batch failed with {error!r}")
        )
        # Drop the buffer too, because a later batch would leave a gap where this one
        # failed.
        self._unwritten = self._in_flight + len(self._buffer)
        self._settle(self._unwritten)
        self._in_flight = 0
        self._buffer.clear()

    def _settle(self, count: int) -> None:
        self._settled += count
        if self._progress:
            self._progress.set_result(None)
            self._progress = None
