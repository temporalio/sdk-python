"""Tests of the buffered appender, with no server."""

import asyncio
import random
from typing import Any
from unittest.mock import patch

import pytest

import temporalio.api.enums.v1
import temporalio.nexus.system.stream_service
import temporalio.streams
from tests.helpers.streams import failure_note, run_with_virtual_clock


class _FakeStream:
    """Stream whose append takes time on the clock of the loop, and whose batch
    number ``fails_at`` fails, or has its write cancelled.
    """

    def __init__(
        self, write_time: float, fails_at: int | None = None, cancelled: bool = False
    ) -> None:
        self._write_time = write_time
        self._fails_at = fails_at
        self._cancelled = cancelled
        self.writing = asyncio.Event()
        """Set once the first append starts."""
        self.written: list[int] = []
        self.batches: list[tuple[float, float, tuple[int, ...]]] = []
        """The start time, the end time and the Records of each batch."""

    async def append(
        self, *records: int
    ) -> temporalio.nexus.system.stream_service.AppendRecordsResponse:
        loop = asyncio.get_running_loop()
        started = loop.time()
        self.writing.set()
        try:
            await asyncio.sleep(self._write_time)
            if len(self.batches) == self._fails_at:
                if self._cancelled:
                    raise asyncio.CancelledError()
                raise temporalio.streams.StreamError(
                    "The Store is down",
                    reason=temporalio.api.enums.v1.StreamErrorReason.STREAM_ERROR_REASON_STORE_UNAVAILABLE,
                )
            self.written.extend(records)
            offset = len(self.written).to_bytes(8, "big")
            return temporalio.nexus.system.stream_service.AppendRecordsResponse(
                first_offset=offset, last_offset=offset
            )
        finally:
            self.batches.append((started, loop.time(), records))


def test_records_that_arrive_during_a_write_form_the_next_batch() -> None:
    async def script() -> None:
        stream: Any = _FakeStream(2)
        appender = temporalio.streams.BufferedAppender[int](stream)
        appender.append(1)
        appender.append(2)
        await asyncio.sleep(1)
        appender.append(3)
        appender.append(4)
        await asyncio.sleep(5)
        assert stream.batches == [(0, 2, (1, 2)), (2, 4, (3, 4))]

    run_with_virtual_clock(script())


def test_a_flush_waits_for_the_write_of_earlier_appends() -> None:
    async def script() -> None:
        stream: Any = _FakeStream(2)
        appender = temporalio.streams.BufferedAppender[int](stream)
        appender.append(1)
        assert await appender.flush() == (1).to_bytes(8, "big")
        await asyncio.sleep(5)
        assert stream.batches == [(0, 2, (1,))]

    run_with_virtual_clock(script())


def test_full_batches_wait_for_the_previous_write() -> None:
    async def script() -> None:
        stream: Any = _FakeStream(2)
        appender = temporalio.streams.BufferedAppender[int](stream, max_batch_records=2)
        assert await appender.flush() is None
        appender.append(1, 2)
        await asyncio.sleep(1)
        appender.append(3, 4, 5)
        await asyncio.sleep(6)
        assert stream.batches == [(0, 2, (1, 2)), (2, 4, (3, 4)), (4, 6, (5,))]
        assert await appender.flush() == (5).to_bytes(8, "big")

    run_with_virtual_clock(script())


def test_cancelling_a_flush_preserves_the_write_and_buffer() -> None:
    async def script() -> None:
        stream: Any = _FakeStream(2)
        async with temporalio.streams.BufferedAppender[int](stream) as appender:
            appender.append(1)
            flushing = asyncio.create_task(appender.flush())
            await asyncio.sleep(1)
            appender.append(2)
            flushing.cancel()
            with pytest.raises(asyncio.CancelledError):
                await flushing
        assert stream.batches == [(0, 2, (1,)), (2, 4, (2,))]

    run_with_virtual_clock(script())


@pytest.mark.parametrize("cancelled", [False, True])
async def test_a_failed_batch_stops_later_writes(cancelled: bool) -> None:
    stream: Any = _FakeStream(0, fails_at=1, cancelled=cancelled)
    appender = temporalio.streams.BufferedAppender[int](stream, max_batch_records=2)
    appender.append(1, 2, 3, 4, 5)
    error = RuntimeError if cancelled else temporalio.streams.StreamError
    with pytest.raises(error) as first:
        await appender.flush()
    # Nobody cancelled this task, so the cancelled write doesn't cancel it.
    current = asyncio.current_task()
    assert current and not current.cancelling()
    assert stream.written == [1, 2]
    assert appender.unwritten == 3
    with pytest.raises(error) as raised:
        appender.append(6)
    with pytest.raises(error) as again:
        await appender.flush()
    assert first.value is raised.value is again.value


