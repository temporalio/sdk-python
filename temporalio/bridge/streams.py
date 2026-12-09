"""Stream Store calls through SDK Core. (unstable)

Nothing in this module should be considered stable. The API may change.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol


class StoreCaller(Protocol):
    """What SDK Core calls to reach a Stream Store that is a Python object."""

    async def call(
        self,
        operation: str,
        request: bytes,
        request_id: str | None,
        on_task: Callable[[asyncio.Task[Any]], None],
    ) -> bytes:
        """Call the Store for a Stream operation with its encoded request, and
        return its encoded response.

        ``request_id`` is the request id of a create or an append. A read or a
        describe writes nothing, so it gets ``None``.
        """
        ...


@dataclass
class WorkerStreams:
    """Python representation of the Rust struct for the Stream Stores of a worker."""

    limits: tuple[int, int, int] | None
    """The ``max_record_bytes``, the ``max_batch_bytes`` and the ``max_batch_records``
    of the Stream config, or ``None`` with no Stream config."""
    settings: tuple[int, int, int, int] | None
    """The ``retry_initial_interval``, ``retry_max_interval`` and ``try_deadline`` in
    milliseconds, and the ``max_concurrent_requests``, of each Store with no settings
    of its own, or ``None`` for Core's defaults."""
    store_settings: Sequence[tuple[str, tuple[int, int, int, int]]]
    """The settings of single Stores, by Store name, in the form of :py:attr:`settings`."""
    stores: Sequence[tuple[str, StoreCaller]]
    """The caller of each Stream Store that Workflow code can use, by Store name."""
