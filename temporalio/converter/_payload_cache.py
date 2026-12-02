"""Payload caches."""

from __future__ import annotations

import threading
from abc import ABC, abstractmethod
from collections import OrderedDict

import temporalio.common
from temporalio.api.common.v1 import Payload


class PayloadCache(ABC):
    """Cache for payloads, looked up by string key. External storage is
    currently its only user.

    Implementations should not raise. The SDK treats a failed :py:meth:`get` as a
    miss and ignores a failed :py:meth:`set`.

    .. warning::
        This API is experimental.
    """

    @abstractmethod
    async def get(self, key: str) -> Payload | None:
        """Returns the payload stored under ``key``, or ``None`` on a miss."""
        raise NotImplementedError

    @abstractmethod
    async def set(self, key: str, payload: Payload) -> bool:
        """Stores ``payload`` under ``key`` and returns whether the cache accepted
        it.

        The SDK waits for this call to finish, so it should return quickly. The
        SDK passes a copy that it does not modify afterward, so an implementation
        may keep ``payload`` as is.
        """
        raise NotImplementedError


class InMemoryPayloadCache(PayloadCache):
    """In-memory payload cache that evicts the least recently used payloads.

    A payload's size is its serialized length. A payload larger than
    ``max_total_bytes`` is not cached. Each :py:meth:`get` returns a new copy. An
    instance may be shared across threads.

    .. warning::
        This API is experimental.
    """

    def __init__(
        self,
        *,
        max_total_bytes: int = 64 * 1024 * 1024,
        max_entries: int = 10_000,
    ) -> None:
        """Create an in-memory payload cache.

        Args:
            max_total_bytes: Maximum total serialized size in bytes of all cached
                payloads. Defaults to 64 MiB.
            max_entries: Maximum number of cached payloads. Defaults to 10,000.

        Raises:
            ValueError: A limit is negative or not an integer.
        """
        _validate_limit("max_total_bytes", max_total_bytes)
        _validate_limit("max_entries", max_entries)
        self._max_total_bytes = max_total_bytes
        self._max_entries = max_entries
        self._entries: OrderedDict[str, bytes] = OrderedDict()
        self._total_bytes = 0
        self._lock = threading.Lock()

    async def get(self, key: str) -> Payload | None:
        """Returns a copy of the payload stored under ``key``, or ``None`` on a
        miss.
        """
        with self._lock:
            serialized = self._entries.get(key)
            if serialized is None:
                return None
            self._entries.move_to_end(key)
        return Payload.FromString(serialized)

    async def set(self, key: str, payload: Payload) -> bool:
        """Stores a copy of ``payload`` under ``key``, evicting the least recently
        used payloads to make room. Returns ``False`` if the payload is larger than
        ``max_total_bytes`` or ``max_entries`` is zero.
        """
        serialized = payload.SerializeToString()
        if len(serialized) > self._max_total_bytes or self._max_entries == 0:
            return False
        with self._lock:
            existing = self._entries.pop(key, None)
            if existing is not None:
                self._total_bytes -= len(existing)
            while self._entries and (
                len(self._entries) >= self._max_entries
                or self._total_bytes + len(serialized) > self._max_total_bytes
            ):
                _, evicted = self._entries.popitem(last=False)
                self._total_bytes -= len(evicted)
            self._entries[key] = serialized
            self._total_bytes += len(serialized)
        return True


def _validate_limit(name: str, value: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(
            f"InMemoryPayloadCache {name} must be a non-negative integer, got {value!r}"
        )


class _MetricsPayloadCache(PayloadCache):  # pyright: ignore[reportUnusedClass]
    """Payload cache that records hit and rejection metrics for another cache."""

    def __init__(
        self,
        cache: PayloadCache,
        metric_meter: temporalio.common.MetricMeter,
        metric_prefix: str,
        attributes: temporalio.common.MetricAttributes,
    ) -> None:
        self._cache = cache
        self._metric_meter = metric_meter
        self._metric_prefix = metric_prefix
        self._attributes = attributes
        metric_meter = metric_meter.with_additional_attributes(attributes)
        self._hit = metric_meter.create_counter(
            f"{metric_prefix}payload_cache_lookup_hit",
            "Payload cache lookups that returned a payload",
        )
        self._hit_bytes = metric_meter.create_counter(
            f"{metric_prefix}payload_cache_lookup_hit_bytes",
            "Total payload bytes returned by cache lookups",
            "By",
        )
        self._rejection = metric_meter.create_counter(
            f"{metric_prefix}payload_cache_rejection",
            "Payloads the cache declined to store, tagged by reason",
        )

    async def get(self, key: str) -> Payload | None:
        payload = await self._cache.get(key)
        if payload is not None:
            self._hit.add(1)
            self._hit_bytes.add(payload.ByteSize())
        return payload

    async def set(self, key: str, payload: Payload) -> bool:
        try:
            accepted = await self._cache.set(key, payload)
        except Exception:
            self._rejection.add(1, {"reason": "error"})
            raise
        if not accepted:
            self._rejection.add(1, {"reason": "declined"})
        return accepted
