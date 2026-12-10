"""Helpers for the tests of Streams."""

import asyncio
import selectors
from collections.abc import Coroutine, Iterator
from contextlib import contextmanager
from typing import Any, TypeVar

_T = TypeVar("_T")


@contextmanager
def failure_note(note: str) -> Iterator[None]:
    """Add ``note`` to a failure in the block, such as the seed of a generated case."""
    try:
        yield
    except BaseException as err:
        err.add_note(note)
        raise


class _JumpingSelector(selectors.DefaultSelector):
    """Selector that moves the clock of its loop past a wait and doesn't wait."""

    def __init__(self, loop: "VirtualClockLoop") -> None:
        super().__init__()
        self._loop = loop

    def select(
        self, timeout: float | None = None
    ) -> list[tuple[selectors.SelectorKey, int]]:
        # With no timer, only another thread can wake the loop, so this waits for it.
        if timeout is None:
            return super().select(None)
        events = super().select(0)
        if not events:
            self._loop.now += max(timeout, 0)
        return events


class VirtualClockLoop(asyncio.SelectorEventLoop):
    """Event loop whose clock jumps to its next timer when no task can run.

    A test on it must not wait for another thread while a timer is pending, since
    the clock then jumps past the wait.
    """

    def __init__(self) -> None:
        self.now = 0.0
        super().__init__(_JumpingSelector(self))
        # asyncio runs a timer that is due within the resolution of the real clock, which is
        # about 16 ms on Windows. This clock is exact, so its timers run when they are due.
        self._clock_resolution = 1e-9

    def time(self) -> float:
        return self.now


def run_with_virtual_clock(main: Coroutine[Any, Any, _T]) -> _T:
    """Run ``main`` on a new :py:class:`VirtualClockLoop` and return its result."""
    with asyncio.Runner(loop_factory=VirtualClockLoop) as runner:
        return runner.run(main)
