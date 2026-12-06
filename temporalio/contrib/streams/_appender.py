"""A helper that batches the appends of one Stream.

.. warning::
    This module is experimental and subject to change.
"""

from __future__ import annotations

import asyncio
from types import TracebackType
from typing import Generic, TypeVar

from typing_extensions import Self

import temporalio.nexus.system.stream_service.client
import temporalio.workflow

BodyT = TypeVar("BodyT")


class BufferedAppender(Generic[BodyT]):
    """A buffer that writes the appends to one Stream in batches.

    Each Stream append is one Store call. Code that appends often, such as an
    Activity that streams model tokens, would wait on a call for each token. The
    appender turns those appends into fewer, larger calls.

    :py:meth:`append` returns immediately and does no I/O. When no write is
    running, the appender starts one on the next turn of the event loop with
    everything buffered so far. Records that arrive during a write go into the
    next batch. Writes run one at a time, so Records keep their order.

    Use it in ``async with``, or await :py:meth:`flush` before the appending code
    ends. Otherwise the last write runs later and nobody gets its error. For an
    Activity, that write can even come after a write of the next attempt.

    The buffer has no limit. Code that appends faster than the Store accepts
    Records must await :py:meth:`flush` from time to time.

    After a batch fails, the appender writes nothing more, so readers see no gap.
    Later :py:meth:`append` and :py:meth:`flush` calls raise that batch's error,
    or :exc:`RuntimeError` if the write was cancelled.

    The appender is for client and Activity code. Workflow code passes all its
    Records to one append call instead.

    .. warning::
        This API is experimental and subject to change.
    """

    def __init__(
        self,
        stream: temporalio.nexus.system.stream_service.client.Stream[BodyT],
        *,
        max_batch_records: int | None = None,
    ) -> None:
        """Create an appender. It writes nothing before the first append.

        Args:
            stream: The Stream to append to, from a client or an Activity's client.
            max_batch_records: Maximum number of Records in one batch. The
                appender writes a buffer that reaches it immediately. With
                ``None`` it sets no maximum, and a batch over a ``StreamConfig``
                limit fails.

        Raises:
            RuntimeError: The caller is in Workflow code.
            ValueError: ``max_batch_records`` is below 1.
        """
        if temporalio.workflow.in_workflow():
            raise RuntimeError(
                "BufferedAppender is for client and Activity code. In Workflow code, "
                "pass the Records to one append call."
            )
        if max_batch_records is not None and max_batch_records < 1:
            raise ValueError("max_batch_records must be 1 or more")
        self._stream = stream
        self._max_batch_records = max_batch_records
        self._buffer: list[BodyT] = []
        self._scheduled: asyncio.Handle | None = None
        self._writing: asyncio.Task[None] | None = None
        self._appended = 0
        # A failed batch settles the Records buffered behind it too, so flush can't
        # wait forever.
        self._settled = 0
        self._error: Exception | None = None
        self._last_offset: bytes | None = None
        self._unwritten = 0

    def append(self, *records: BodyT) -> None:
        """Buffer one Record for each value and return immediately.

        Raises:
            temporalio.exceptions.StreamError: A batch failed, so the appender
                takes no more Records.
            RuntimeError: A batch write was cancelled.
        """
        if self._error:
            raise self._error
        self._buffer.extend(records)
        self._appended += len(records)
        self._schedule()

    async def flush(self) -> bytes | None:
        """Write every Record appended before the call.

        Returns:
            The offset of the last written Record, or ``None`` if nothing was
            written.

        Raises:
            temporalio.exceptions.StreamError: A batch failed.
            RuntimeError: A batch write was cancelled before the call.
        """
        target = self._appended
        while self._settled < target:
            if not self._writing:
                self._start()
            assert self._writing
            # A cancelled write would stop the appender for every caller, so a cancel
            # of this caller only ends its own wait.
            await asyncio.shield(self._writing)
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
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Write the buffered Records. If the block raised, its error wins."""
        try:
            await self.flush()
        except asyncio.CancelledError:
            if exc is None or self._error is None:
                raise
        except Exception:
            if exc is None:
                raise

    def _schedule(self) -> None:
        if self._writing or not self._buffer:
            return
        if self._max_batch_records and len(self._buffer) >= self._max_batch_records:
            self._start()
        elif not self._scheduled:
            # The Records that the caller appends before it yields join this batch.
            self._scheduled = asyncio.get_running_loop().call_soon(self._start)

    def _start(self) -> None:
        if self._scheduled:
            self._scheduled.cancel()
            self._scheduled = None
        batch = self._buffer[: self._max_batch_records]
        del self._buffer[: self._max_batch_records]
        self._writing = asyncio.get_running_loop().create_task(self._write(batch))

    async def _write(self, batch: list[BodyT]) -> None:
        try:
            # With an eager task factory, the Store call would start inside append,
            # which must return without I/O.
            await asyncio.sleep(0)
            response = await self._stream.append(*batch)
            self._last_offset = response.last_offset
        except BaseException as err:
            # Drop the buffer too, because a later batch would leave a gap where
            # this one failed.
            self._unwritten = len(batch) + len(self._buffer)
            self._settled += len(self._buffer)
            self._buffer.clear()
            if isinstance(err, Exception):
                self._error = err
            else:
                # Nobody cancelled a later caller, so it gets a `RuntimeError` rather
                # than a `CancelledError`.
                self._error = RuntimeError(
                    "The write of a batch was cancelled, so the appender takes no "
                    "more Records."
                )
                raise
        finally:
            self._settled += len(batch)
            self._writing = None
            self._schedule()