def test_a_flush_waits_only_for_the_records_appended_before_it() -> None:
    async def script() -> None:
        loop = asyncio.get_running_loop()
        stream: Any = _FakeStream(10)
        appender = temporalio.streams.BufferedAppender[int](stream)
        producing = True

        async def produce() -> int:
            value = 0
            while producing:
                appender.append(value)
                value += 1
                await asyncio.sleep(4)
            return value

        producer = asyncio.create_task(produce())
        await asyncio.sleep(25)
        started = loop.time()
        # The other task appends faster than the Store writes, so the buffer never
        # empties while this flush waits.
        async with asyncio.timeout(100):
            await appender.flush()
        assert loop.time() - started <= 20
        producing = False
        appended = await producer
        await appender.flush()
        assert stream.written == list(range(appended))

    run_with_virtual_clock(script())


def test_a_writer_cancelled_before_it_starts_stops_the_appender() -> None:
    async def script() -> None:
        stream: Any = _FakeStream(0)
        appender = temporalio.streams.BufferedAppender[int](stream)
        appender.append(1)
        # The loop of this script runs no other task.
        for task in asyncio.all_tasks():
            if task is not asyncio.current_task():
                task.cancel()
        with pytest.raises(RuntimeError):
            await appender.flush()
        assert appender.unwritten == 1
        assert stream.batches == []
        with pytest.raises(RuntimeError):
            appender.append(2)

    run_with_virtual_clock(script())


def test_an_append_as_the_writer_ends_gets_written() -> None:
    async def script() -> None:
        stream: Any = _FakeStream(10)
        appender = temporalio.streams.BufferedAppender[int](stream)
        appender.append(0)
        await stream.writing.wait()
        # This wakes in the loop turn where the write ends, after the writer.
        await asyncio.sleep(10)
        appender.append(1)
        async with asyncio.timeout(100):
            await appender.flush()
        assert stream.written == [0, 1]

    run_with_virtual_clock(script())


def test_async_with_raises_the_error_of_a_failed_batch() -> None:
    async def block() -> None:
        stream: Any = _FakeStream(0, fails_at=0)
        async with temporalio.streams.BufferedAppender[int](stream) as appender:
            appender.append(1)

    with pytest.raises(temporalio.streams.StreamError):
        run_with_virtual_clock(block())


def test_records_under_the_minimum_wait_for_more_or_a_flush() -> None:
    async def script() -> None:
        stream: Any = _FakeStream(1)
        appender = temporalio.streams.BufferedAppender[int](stream, min_batch_records=3)
        appender.append(1, 2)
        await asyncio.sleep(10)
        assert stream.batches == []
        appender.append(3)
        await asyncio.sleep(10)
        appender.append(4)
        await asyncio.sleep(10)
        assert await appender.flush() == (4).to_bytes(8, "big")
        assert [records for _, _, records in stream.batches] == [(1, 2, 3), (4,)]

    run_with_virtual_clock(script())


def test_a_flush_during_a_write_writes_the_rest_under_the_minimum() -> None:
    async def script() -> None:
        stream: Any = _FakeStream(2)
        appender = temporalio.streams.BufferedAppender[int](stream, min_batch_records=3)
        appender.append(1, 2, 3)
        await asyncio.sleep(1)
        appender.append(4)
        await asyncio.gather(appender.flush(), appender.flush())
        assert [records for _, _, records in stream.batches] == [(1, 2, 3), (4,)]
        appender.append(5)
        await asyncio.sleep(10)
        assert len(stream.batches) == 2

    run_with_virtual_clock(script())


def test_async_with_writes_the_records_under_the_minimum() -> None:
    async def script() -> None:
        stream: Any = _FakeStream(1)
        async with temporalio.streams.BufferedAppender[int](
            stream, min_batch_records=5
        ) as appender:
            appender.append(1, 2)
        assert [records for _, _, records in stream.batches] == [(1, 2)]

    run_with_virtual_clock(script())


def test_an_appender_refuses_bad_batch_limits() -> None:
    stream: Any = _FakeStream(0)
    for limits in (
        {"max_batch_records": 0},
        {"min_batch_records": 0},
        {"min_batch_records": 3, "max_batch_records": 2},
    ):
        with pytest.raises(ValueError):
            temporalio.streams.BufferedAppender[int](stream, **limits)


