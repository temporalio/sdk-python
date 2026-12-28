"""Stream Store calls through SDK Core. (unstable)

Nothing in this module should be considered stable. The API may change.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

OnTask = Callable[[asyncio.Task[Any]], None]
"""Takes the asyncio task of a Store call, so that SDK Core can cancel the call. It
raises :py:class:`asyncio.CancelledError` if Core already dropped the call."""

SendWatch = Callable[[bytes], Awaitable[None]]
"""Gives one encoded ``DueWatch`` to SDK Core, and waits while Core has no room for it.
It raises :py:class:`asyncio.CancelledError` if Core dropped the call."""


class StoreCaller(Protocol):
    """Protocol of the object that SDK Core calls for a Python Stream Store.

    Each method takes the encoded request of the Store method with its name, and
    returns the encoded response. It gives ``on_task`` its task before any Store work
    starts.
    """

    async def create_stream(
        self, request: bytes, request_id: str, on_task: OnTask
    ) -> bytes:
        """Call the Store's ``create_stream``."""
        ...

    async def append_records(
        self, request: bytes, request_id: str, on_task: OnTask
    ) -> bytes:
        """Call the Store's ``append_records``."""
        ...

    async def read_records(self, request: bytes, on_task: OnTask) -> bytes:
        """Call the Store's ``read_records``."""
        ...

    async def describe_stream(self, request: bytes, on_task: OnTask) -> bytes:
        """Call the Store's ``describe_stream``."""
        ...

    async def due_watches(
        self, request: bytes, send: SendWatch, on_task: OnTask
    ) -> None:
        """Pass each watch of the Store's ``due_watches`` to ``send``.

        It has no response. It ends when the Store's iterator ends.
        """
        ...

    async def remove_watches(self, request: bytes, on_task: OnTask) -> bytes:
        """Call the Store's ``remove_watches``."""
        ...


@dataclass
class WorkerStreams:
    """Python representation of the Rust struct for the Stream Stores of a worker."""

    limits: tuple[int, int, int] | None
    """The ``max_record_bytes``, the ``max_batch_bytes`` and the ``max_batch_records``
    of the Stream config, or ``None`` with no Stream config."""
    default_workflow_store_config: tuple[int, int] | None
    """The ``outage_deadline`` in milliseconds and the ``max_pending_append_bytes`` of
    each Store that isn't in :py:attr:`workflow_store_configs`, or ``None`` for Core's
    defaults."""
    workflow_store_configs: Sequence[tuple[str, tuple[int, int]]]
    """The Workflow Store configs of single Stores, by Store name, in the form of
    :py:attr:`default_workflow_store_config`."""
    stores: Sequence[tuple[str, StoreCaller]]
    """The caller of each Stream Store that Workflow code can use, by Store name."""
