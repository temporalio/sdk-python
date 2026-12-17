"""Tests for payload caching."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import Mock

import pytest

from temporalio.api.common.v1 import Payload, Payloads
from temporalio.client import Client
from temporalio.common import MetricMeter
from temporalio.converter import (
    DataConverter,
    ExternalStorage,
    InMemoryPayloadCache,
    PayloadCache,
    StorageDriverStoreContext,
    StorageDriverWorkflowInfo,
    WorkflowSerializationContext,
)
from temporalio.converter._extstore import _claim_cache_key
from temporalio.converter._payload_cache import _PayloadCacheWithMetrics
from temporalio.runtime import MetricBuffer, Runtime, TelemetryConfig
from temporalio.service import ServiceClient
from tests.test_extstore import InMemoryTestDriver, RecordingPayloadCodec

LARGE = "x" * 200
OTHER_LARGE = "y" * 200
NAMESPACE = "my-ns"


def _payload(data: bytes) -> Payload:
    return Payload(metadata={"encoding": b"binary/plain"}, data=data)


def _data_converter(
    driver: InMemoryTestDriver,
    cache: PayloadCache | None,
    namespace: str = NAMESPACE,
    **kwargs: Any,
) -> DataConverter:
    converter = DataConverter(
        external_storage=ExternalStorage(drivers=[driver], payload_size_threshold=50),
        **kwargs,
    )
    if cache is None:
        return converter
    return converter._with_payload_cache(
        cache, namespace, MetricMeter.noop, "temporal_", {}
    )


class FailingPayloadCache(PayloadCache):
    def __init__(self, error: BaseException) -> None:
        self._error = error

    async def get(self, key: str) -> Payload | None:
        raise self._error

    async def set(self, key: str, payload: Payload) -> bool:
        raise self._error


class ConcurrentLookupPayloadCache(PayloadCache):
    """Releases lookups only once ``expected_lookups`` are in progress at once.

    A lookup that waits longer than the timeout raises, which the SDK treats as
    a miss.
    """

    def __init__(self, inner: PayloadCache, expected_lookups: int) -> None:
        self._inner = inner
        self._expected_lookups = expected_lookups
        self._started_lookups = 0
        self._all_started = asyncio.Event()

    async def get(self, key: str) -> Payload | None:
        self._started_lookups += 1
        if self._started_lookups == self._expected_lookups:
            self._all_started.set()
        await asyncio.wait_for(self._all_started.wait(), timeout=1)
        return await self._inner.get(key)

    async def set(self, key: str, payload: Payload) -> bool:
        return await self._inner.set(key, payload)


class OneKeyFailingPayloadCache(PayloadCache):
    def __init__(self, inner: PayloadCache, failing_key: str) -> None:
        self._inner = inner
        self._failing_key = failing_key

    async def get(self, key: str) -> Payload | None:
        if key == self._failing_key:
            raise RuntimeError("cache broke")
        return await self._inner.get(key)

    async def set(self, key: str, payload: Payload) -> bool:
        return await self._inner.set(key, payload)


class ObjectKeepingPayloadCache(PayloadCache):
    def __init__(self) -> None:
        self.entries: dict[str, Payload] = {}

    async def get(self, key: str) -> Payload | None:
        return self.entries.get(key)

    async def set(self, key: str, payload: Payload) -> bool:
        self.entries[key] = payload
        return True


class DecliningPayloadCache(PayloadCache):
    async def get(self, key: str) -> Payload | None:
        return None

    async def set(self, key: str, payload: Payload) -> bool:
        return False


class TestInMemoryPayloadCache:
    async def test_miss_returns_none(self):
        assert await InMemoryPayloadCache().get("missing") is None

    async def test_get_returns_a_new_copy(self):
        cache = InMemoryPayloadCache()
        payload = _payload(b"original")
        assert await cache.set("k", payload)
        payload.data = b"changed after set"

        first = await cache.get("k")
        assert first == _payload(b"original")
        assert first is not None
        first.data = b"changed after get"
        assert await cache.get("k") == _payload(b"original")

    async def test_evicts_least_recently_used_by_entries(self):
        cache = InMemoryPayloadCache(max_entries=2)
        await cache.set("a", _payload(b"a"))
        await cache.set("b", _payload(b"b"))
        await cache.get("a")
        await cache.set("c", _payload(b"c"))

        assert await cache.get("a") is not None
        assert await cache.get("b") is None
        assert await cache.get("c") is not None

    async def test_evicts_least_recently_used_by_bytes(self):
        size = _payload(b"a" * 10).ByteSize()
        cache = InMemoryPayloadCache(max_total_bytes=size * 2)
        await cache.set("a", _payload(b"a" * 10))
        await cache.set("b", _payload(b"b" * 10))
        await cache.get("a")
        await cache.set("c", _payload(b"c" * 10))

        assert await cache.get("a") is not None
        assert await cache.get("b") is None
        assert await cache.get("c") is not None

    async def test_replacing_a_key_frees_its_bytes(self):
        size = _payload(b"a" * 10).ByteSize()
        cache = InMemoryPayloadCache(max_total_bytes=size * 2)
        await cache.set("a", _payload(b"a" * 10))
        await cache.set("b", _payload(b"b" * 10))
        await cache.set("b", _payload(b"B" * 10))

        assert await cache.get("a") == _payload(b"a" * 10)
        assert await cache.get("b") == _payload(b"B" * 10)

    async def test_declines_payload_larger_than_max_total_bytes(self):
        payload = _payload(b"x" * 10)
        cache = InMemoryPayloadCache(max_total_bytes=payload.ByteSize() - 1)
        await cache.set("small", _payload(b""))

        assert not await cache.set("large", payload)
        assert await cache.get("large") is None
        assert await cache.get("small") is not None

    async def test_declines_everything_when_max_entries_is_zero(self):
        cache = InMemoryPayloadCache(max_entries=0)
        assert not await cache.set("k", _payload(b"x"))
        assert await cache.get("k") is None

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"max_total_bytes": -1},
            {"max_entries": -1},
            {"max_total_bytes": 1.5},
            {"max_entries": True},
        ],
    )
    def test_rejects_invalid_limits(self, kwargs: dict[str, Any]):
        with pytest.raises(ValueError, match="non-negative integer"):
            InMemoryPayloadCache(**kwargs)


class TestClaimCacheKey:
    def test_builds_length_prefixed_key(self):
        assert (
            _claim_cache_key("my-ns", "aws-s3", {"key": "1", "bucket": "abc"})
            == "v0/temporal/extstore/5:my-ns6:aws-s36:bucket3:abc3:key1:1"
        )
        assert (
            _claim_cache_key("n", "d", {"k": "é"})
            == "v0/temporal/extstore/1:n1:d1:k2:é"
        )

    def test_orders_non_ascii_keys_by_utf8_bytes(self):
        assert (
            _claim_cache_key("n", "d", {"\U0001d11e": "b", "！": "a"})
            == "v0/temporal/extstore/1:n1:d3:！1:a4:\U0001d11e1:b"
        )


class TestExternalStorageWithCache:
    async def test_store_fills_cache_and_retrieve_skips_driver(self):
        driver = InMemoryTestDriver()
        converter = _data_converter(driver, InMemoryPayloadCache())

        encoded = await converter.encode([LARGE])
        assert await converter.decode(encoded, [str]) == [LARGE]

        assert driver._store_calls == 1
        assert driver._retrieve_calls == 0

    async def test_payload_cached_for_one_namespace_is_a_miss_for_another(self):
        driver = InMemoryTestDriver()
        cache = InMemoryPayloadCache()
        encoded = await _data_converter(driver, cache, namespace="ns-a").encode([LARGE])
        converter = _data_converter(driver, cache, namespace="ns-b")

        assert await converter.decode(encoded, [str]) == [LARGE]

        assert driver._retrieve_calls == 1

    async def test_miss_downloads_and_fills_cache(self):
        driver = InMemoryTestDriver()
        encoded = await _data_converter(driver, None).encode([LARGE])
        converter = _data_converter(driver, InMemoryPayloadCache())

        assert await converter.decode(encoded, [str]) == [LARGE]
        assert await converter.decode(encoded, [str]) == [LARGE]

        assert driver._retrieve_calls == 1

    async def test_partial_hit_downloads_only_misses(self):
        driver = InMemoryTestDriver()
        cached_reference = (await _data_converter(driver, None).encode([LARGE]))[0]
        cache = InMemoryPayloadCache()
        converter = _data_converter(driver, cache)
        await converter.decode([cached_reference], [str])
        uncached_reference = (
            await _data_converter(driver, None).encode([OTHER_LARGE])
        )[0]
        retrieved_claims: list[int] = []
        original_retrieve = driver.retrieve

        async def recording_retrieve(context: Any, claims: Any) -> list[Payload]:
            retrieved_claims.append(len(claims))
            return await original_retrieve(context, claims)

        driver.retrieve = recording_retrieve  # type: ignore[method-assign]

        decoded = await converter.decode(
            [cached_reference, uncached_reference], [str, str]
        )

        assert decoded == [LARGE, OTHER_LARGE]
        assert retrieved_claims == [1]

    async def test_caches_payload_as_the_driver_received_it(self):
        driver = InMemoryTestDriver()
        cache = InMemoryPayloadCache()
        converter = _data_converter(
            driver, cache, payload_codec=RecordingPayloadCodec("binary/test-encoded")
        )

        await converter.encode([LARGE])

        [(key, stored)] = driver._storage.items()
        cached = await cache.get(
            _claim_cache_key(NAMESPACE, driver.name(), {"key": key})
        )
        assert cached is not None
        assert cached.metadata["encoding"] == b"binary/test-encoded"
        assert cached == Payload.FromString(stored)

    async def test_payloads_rewritten_in_place_keep_original_in_cache(self):
        driver = InMemoryTestDriver()
        cache = InMemoryPayloadCache()
        external_storage = _data_converter(driver, cache).external_storage
        assert external_storage
        original = _payload(LARGE.encode())
        payloads = Payloads(payloads=[original])

        await external_storage._store_payloads(payloads)

        [key] = driver._storage
        assert payloads.payloads[0] != original
        assert (
            await cache.get(_claim_cache_key(NAMESPACE, driver.name(), {"key": key}))
            == original
        )

    async def test_lookups_run_concurrently(self):
        driver = InMemoryTestDriver()
        inner = InMemoryPayloadCache()
        values = [LARGE, OTHER_LARGE, "z" * 200]
        encoded = await _data_converter(driver, inner).encode(values)
        converter = _data_converter(
            driver, ConcurrentLookupPayloadCache(inner, expected_lookups=len(values))
        )

        assert await converter.decode(encoded, [str] * len(values)) == values
        assert driver._retrieve_calls == 0

    async def test_failed_lookup_is_a_miss_for_that_key_only(self):
        driver = InMemoryTestDriver()
        inner = InMemoryPayloadCache()
        values = [LARGE, OTHER_LARGE]
        encoded = await _data_converter(driver, inner).encode(values)
        failing_key = _claim_cache_key(NAMESPACE, driver.name(), {"key": "payload-0"})
        converter = _data_converter(
            driver, OneKeyFailingPayloadCache(inner, failing_key)
        )
        retrieved_claims: list[dict[str, str]] = []
        original_retrieve = driver.retrieve

        async def recording_retrieve(context: Any, claims: Any) -> list[Payload]:
            retrieved_claims.extend(dict(claim.claim_data) for claim in claims)
            return await original_retrieve(context, claims)

        driver.retrieve = recording_retrieve  # type: ignore[method-assign]

        assert await converter.decode(encoded, [str, str]) == values
        assert retrieved_claims == [{"key": "payload-0"}]

    async def test_cache_that_keeps_objects_holds_payload_not_reference(self):
        driver = InMemoryTestDriver()
        cache = ObjectKeepingPayloadCache()
        external_storage = _data_converter(driver, cache).external_storage
        assert external_storage
        original = _payload(LARGE.encode())
        expected = Payload()
        expected.CopyFrom(original)
        payloads = Payloads(payloads=[original])

        await external_storage._store_payloads(payloads)

        [key] = driver._storage
        assert payloads.payloads[0] != expected
        assert (
            cache.entries[_claim_cache_key(NAMESPACE, driver.name(), {"key": key})]
            == expected
        )

    async def test_failing_cache_never_fails_the_operation(self):
        driver = InMemoryTestDriver()
        converter = _data_converter(
            driver, FailingPayloadCache(RuntimeError("cache broke"))
        )

        encoded = await converter.encode([LARGE, OTHER_LARGE])
        assert await converter.decode(encoded, [str, str]) == [LARGE, OTHER_LARGE]
        assert await converter.decode(encoded[:1], [str]) == [LARGE]

        assert driver._retrieve_calls == 2

    async def test_cache_cancellation_is_not_swallowed(self):
        driver = InMemoryTestDriver()
        encoded = await _data_converter(driver, None).encode([LARGE])
        converter = _data_converter(
            driver, FailingPayloadCache(asyncio.CancelledError())
        )

        with pytest.raises(asyncio.CancelledError):
            await converter.decode(encoded, [str])

    async def test_cache_survives_context_copies(self):
        cache = InMemoryPayloadCache()
        converter = _data_converter(InMemoryTestDriver(), cache)

        copied = converter._with_contexts(
            WorkflowSerializationContext(namespace="ns", workflow_id="wf"),
            StorageDriverStoreContext(
                namespace="ns", target=StorageDriverWorkflowInfo(namespace="ns")
            ),
        )

        assert copied.external_storage
        assert copied.external_storage._payload_cache
        assert copied.external_storage._payload_cache._cache is cache
        assert copied.external_storage._store_context.namespace == "ns"

    async def test_binding_keeps_store_context_and_equality(self):
        converter = DataConverter(
            external_storage=ExternalStorage(drivers=[InMemoryTestDriver()])
        )._with_store_context(StorageDriverStoreContext(namespace="ns"))

        cache = InMemoryPayloadCache()
        bound = converter._with_payload_cache(
            cache, NAMESPACE, MetricMeter.noop, "temporal_", {}
        )

        assert bound == converter
        assert bound.payload_converter is converter.payload_converter
        assert bound.external_storage
        assert bound.external_storage._store_context.namespace == "ns"
        assert (
            bound._with_payload_cache(
                cache, NAMESPACE, MetricMeter.noop, "temporal_", {}
            )
            is bound
        )

    def test_binding_without_external_storage_is_a_no_op(self):
        converter = DataConverter()
        assert (
            converter._with_payload_cache(
                InMemoryPayloadCache(), NAMESPACE, MetricMeter.noop, "temporal_", {}
            )
            is converter
        )


class TestClientPayloadCache:
    def _client(
        self, data_converter: DataConverter | None = None, **kwargs: Any
    ) -> Client:
        service_client = Mock(spec=ServiceClient)
        service_client.config = Mock(identity="test-identity", runtime=None)
        return Client(
            service_client=service_client,
            data_converter=data_converter
            or DataConverter(
                external_storage=ExternalStorage(drivers=[InMemoryTestDriver()])
            ),
            **kwargs,
        )

    def test_defaults_to_no_cache(self):
        client = self._client()
        assert client.data_converter.external_storage
        assert client.data_converter.external_storage._payload_cache is None

    def test_binds_cache_into_data_converter(self):
        cache = InMemoryPayloadCache()
        client = self._client(payload_cache=cache)
        assert client.data_converter.external_storage
        bound_cache = client.data_converter.external_storage._payload_cache
        assert isinstance(bound_cache, _PayloadCacheWithMetrics)
        assert bound_cache._cache is cache
        assert bound_cache._attributes == {"namespace": "default"}
        assert client.config().get("payload_cache") is cache

    @pytest.mark.parametrize("cache", [None, InMemoryPayloadCache()])
    def test_config_data_converter_is_user_data_converter(
        self, cache: PayloadCache | None
    ):
        converter = DataConverter(
            external_storage=ExternalStorage(drivers=[InMemoryTestDriver()])
        )
        client = self._client(data_converter=converter, payload_cache=cache)

        assert client.config()["data_converter"] is converter
        assert client.config(active_config=True)["data_converter"] is converter

    def test_initial_config_round_trip_keeps_cache(self):
        cache = InMemoryPayloadCache()
        client = self._client(payload_cache=cache)

        rebuilt = Client(**client.config())

        assert rebuilt.data_converter.external_storage
        bound_cache = rebuilt.data_converter.external_storage._payload_cache
        assert isinstance(bound_cache, _PayloadCacheWithMetrics)
        assert bound_cache._cache is cache

    def test_config_round_trip_keeps_or_replaces_cache(self):
        cache = InMemoryPayloadCache()
        client = self._client(payload_cache=cache)

        same = Client(**client.config(active_config=True))
        assert same.data_converter.external_storage
        bound_cache = same.data_converter.external_storage._payload_cache
        assert isinstance(bound_cache, _PayloadCacheWithMetrics)
        assert bound_cache._cache is cache

        config = client.config(active_config=True)
        config["payload_cache"] = None
        off = Client(**config)
        assert off.data_converter.external_storage
        assert off.data_converter.external_storage._payload_cache is None

    def test_cache_metrics_follow_active_namespace(self):
        cache = InMemoryPayloadCache()
        client = self._client(payload_cache=cache)

        config = client.config(active_config=True)
        config["namespace"] = "other"
        other = Client(**config)

        assert other.data_converter.external_storage
        bound_cache = other.data_converter.external_storage._payload_cache
        assert isinstance(bound_cache, _PayloadCacheWithMetrics)
        assert bound_cache._cache is cache
        assert bound_cache._attributes == {"namespace": "other"}


class TestPayloadCacheMetrics:
    def _metrics(self) -> tuple[MetricBuffer, Runtime]:
        buffer = MetricBuffer(1000)
        return buffer, Runtime(telemetry=TelemetryConfig(metrics=buffer))

    def test_runtime_metric_prefix_defaults_to_temporal(self):
        _, runtime = self._metrics()
        assert runtime._metric_prefix == "temporal_"

    def test_runtime_metric_prefix_uses_configured_prefix(self):
        runtime = Runtime(
            telemetry=TelemetryConfig(
                metrics=MetricBuffer(1000), metric_prefix="custom_"
            )
        )
        assert runtime._metric_prefix == "custom_"

    async def test_records_hits_and_rejections(self):
        buffer, runtime = self._metrics()
        tags = {"namespace": "ns", "task_queue": "tq"}
        inner = InMemoryPayloadCache()
        payload = _payload(b"x" * 10)
        await inner.set("k", payload)

        await _PayloadCacheWithMetrics(
            inner, runtime.metric_meter, runtime._metric_prefix, tags
        ).get("k")
        await _PayloadCacheWithMetrics(
            inner, runtime.metric_meter, runtime._metric_prefix, tags
        ).get("missing")
        await _PayloadCacheWithMetrics(
            DecliningPayloadCache(), runtime.metric_meter, runtime._metric_prefix, tags
        ).set("k", payload)
        with pytest.raises(RuntimeError):
            await _PayloadCacheWithMetrics(
                FailingPayloadCache(RuntimeError("cache broke")),
                runtime.metric_meter,
                runtime._metric_prefix,
                tags,
            ).set("k", payload)

        updates = [
            (
                update.metric.name,
                update.metric.unit,
                update.value,
                {
                    name: value
                    for name, value in update.attributes.items()
                    if name != "service_name"
                },
            )
            for update in buffer.retrieve_updates()
        ]
        assert updates == [
            ("temporal_payload_cache_lookup_hit", None, 1, tags),
            ("temporal_payload_cache_lookup_hit_bytes", "By", payload.ByteSize(), tags),
            (
                "temporal_payload_cache_rejection",
                None,
                1,
                {**tags, "reason": "declined"},
            ),
            ("temporal_payload_cache_rejection", None, 1, {**tags, "reason": "error"}),
        ]