def test_workflow_code_appends_only_inside_async_with() -> None:
    async def script() -> None:
        stream: Any = _FakeStream(1)
        with patch("temporalio.workflow.in_workflow", return_value=True):
            appender = temporalio.streams.BufferedAppender[int](stream)
        with pytest.raises(RuntimeError, match="async with"):
            appender.append(1)
        async with appender:
            async with appender:
                appender.append(2)
            appender.append(3)
        with pytest.raises(RuntimeError, match="async with"):
            appender.append(4)
        assert stream.written == [2, 3]

    run_with_virtual_clock(script())


def test_workflow_code_cannot_append_during_the_exit_flush() -> None:
    async def script() -> None:
        stream: Any = _FakeStream(2)
        with patch("temporalio.workflow.in_workflow", return_value=True):
            appender = temporalio.streams.BufferedAppender[int](stream)

        async def append_during_exit() -> None:
            await asyncio.sleep(1)
            with pytest.raises(RuntimeError, match="async with"):
                appender.append(9)

        late = asyncio.create_task(append_during_exit())
        async with appender:
            appender.append(1)
        await late
        assert stream.written == [1]

    run_with_virtual_clock(script())


@pytest.mark.parametrize("in_workflow", [False, True])
def test_a_cancel_during_the_exit_flush_waits_only_in_workflow_code(
    in_workflow: bool,
) -> None:
    async def script() -> None:
        loop = asyncio.get_running_loop()
        stream: Any = _FakeStream(2)
        with patch("temporalio.workflow.in_workflow", return_value=in_workflow):
            appender = temporalio.streams.BufferedAppender[int](stream)

        async def block() -> None:
            async with appender:
                appender.append(1)

        exiting = asyncio.create_task(block())
        await asyncio.sleep(1)
        exiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await exiting
        assert loop.time() == (2 if in_workflow else 1)
        await appender.flush()
        assert stream.written == [1]

    run_with_virtual_clock(script())


def _use_eager_tasks(eager: bool) -> None:
    if not eager:
        return
    factory = getattr(asyncio, "eager_task_factory", None)
    if factory is None:
        pytest.skip("Eager task factories require Python 3.12")
    asyncio.get_running_loop().set_task_factory(factory)


@pytest.mark.parametrize("eager", [False, True])
def test_the_appends_before_the_caller_yields_share_one_batch(eager: bool) -> None:
    async def script() -> None:
        _use_eager_tasks(eager)
        stream: Any = _FakeStream(1)
        appender = temporalio.streams.BufferedAppender[int](stream)
        appender.append(1)
        appender.append(2, 3)
        await appender.flush()
        assert [records for _, _, records in stream.batches] == [(1, 2, 3)]

    run_with_virtual_clock(script())


@pytest.mark.parametrize("eager", [False, True])
def test_writes_never_overlap_and_keep_the_order_of_the_records(eager: bool) -> None:
    async def script(rng: random.Random) -> None:
        _use_eager_tasks(eager)
        stream: Any = _FakeStream(rng.randrange(1, 4))
        most = rng.choice([None, 1, 3])
        least = rng.choice([None, *range(1, (most or 4) + 1)])
        appender = temporalio.streams.BufferedAppender[int](
            stream, min_batch_records=least, max_batch_records=most
        )
        for value in range(30):
            appender.append(value)
            if rng.random() < 0.5:
                await asyncio.sleep(rng.randrange(4))
        await appender.flush()
        assert stream.written == list(range(30))
        for (_, end, _), (start, _, _) in zip(stream.batches, stream.batches[1:]):
            assert end <= start
        assert all(len(records) <= (most or 30) for _, _, records in stream.batches)
        # Only the flush at the end writes a batch under the minimum.
        assert all(
            len(records) >= (least or 1) for _, _, records in stream.batches[:-1]
        )

    for seed in range(50):
        with failure_note(f"seed {seed}"):
            run_with_virtual_clock(script(random.Random(seed)))


@pytest.mark.parametrize("cancelled", [False, True])
def test_async_with_keeps_the_error_of_its_block(cancelled: bool) -> None:
    async def block() -> None:
        stream: Any = _FakeStream(0.0, fails_at=0, cancelled=cancelled)
        async with temporalio.streams.BufferedAppender[int](stream) as appender:
            appender.append(1)
            raise KeyError("The block failed")

    with pytest.raises(KeyError):
        run_with_virtual_clock(block())
