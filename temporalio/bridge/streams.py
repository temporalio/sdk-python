"""Stream Store calls through SDK Core. (unstable)

Nothing in this module should be considered stable. The API may change.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

OnTask = Callable[[asyncio.Task[Any]], None]
"""Takes the asyncio task of a Store call, so that SDK Core can cancel the call. It
raises :py:class:`asyncio.CancelledError` if Core already dropped the call."""


class StoreCaller(Protocol):
    """What SDK Core calls to reach a Stream Store that is a Python object.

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


@dataclass
class WorkerStreams:
    """Python representation of the Rust struct for the Stream Stores of a worker."""

    limits: tuple[int, int, int] | None
    """The ``max_record_bytes``, the ``max_batch_bytes`` and the ``max_batch_records``
    of the Stream config, or ``None`` with no Stream config."""
    default_workflow_store_config: tuple[int, int, int, int] | None
    """The ``retry_initial_interval``, ``retry_max_interval`` and ``try_deadline`` in
    milliseconds, and the ``max_concurrent_requests``, of each Store with no Workflow
    Store config of its own, or ``None`` for Core's defaults."""
    workflow_store_configs: Sequence[tuple[str, tuple[int, int, int, int]]]
    """The Workflow Store configs of single Stores, by Store name, in the form of
    :py:attr:`default_workflow_store_config`."""
    stores: Sequence[tuple[str, StoreCaller]]
    """The caller of each Stream Store that Workflow code can use, by Store name."""
    read_time_millis: int | None
    """The Worker's ``stream_read_time`` in milliseconds, or ``None`` for Core's
    default."""
