"""Tests for external storage functionality."""

import asyncio
from collections.abc import Sequence
from datetime import timedelta

import pytest

import temporalio.converter._extstore
from temporalio.api.common.v1 import Payload
from temporalio.api.failure.v1 import Failure
from temporalio.api.sdk.v1.external_storage_pb2 import ExternalStorageReference
from temporalio.converter import (
    DataConverter,
    ExternalStorage,
    ExternalStorageConcurrency,
    JSONPlainPayloadConverter,
    PayloadCodec,
    StorageDriver,
    StorageDriverClaim,
    StorageDriverRetrieveContext,
    StorageDriverSelectContext,
    StorageDriverStoreContext,
    StorageDriverWorkflowInfo,
)
from temporalio.converter._extstore import (
    _REFERENCE_ENCODING,
    StorageOperationMetrics,
    _StorageReference,
    message_scope,
    new_driver_operation_semaphore,
)
from temporalio.converter._payload_converter import JSONProtoPayloadConverter
from temporalio.exceptions import ApplicationError

_legacy_ref_converter = JSONPlainPayloadConverter(encoding=_REFERENCE_ENCODING.decode())


def _make_legacy_payload(
    driver_name: str, claim_data: dict[str, str], size_bytes: int
) -> Payload:
    """Build a reference payload in the legacy ``json/external-storage-reference`` format."""
    ref = _StorageReference(
        driver_name=driver_name,
        driver_claim=StorageDriverClaim(claim_data=claim_data),
    )
    payload = _legacy_ref_converter.to_payload(ref)
    assert payload is not None
    payload.external_payloads.add().size_bytes = size_bytes
    return payload


class InMemoryTestDriver(StorageDriver):
    """In-memory storage driver for testing."""

    def __init__(
        self,
        driver_name: str = "test-driver",
    ):
        self._driver_name = driver_name
        self._storage: dict[str, bytes] = {}
        self._store_calls = 0
        self._retrieve_calls = 0
        self._store_contexts: list[StorageDriverStoreContext] = []

    def name(self) -> str:
        return self._driver_name

    async def store(
        self,
        context: StorageDriverStoreContext,
        payloads: Sequence[Payload],
    ) -> list[StorageDriverClaim]:
        self._store_calls += 1
        self._store_contexts.append(context)
        start_index = len(self._storage)

        entries = [
            (f"payload-{start_index + i}", payload.SerializeToString())
            for i, payload in enumerate(payloads)
        ]
        self._storage.update(entries)

        # Small delay to ensure measurable duration even on low-resolution timers.
        await asyncio.sleep(0.02)

        return [StorageDriverClaim(claim_data={"key": key}) for key, _ in entries]

    async def retrieve(
        self,
        context: StorageDriverRetrieveContext,
        claims: Sequence[StorageDriverClaim],
    ) -> list[Payload]:
        self._retrieve_calls += 1

        def parse_claim(
            claim: StorageDriverClaim,
        ) -> Payload:
            key = claim.claim_data["key"]
            if key not in self._storage:
                raise ApplicationError(
                    f"Payload not found for key '{key}'", non_retryable=True
                )
            payload = Payload()
            payload.ParseFromString(self._storage[key])
            return payload

        # Small delay to ensure measurable duration even on low-resolution timers.
        await asyncio.sleep(0.02)

        return [parse_claim(claim) for claim in claims]


class TestDataConverterExternalStorage:
    """Tests for DataConverter with external storage."""

    async def test_extstore_encode_decode(self):
        """Test that large payloads are stored externally."""
        driver = InMemoryTestDriver()

        # Configure with 100-byte threshold
        converter = DataConverter(
            external_storage=ExternalStorage(
                drivers=[driver],
                payload_size_threshold=100,
            )
        )

        # Small value should not be externalized
        small_value = "small"
        encoded_small = await converter.encode([small_value])
        assert len(encoded_small) == 1
        assert not encoded_small[0].external_payloads  # Not externalized
        assert driver._store_calls == 0

        # Large value should be externalized
        large_value = "x" * 200
        encoded_large = await converter.encode([large_value])
        assert len(encoded_large) == 1
        assert len(encoded_large[0].external_payloads) > 0  # Externalized
        assert driver._store_calls == 1

        # Decode large value
        decoded = await converter.decode(encoded_large, [str])
        assert len(decoded) == 1
        assert decoded[0] == large_value
        assert driver._retrieve_calls == 1

    async def test_extstore_reference_structure(self):
        """Externalized payloads are written as ExternalStorageReference proto (json/protobuf encoding)."""
        converter = DataConverter(
            external_storage=ExternalStorage(
                drivers=[InMemoryTestDriver("test-driver")],
                payload_size_threshold=50,
            )
        )

        large_value = "x" * 100
        encoded = await converter.encode([large_value])

        reference_payload = encoded[0]
        assert len(reference_payload.external_payloads) > 0
        assert reference_payload.metadata.get("encoding") == b"json/protobuf"

        reference = JSONProtoPayloadConverter().from_payload(
            reference_payload, ExternalStorageReference
        )
        assert isinstance(reference, ExternalStorageReference)
        assert reference.driver_name == "test-driver"
        assert "key" in reference.claim_data

    async def test_extstore_composite_conditional(self):
        """Test using multiple drivers based on size."""
        hot_driver = InMemoryTestDriver("hot-storage")
        cold_driver = InMemoryTestDriver("cold-storage")

        options = ExternalStorage(
            drivers=[hot_driver, cold_driver],
            driver_selector=lambda context, payload: (
                hot_driver if payload.ByteSize() < 500 else cold_driver
            ),
            payload_size_threshold=100,
        )
        converter = DataConverter(external_storage=options)

        # Small payload (not externalized)
        small = "x" * 50
        encoded_small = await converter.encode([small])
        assert not encoded_small[0].external_payloads
        assert hot_driver._store_calls == 0
        assert cold_driver._store_calls == 0

        # Medium payload (hot storage)
        medium = "x" * 200
        encoded_medium = await converter.encode([medium])
        assert len(encoded_medium[0].external_payloads) > 0
        assert hot_driver._store_calls == 1
        assert cold_driver._store_calls == 0

        # Large payload (cold storage)
        large = "x" * 2000
        encoded_large = await converter.encode([large])
        assert len(encoded_large[0].external_payloads) > 0
        assert hot_driver._store_calls == 1  # Unchanged
        assert cold_driver._store_calls == 1

        # Verify retrieval from correct drivers
        decoded_medium = await converter.decode(encoded_medium, [str])
        assert decoded_medium[0] == medium
        assert hot_driver._retrieve_calls == 1

        decoded_large = await converter.decode(encoded_large, [str])
        assert decoded_large[0] == large
        assert cold_driver._retrieve_calls == 1


class TestDriverError:
    """Tests for ValueError raised when a driver violates its contract."""

    async def test_encode_wrong_claim_count_raises_runtime_error(self):
        """store() returning fewer claims than payloads must raise ValueError."""

        class _NoClaimsDriver(InMemoryTestDriver):
            async def store(
                self, context: StorageDriverStoreContext, payloads: Sequence[Payload]
            ) -> list[StorageDriverClaim]:
                return []

        driver = _NoClaimsDriver()
        converter = DataConverter(
            external_storage=ExternalStorage(
                drivers=[driver],
                payload_size_threshold=10,
            )
        )
        with pytest.raises(
            ValueError,
            match=f"Driver '{driver.name()}' returned 0 claims, expected 1",
        ):
            await converter.encode(["x" * 200])

    async def test_decode_wrong_payload_count_raises_runtime_error(self):
        """retrieve() returning fewer payloads than claims must raise ValueError."""
        good_converter = DataConverter(
            external_storage=ExternalStorage(
                drivers=[InMemoryTestDriver()],
                payload_size_threshold=10,
            )
        )
        encoded = await good_converter.encode(["x" * 200])

        class _NoPayloadsDriver(InMemoryTestDriver):
            async def retrieve(
                self,
                context: StorageDriverRetrieveContext,
                claims: Sequence[StorageDriverClaim],
            ) -> list[Payload]:
                return []

        driver = _NoPayloadsDriver()
        bad_converter = DataConverter(
            external_storage=ExternalStorage(
                drivers=[driver],
                payload_size_threshold=10,
            )
        )
        with pytest.raises(
            ValueError,
            match=f"Driver '{driver.name()}' returned 0 payloads, expected 1",
        ):
            await bad_converter.decode(encoded, [str])

    async def test_store_cancels_in_flight_driver_on_error(self):
        """When one driver raises during concurrent store, other in-flight drivers are cancelled."""
        store_cancelled = asyncio.Event()

        class _SleepingStoreDriver(InMemoryTestDriver):
            def __init__(self):
                super().__init__("sleeping")

            async def store(
                self,
                context: StorageDriverStoreContext,
                payloads: Sequence[Payload],
            ) -> list[StorageDriverClaim]:
                try:
                    await asyncio.sleep(float("inf"))
                except asyncio.CancelledError:
                    store_cancelled.set()
                    raise
                return []  # unreachable

        class _FailingStoreDriver(InMemoryTestDriver):
            def __init__(self):
                super().__init__("failing")

            async def store(
                self,
                context: StorageDriverStoreContext,
                payloads: Sequence[Payload],
            ) -> list[StorageDriverClaim]:
                raise ValueError(
                    "failed to store payloads because remote service is unavailable"
                )

        drivers = [_SleepingStoreDriver(), _FailingStoreDriver()]
        drivers_iter = iter(drivers)
        converter = DataConverter(
            external_storage=ExternalStorage(
                drivers=drivers,
                driver_selector=lambda ctx, p: next(drivers_iter),
                payload_size_threshold=0,
            )
        )

        with pytest.raises(
            ValueError,
            match="^failed to store payloads because remote service is unavailable$",
        ):
            await converter.encode(["payload_a", "payload_b"])

        assert store_cancelled.is_set()

    async def test_retrieve_cancels_in_flight_driver_on_error(self):
        """When one driver raises during concurrent retrieve, other in-flight drivers are cancelled."""
        retrieve_cancelled = asyncio.Event()

        class _SleepingRetrieveDriver(InMemoryTestDriver):
            def __init__(self):
                super().__init__("sleeping")

            async def retrieve(
                self,
                context: StorageDriverRetrieveContext,
                claims: Sequence[StorageDriverClaim],
            ) -> list[Payload]:
                try:
                    await asyncio.sleep(float("inf"))
                except asyncio.CancelledError:
                    retrieve_cancelled.set()
                    raise
                return []  # unreachable

        class _FailingRetrieveDriver(InMemoryTestDriver):
            def __init__(self):
                super().__init__("failing")

            async def retrieve(
                self,
                context: StorageDriverRetrieveContext,
                claims: Sequence[StorageDriverClaim],
            ) -> list[Payload]:
                raise ValueError(
                    "failed to retrieve a payload because the object key does not exist"
                )

        drivers: list[StorageDriver] = [
            _SleepingRetrieveDriver(),
            _FailingRetrieveDriver(),
        ]
        drivers_iter = iter(drivers)
        converter = DataConverter(
            external_storage=ExternalStorage(
                drivers=drivers,
                driver_selector=lambda ctx, p: next(drivers_iter),
                payload_size_threshold=0,
            )
        )
        encoded = await converter.encode(["payload_a", "payload_b"])

        with pytest.raises(
            ValueError,
            match="^failed to retrieve a payload because the object key does not exist$",
        ):
            await converter.decode(encoded, [str, str])

        assert retrieve_cancelled.is_set()


class RecordingPayloadCodec(PayloadCodec):
    """Codec that wraps each payload under a recognisable ``encoding`` label.

    Encode sets ``metadata["encoding"]`` to ``encoding_label`` and stores the
    serialised inner payload as ``data``.  Decode reverses that.  The call
    counters let tests assert exactly how many payloads each codec processed.
    """

    def __init__(self, encoding_label: str) -> None:
        self._encoding_label = encoding_label.encode()
        self.encoded_count = 0
        self.decoded_count = 0

    async def encode(self, payloads: Sequence[Payload]) -> list[Payload]:
        self.encoded_count += len(payloads)
        results = []
        for p in payloads:
            wrapped = Payload()
            wrapped.metadata["encoding"] = self._encoding_label
            wrapped.data = p.SerializeToString()
            results.append(wrapped)
        return results

    async def decode(self, payloads: Sequence[Payload]) -> list[Payload]:
        self.decoded_count += len(payloads)
        results = []
        for p in payloads:
            inner = Payload()
            inner.ParseFromString(p.data)
            results.append(inner)
        return results


@pytest.mark.usefixtures("encode_storage_references")
class TestPayloadCodecWithExternalStorage:
    """Tests for interaction between DataConverter.payload_codec and external storage."""

    async def test_dc_payload_codec_encodes_stored_bytes(self):
        """DataConverter.payload_codec encodes the bytes handed to the driver
        for storage."""
        driver = InMemoryTestDriver()
        dc_codec = RecordingPayloadCodec("binary/dc-encoded")

        converter = DataConverter(
            payload_codec=dc_codec,
            external_storage=ExternalStorage(
                drivers=[driver],
                payload_size_threshold=50,
            ),
        )

        large_value = "x" * 200
        encoded = await converter.encode([large_value])
        assert len(encoded) == 1
        assert driver._store_calls == 1

        # The bytes given to the driver must carry the dc_codec label.
        stored_payload = Payload()
        stored_payload.ParseFromString(next(iter(driver._storage.values())))
        assert stored_payload.metadata.get("encoding") == b"binary/dc-encoded"

        # Round-trip must recover the original value.
        decoded = await converter.decode(encoded, [str])
        assert decoded[0] == large_value
        assert driver._retrieve_calls == 1

    async def test_dc_payload_codec_encodes_reference_payload(self):
        """The reference payload written to workflow history is encoded by
        DataConverter.payload_codec and marked, keeping its size details."""
        driver = InMemoryTestDriver()
        dc_codec = RecordingPayloadCodec("binary/dc-encoded")

        converter = DataConverter(
            payload_codec=dc_codec,
            external_storage=ExternalStorage(
                drivers=[driver],
                payload_size_threshold=50,
            ),
        )

        large_value = "x" * 200
        encoded = await converter.encode([large_value])
        assert len(encoded) == 1

        # Once for the stored payload, once for the reference payload.
        assert dc_codec.encoded_count == 2
        assert encoded[0].metadata.get("encoding") == b"binary/dc-encoded"
        assert (
            encoded[0].metadata.get("__temporal_external_storage_reference") == b"true"
        )
        stored_size = len(next(iter(driver._storage.values())))
        assert [d.size_bytes for d in encoded[0].external_payloads] == [stored_size]

        decoded = await converter.decode(encoded, [str])
        assert decoded[0] == large_value
        assert dc_codec.decoded_count == 2
        assert driver._retrieve_calls == 1

    async def test_inline_payload_not_marked(self):
        """Payloads that stay inline are encoded once and never marked."""
        dc_codec = RecordingPayloadCodec("binary/dc-encoded")
        converter = DataConverter(
            payload_codec=dc_codec,
            external_storage=ExternalStorage(
                drivers=[InMemoryTestDriver()],
                payload_size_threshold=1000,
            ),
        )

        encoded = await converter.encode(["small"])

        assert dc_codec.encoded_count == 1
        assert "__temporal_external_storage_reference" not in encoded[0].metadata
        assert await converter.decode(encoded, [str]) == ["small"]

    async def test_reference_payload_marked_without_codec(self):
        """Without a codec, the reference payload is left unencoded but still
        marked, and round-trips."""
        driver = InMemoryTestDriver()
        converter = DataConverter(
            external_storage=ExternalStorage(
                drivers=[driver], payload_size_threshold=50
            )
        )

        encoded = await converter.encode(["x" * 200])

        assert encoded[0].metadata.get("encoding") == b"json/protobuf"
        assert (
            encoded[0].metadata.get("__temporal_external_storage_reference") == b"true"
        )
        assert await converter.decode(encoded, [str]) == ["x" * 200]

    async def test_unmarked_reference_payload_still_decodes(self):
        """A reference payload written before references were marked and
        encoded still decodes when a codec is configured."""
        driver = InMemoryTestDriver()
        dc_codec = RecordingPayloadCodec("binary/dc-encoded")
        external_storage = ExternalStorage(drivers=[driver], payload_size_threshold=50)

        # Produce an unencoded, unmarked reference that points at codec-encoded
        # bytes, as older SDK versions did.
        encoded_value = await DataConverter(payload_codec=dc_codec).encode(["x" * 200])
        old_reference = await external_storage._store_payload(encoded_value[0])
        del old_reference.metadata["__temporal_external_storage_reference"]

        converter = DataConverter(
            payload_codec=dc_codec, external_storage=external_storage
        )
        decoded = await converter.decode([old_reference], [str])
        assert decoded[0] == "x" * 200

    async def test_encoded_reference_payload_without_codec_fails(self):
        """An encoded reference payload cannot be read without a codec."""
        driver = InMemoryTestDriver()
        external_storage = ExternalStorage(drivers=[driver], payload_size_threshold=50)
        encoded = await DataConverter(
            payload_codec=RecordingPayloadCodec("binary/dc-encoded"),
            external_storage=external_storage,
        ).encode(["x" * 200])

        with pytest.raises(
            RuntimeError,
            match=r"\[TMPRL1106\] Encountered an encoded external storage reference that could not be decoded",
        ):
            await DataConverter(external_storage=external_storage).decode(
                encoded, [str]
            )

    async def test_marked_payload_that_is_not_a_reference_fails(self):
        """A marked payload that does not decode to a reference fails before
        external storage retrieval."""
        driver = InMemoryTestDriver()
        converter = DataConverter(
            payload_codec=RecordingPayloadCodec("binary/dc-encoded"),
            external_storage=ExternalStorage(drivers=[driver]),
        )
        encoded = await converter.encode(["value"])
        encoded[0].metadata["__temporal_external_storage_reference"] = b"true"

        with pytest.raises(
            RuntimeError,
            match=r"\[TMPRL1106\] Encountered an encoded external storage reference that could not be decoded",
        ):
            await converter.decode(encoded, [str])
        assert driver._retrieve_calls == 0

    async def test_failure_reference_payload_encoded(self):
        """Reference payloads inside failures are encoded and marked too."""
        driver = InMemoryTestDriver()
        converter = DataConverter(
            payload_codec=RecordingPayloadCodec("binary/dc-encoded"),
            external_storage=ExternalStorage(
                drivers=[driver],
                payload_size_threshold=50,
            ),
        )
        failure = Failure()
        await converter.encode_failure(ApplicationError("boom", "x" * 200), failure)

        details = failure.application_failure_info.details.payloads
        assert (
            details[0].metadata.get("__temporal_external_storage_reference") == b"true"
        )

        error = await converter.decode_failure(failure)
        assert isinstance(error, ApplicationError)
        assert error.details == ("x" * 200,)

    async def test_multiple_stored_payloads_encode_each_reference(self):
        """When several payloads are stored together, every reference payload
        is encoded and marked, an inline payload between them is not marked,
        and all round-trip."""
        driver = InMemoryTestDriver()
        converter = DataConverter(
            payload_codec=RecordingPayloadCodec("binary/dc-encoded"),
            external_storage=ExternalStorage(
                drivers=[driver],
                # The codec-encoded "inline" value is ~67 bytes, below this.
                payload_size_threshold=100,
            ),
        )
        values = ["a" * 200, "inline", "c" * 200]

        encoded = await converter.encode(values)

        assert driver._store_calls == 1
        for payload in encoded:
            assert payload.metadata.get("encoding") == b"binary/dc-encoded"
        for reference in (encoded[0], encoded[2]):
            assert (
                reference.metadata.get("__temporal_external_storage_reference")
                == b"true"
            )
            assert reference.external_payloads
        inline = encoded[1]
        assert "__temporal_external_storage_reference" not in inline.metadata
        assert not inline.external_payloads
        assert await converter.decode(encoded, [str, str, str]) == values

    async def test_marked_reference_without_external_storage_fails(self):
        """A marked reference read by a converter without external storage
        reports that external storage is not configured."""
        encoded = await DataConverter(
            payload_codec=RecordingPayloadCodec("binary/dc-encoded"),
            external_storage=ExternalStorage(
                drivers=[InMemoryTestDriver()], payload_size_threshold=50
            ),
        ).encode(["x" * 200])

        with pytest.raises(RuntimeError, match=r"\[TMPRL1105\]"):
            await DataConverter().decode(encoded, [str])


async def test_references_written_unencoded_and_unmarked_by_default():
    """Until writing encoded references is turned on, references are written as
    in earlier releases: unencoded and unmarked, even with a codec configured."""
    driver = InMemoryTestDriver()
    converter = DataConverter(
        payload_codec=RecordingPayloadCodec("binary/dc-encoded"),
        external_storage=ExternalStorage(drivers=[driver], payload_size_threshold=50),
    )

    encoded = await converter.encode(["x" * 200])

    assert encoded[0].metadata.get("encoding") == b"json/protobuf"
    assert "__temporal_external_storage_reference" not in encoded[0].metadata
    assert await converter.decode(encoded, [str]) == ["x" * 200]


async def test_encoded_references_read_while_writing_them_is_off(
    monkeypatch: pytest.MonkeyPatch,
):
    """Encoded references written by a later release can be read before writing
    them is turned on."""
    converter = DataConverter(
        payload_codec=RecordingPayloadCodec("binary/dc-encoded"),
        external_storage=ExternalStorage(
            drivers=[InMemoryTestDriver()], payload_size_threshold=50
        ),
    )
    monkeypatch.setattr(
        temporalio.converter._extstore, "_ENCODE_STORAGE_REFERENCES", True
    )
    encoded = await converter.encode(["x" * 200])
    assert encoded[0].metadata.get("encoding") == b"binary/dc-encoded"
    assert encoded[0].metadata["__temporal_external_storage_reference"] == b"true"

    monkeypatch.setattr(
        temporalio.converter._extstore, "_ENCODE_STORAGE_REFERENCES", False
    )

    assert await converter.decode(encoded, [str]) == ["x" * 200]


class TestMultiDriver:
    """Tests for ExternalStorage with multiple drivers."""

    async def test_selector_always_first_driver_handles_all_stores(self):
        """A selector that always picks the first driver routes all store
        operations there. The second driver is never called for store."""
        first = InMemoryTestDriver("driver-first")
        second = InMemoryTestDriver("driver-second")

        converter = DataConverter(
            external_storage=ExternalStorage(
                drivers=[first, second],
                driver_selector=lambda _ctx, _p: first,
                payload_size_threshold=50,
            )
        )

        large = "x" * 200
        encoded = await converter.encode([large])

        assert first._store_calls == 1
        assert second._store_calls == 0

        # The reference in history names the first driver.
        ref = JSONProtoPayloadConverter().from_payload(
            encoded[0], ExternalStorageReference
        )
        assert isinstance(ref, ExternalStorageReference)
        assert ref.driver_name == "driver-first"

        # Retrieval also goes to the first driver.
        decoded = await converter.decode(encoded, [str])
        assert decoded[0] == large
        assert first._retrieve_calls == 1
        assert second._retrieve_calls == 0

    async def test_no_selector_second_driver_is_retrieve_only(self):
        """A driver that is second in the list acts as a retrieve-only driver.
        References are resolved by name, not by position, so a payload stored
        by driver-b is retrieved correctly even when driver-a is listed first."""
        driver_a = InMemoryTestDriver("driver-a")
        driver_b = InMemoryTestDriver("driver-b")

        # Store with driver-b as the sole driver.
        store_converter = DataConverter(
            external_storage=ExternalStorage(
                drivers=[driver_b],
                payload_size_threshold=50,
            )
        )
        large = "y" * 200
        encoded = await store_converter.encode([large])

        # Retrieve with driver-a listed first, driver-b second.
        # The "driver-b" name in the reference must route to driver-b.
        retrieve_converter = DataConverter(
            external_storage=ExternalStorage(
                drivers=[driver_a, driver_b],
                driver_selector=lambda _ctx, _p: driver_a,
                payload_size_threshold=50,
            )
        )
        decoded = await retrieve_converter.decode(encoded, [str])
        assert decoded[0] == large
        assert driver_a._retrieve_calls == 0  # never consulted
        assert driver_b._retrieve_calls == 1

    async def test_selector_receives_select_context_with_target(self):
        """The selector is handed a StorageDriverSelectContext -- not the
        StorageDriverStoreContext the driver receives -- carrying the same
        target."""
        driver = InMemoryTestDriver("test-driver")
        seen: list[object] = []

        def selector(context: object, _payload: Payload) -> StorageDriver:
            seen.append(context)
            return driver

        target = StorageDriverWorkflowInfo(
            namespace="ns", id="wf-id", type="MyWorkflow", run_id="run-id"
        )
        storage = ExternalStorage(
            drivers=[driver],
            driver_selector=selector,
            payload_size_threshold=50,
        )._with_store_context(StorageDriverStoreContext(target=target))

        converter = DataConverter(external_storage=storage)
        await converter.encode(["x" * 200])

        assert len(seen) == 1
        assert isinstance(seen[0], StorageDriverSelectContext)
        assert seen[0].target == target
        assert isinstance(driver._store_contexts[0], StorageDriverStoreContext)
        assert driver._store_contexts[0].target == target

    async def test_contexts_carry_namespace_without_target(self):
        driver = InMemoryTestDriver("test-driver")
        seen: list[StorageDriverSelectContext] = []

        def selector(
            context: StorageDriverSelectContext, _payload: Payload
        ) -> StorageDriver:
            seen.append(context)
            return driver

        storage = ExternalStorage(
            drivers=[driver],
            driver_selector=selector,
            payload_size_threshold=50,
        )._with_store_context(StorageDriverStoreContext(namespace="ns"))

        await DataConverter(external_storage=storage).encode(["x" * 200])

        assert seen == [StorageDriverSelectContext(namespace="ns")]
        assert driver._store_contexts == [StorageDriverStoreContext(namespace="ns")]

    async def test_selector_routes_payloads_to_different_drivers_in_single_batch(self):
        """When a selector routes different payloads to different drivers, a
        single encode([v1, v2, ...]) call batches payloads per driver so each
        driver receives exactly one store() call regardless of how many
        payloads are routed to it."""
        driver_a = InMemoryTestDriver("driver-a")
        driver_b = InMemoryTestDriver("driver-b")

        # Route payloads that serialise to < 500 bytes to driver_a, larger ones
        # to driver_b.
        def selector(_ctx: object, payload: Payload) -> StorageDriver:
            return driver_a if payload.ByteSize() < 500 else driver_b

        converter = DataConverter(
            external_storage=ExternalStorage(
                drivers=[driver_a, driver_b],
                driver_selector=selector,
                payload_size_threshold=50,
            )
        )

        small_ext = "a" * 100  # above threshold, serialises well below 500 B
        large_ext = "b" * 1000  # serialises above 500 B

        # Encode both values in a single call — they should be batched per driver.
        encoded = await converter.encode([small_ext, large_ext])
        assert driver_a._store_calls == 1  # one batched call, not two individual ones
        assert driver_b._store_calls == 1

        # Full round-trip.
        decoded = await converter.decode(encoded, [str, str])
        assert decoded == [small_ext, large_ext]
        assert driver_a._retrieve_calls == 1
        assert driver_b._retrieve_calls == 1

    async def test_selector_returning_none_keeps_payload_inline(self):
        """A selector that returns None for a payload leaves it stored inline
        in workflow history rather than offloading it to any driver, even when
        the payload exceeds the size threshold."""
        driver = InMemoryTestDriver("driver-a")

        converter = DataConverter(
            external_storage=ExternalStorage(
                drivers=[driver],
                driver_selector=lambda _ctx, _payload: None,
                payload_size_threshold=50,
            )
        )

        large = "x" * 200
        encoded = await converter.encode([large])

        assert driver._store_calls == 0
        assert len(encoded[0].external_payloads) == 0  # payload is inline

        decoded = await converter.decode(encoded, [str])
        assert decoded[0] == large
        assert driver._retrieve_calls == 0

    async def test_selector_returns_unregistered_driver_raises(self):
        """A selector that returns a driver instance not present in
        ExternalStorage.drivers raises ValueError during encode."""
        registered = InMemoryTestDriver("registered")
        unregistered = InMemoryTestDriver("unregistered")

        converter = DataConverter(
            external_storage=ExternalStorage(
                drivers=[registered],
                driver_selector=lambda _ctx, _payload: unregistered,
                payload_size_threshold=50,
            )
        )

        with pytest.raises(ValueError):
            await converter.encode(["x" * 200])

    async def test_selector_dispatches_drivers_concurrently(self):
        started_a = asyncio.Event()
        started_b = asyncio.Event()

        class BarrierDriver(InMemoryTestDriver):
            def __init__(
                self, name: str, my_event: asyncio.Event, their_event: asyncio.Event
            ):
                super().__init__(name)
                self._my_event = my_event
                self._their_event = their_event

            async def store(
                self,
                context: StorageDriverStoreContext,
                payloads: Sequence[Payload],
            ) -> list[StorageDriverClaim]:
                self._my_event.set()
                await asyncio.wait_for(self._their_event.wait(), timeout=2.0)
                return await super().store(context, payloads)

        driver_a = BarrierDriver("driver-a", started_a, started_b)
        driver_b = BarrierDriver("driver-b", started_b, started_a)

        def selector(_ctx: object, payload: Payload) -> StorageDriver:
            return driver_a if payload.ByteSize() < 500 else driver_b

        converter = DataConverter(
            external_storage=ExternalStorage(
                drivers=[driver_a, driver_b],
                driver_selector=selector,
                payload_size_threshold=0,
            )
        )

        small_ext = "a" * 100  # routes to driver-a
        large_ext = "b" * 1000  # routes to driver-b

        # This will deadlock (and timeout) if the two store() calls are not
        # dispatched concurrently.
        encoded = await asyncio.wait_for(
            converter.encode([small_ext, large_ext]), timeout=5.0
        )

        decoded = await converter.decode(encoded, [str, str])
        assert decoded == [small_ext, large_ext]

    def test_multiple_drivers_without_selector_raises(self):
        """Registering more than one driver without a driver_selector raises
        ValueError immediately when constructing ExternalStorage."""
        first = InMemoryTestDriver("driver-a")
        second = InMemoryTestDriver("driver-b")

        with pytest.raises(
            ValueError,
            match=r"^ExternalStorage\.driver_selector must be specified if multiple drivers are registered\.$",
        ):
            ExternalStorage(
                drivers=[first, second],
                payload_size_threshold=50,
            )

    def test_duplicate_driver_names_raises(self):
        """Registering two drivers with identical names raises ValueError immediately
        when constructing ExternalStorage."""
        first = InMemoryTestDriver("dup-name")
        duplicate = InMemoryTestDriver("dup-name")

        with pytest.raises(
            ValueError,
            match=r"^ExternalStorage\.drivers contains multiple drivers with name 'dup-name'\. Each driver must have a unique name\.$",
        ):
            ExternalStorage(
                drivers=[first, duplicate],
                driver_selector=lambda _ctx, _p: first,
                payload_size_threshold=50,
            )

    @pytest.mark.parametrize("threshold", [-1, -1000])
    def test_negative_payload_size_threshold_raises(self, threshold: int):
        """A negative payload_size_threshold raises ValueError immediately
        when constructing ExternalStorage."""
        driver = InMemoryTestDriver()

        with pytest.raises(
            ValueError,
            match=r"^ExternalStorage\.payload_size_threshold must be greater than or equal to zero\.$",
        ):
            ExternalStorage(
                drivers=[driver],
                payload_size_threshold=threshold,
            )


class TestBackwardCompat:
    """Tests that the retrieval path handles the legacy ``json/external-storage-reference``
    format for in-flight workflows written before the ExternalStorageReference proto."""

    async def test_legacy_format_single_payload_decode(self):
        """A single payload in the legacy reference format is retrieved correctly."""
        driver = InMemoryTestDriver()

        inner_payload = (await DataConverter().encode(["x" * 200]))[0]
        stored_key = "payload-0"
        driver._storage[stored_key] = inner_payload.SerializeToString()

        legacy_payload = _make_legacy_payload(
            driver_name=driver.name(),
            claim_data={"key": stored_key},
            size_bytes=inner_payload.ByteSize(),
        )

        converter = DataConverter(
            external_storage=ExternalStorage(
                drivers=[driver],
                payload_size_threshold=100,
            )
        )
        decoded = await converter.decode([legacy_payload], [str])
        assert decoded[0] == "x" * 200
        assert driver._retrieve_calls == 1

    async def test_legacy_and_new_format_mixed_batch_decode(self):
        """A batch containing legacy-format, new proto-format, and inline payloads
        all decode correctly in a single call."""
        driver = InMemoryTestDriver()
        converter = DataConverter(
            external_storage=ExternalStorage(
                drivers=[driver],
                payload_size_threshold=50,
            )
        )

        new_value = "new-format-value" * 20
        inline_value = "small"
        encoded = await converter.encode([new_value, inline_value])
        new_format_payload = encoded[0]
        inline_payload = encoded[1]
        assert driver._store_calls == 1

        legacy_value = "legacy-format-value" * 20
        legacy_inner = (await DataConverter().encode([legacy_value]))[0]
        stored_key = f"payload-{len(driver._storage)}"
        driver._storage[stored_key] = legacy_inner.SerializeToString()
        legacy_payload = _make_legacy_payload(
            driver_name=driver.name(),
            claim_data={"key": stored_key},
            size_bytes=legacy_inner.ByteSize(),
        )

        decoded = await converter.decode(
            [legacy_payload, new_format_payload, inline_payload], [str, str, str]
        )
        assert decoded[0] == legacy_value
        assert decoded[1] == new_value
        assert decoded[2] == inline_value
        # Both external payloads share the same driver and are batched into one retrieve call.
        assert driver._retrieve_calls == 1

    async def test_new_format_encode_round_trips(self):
        """Payloads written with the new ExternalStorageReference format round-trip
        correctly and carry the expected proto encoding."""
        driver = InMemoryTestDriver()
        converter = DataConverter(
            external_storage=ExternalStorage(
                drivers=[driver],
                payload_size_threshold=50,
            )
        )

        value = "round-trip-value" * 20
        encoded = await converter.encode([value])
        ref_payload = encoded[0]

        assert ref_payload.metadata.get("encoding") == b"json/protobuf"
        assert len(ref_payload.external_payloads) > 0

        ref = JSONProtoPayloadConverter().from_payload(
            ref_payload, ExternalStorageReference
        )
        assert isinstance(ref, ExternalStorageReference)
        assert ref.driver_name == driver.name()
        assert "key" in ref.claim_data

        decoded = await converter.decode(encoded, [str])
        assert decoded[0] == value


def test_storage_metrics_aggregates_batches() -> None:
    metrics = StorageOperationMetrics()
    assert metrics.total_duration == timedelta(0)

    metrics.record_batch(2, 1024, 0.0, 10.0, {"s3"})
    metrics.record_batch(3, 2048, 5.0, 15.0, {"gcs"})

    assert metrics.payload_count == 5
    assert metrics.total_size == 3072
    assert metrics.driver_names == {"gcs", "s3"}
    # Concurrent batches: summing their durations would report 20 seconds.
    assert metrics.total_duration == timedelta(seconds=15)


def test_storage_metrics_duration_sums_disjoint_batches() -> None:
    metrics = StorageOperationMetrics()
    metrics.record_batch(1, 1, 0.0, 10.0, {"s3"})
    metrics.record_batch(1, 1, 20.0, 30.0, {"s3"})
    assert metrics.total_duration == timedelta(seconds=20)


def test_storage_metrics_duration_merges_adjacent_and_nested_batches() -> None:
    metrics = StorageOperationMetrics()
    metrics.record_batch(1, 1, 0.0, 10.0, {"s3"})
    metrics.record_batch(1, 1, 10.0, 20.0, {"s3"})
    metrics.record_batch(1, 1, 12.0, 18.0, {"s3"})
    assert metrics.total_duration == timedelta(seconds=20)


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


async def _settle() -> None:
    """Let queued semaphore waiters reach their final state."""
    for _ in range(5):
        await asyncio.sleep(0)


def _payload() -> Payload:
    return Payload(metadata={"encoding": b"binary/plain"}, data=b"x" * 8)


class _Gate:
    """Blocks every operation until released, recording peak concurrency."""

    def __init__(self) -> None:
        self._opened = asyncio.Event()
        self._in_flight = 0
        self.peak = 0

    def release(self) -> None:
        self._opened.set()

    async def hold(self) -> None:
        self._in_flight += 1
        self.peak = max(self.peak, self._in_flight)
        await self._opened.wait()
        self._in_flight -= 1


class _PermittingDriver(StorageDriver):
    """Takes a permit around every request, so peak concurrency is observable."""

    def __init__(self, gate: _Gate) -> None:
        self._gate = gate

    def name(self) -> str:
        return "permitting"

    async def store(
        self, context: StorageDriverStoreContext, payloads: Sequence[Payload]
    ) -> list[StorageDriverClaim]:
        async def one(payload: Payload) -> StorageDriverClaim:
            async with context.limiter.permit(payload):
                await self._gate.hold()
                return StorageDriverClaim(claim_data={"id": "x"})

        return list(await asyncio.gather(*[one(p) for p in payloads]))

    async def retrieve(
        self,
        context: StorageDriverRetrieveContext,
        claims: Sequence[StorageDriverClaim],
    ) -> list[Payload]:
        async def one(claim: StorageDriverClaim) -> Payload:
            async with context.limiter.permit(claim):
                await self._gate.hold()
                return _payload()

        return list(await asyncio.gather(*[one(c) for c in claims]))


class TestExternalStorageConcurrency:
    """The two concurrency limits and the limiter handed to drivers."""

    def test_defaults(self):
        storage = ExternalStorage(drivers=[InMemoryTestDriver()])
        assert storage.concurrency == ExternalStorageConcurrency(
            max_driver_operations=64, max_operations_per_message=8
        )

    def test_explicit_values_kept(self):
        storage = ExternalStorage(
            drivers=[InMemoryTestDriver()],
            concurrency=ExternalStorageConcurrency(
                max_driver_operations=5, max_operations_per_message=2
            ),
        )
        assert storage.concurrency.max_driver_operations == 5
        assert storage.concurrency.max_operations_per_message == 2

    @pytest.mark.parametrize(
        "concurrency",
        [
            ExternalStorageConcurrency(max_driver_operations=0),
            ExternalStorageConcurrency(max_operations_per_message=0),
            ExternalStorageConcurrency(max_driver_operations=-1),
        ],
    )
    def test_rejects_limits_below_one(self, concurrency: ExternalStorageConcurrency):
        with pytest.raises(ValueError, match="must be a positive integer"):
            ExternalStorage(drivers=[InMemoryTestDriver()], concurrency=concurrency)

    async def test_max_operations_per_message_bounds_operations(self):
        """One message may not exceed its own budget, however many sites it has."""
        gate = _Gate()
        storage = ExternalStorage(
            drivers=[_PermittingDriver(gate)],
            payload_size_threshold=0,
            concurrency=ExternalStorageConcurrency(
                max_driver_operations=100, max_operations_per_message=3
            ),
        )

        with message_scope(storage):
            sites = [
                asyncio.create_task(
                    storage._store_payload_sequence([_payload(), _payload()])
                )
                for _ in range(4)
            ]
            await _settle()
            assert gate.peak == 3
            gate.release()
            await asyncio.gather(*sites)
        assert gate.peak == 3

    async def test_each_message_gets_its_own_budget(self):
        gate = _Gate()
        storage = ExternalStorage(
            drivers=[_PermittingDriver(gate)],
            payload_size_threshold=0,
            concurrency=ExternalStorageConcurrency(
                max_driver_operations=100, max_operations_per_message=2
            ),
        )

        async def one_message() -> None:
            with message_scope(storage):
                await storage._store_payload_sequence(
                    [_payload(), _payload(), _payload()]
                )

        first = asyncio.create_task(one_message())
        second = asyncio.create_task(one_message())
        await _settle()
        assert gate.peak == 4  # two messages at 2 each, not 2 shared

        gate.release()
        await asyncio.gather(first, second)

    async def test_separate_owners_do_not_share_max_driver_operations(self):
        """Two owners of one ExternalStorage each get their own limit."""
        gate = _Gate()
        storage = ExternalStorage(
            drivers=[_PermittingDriver(gate)],
            payload_size_threshold=0,
            concurrency=ExternalStorageConcurrency(
                max_driver_operations=2, max_operations_per_message=10
            ),
        )

        async def one_owner() -> None:
            with message_scope(storage, new_driver_operation_semaphore(storage)):
                await storage._store_payload_sequence(
                    [_payload(), _payload(), _payload()]
                )

        first = asyncio.create_task(one_owner())
        second = asyncio.create_task(one_owner())
        await _settle()
        assert gate.peak == 4, "each owner allows 2, so two owners allow 4"

        gate.release()
        await asyncio.gather(first, second)

    async def test_max_driver_operations_shared_across_messages(self):
        """One owner's driver operation limit spans every message it runs."""
        gate = _Gate()
        storage = ExternalStorage(
            drivers=[_PermittingDriver(gate)],
            payload_size_threshold=0,
            concurrency=ExternalStorageConcurrency(
                max_driver_operations=3, max_operations_per_message=10
            ),
        )

        driver_operations = new_driver_operation_semaphore(storage)

        async def one_message() -> None:
            with message_scope(storage, driver_operations):
                await storage._store_payload_sequence(
                    [_payload(), _payload(), _payload()]
                )

        first = asyncio.create_task(one_message())
        second = asyncio.create_task(one_message())
        await _settle()
        assert gate.peak == 3

        gate.release()
        await asyncio.gather(first, second)

    async def test_store_context_copies_share_max_driver_operations(self):
        """Workers bind a store context per message by copying the instance.
        Those copies must still draw from the original's budget."""
        gate = _Gate()
        storage = ExternalStorage(
            drivers=[_PermittingDriver(gate)],
            payload_size_threshold=0,
            concurrency=ExternalStorageConcurrency(
                max_driver_operations=3, max_operations_per_message=10
            ),
        )

        driver_operations = new_driver_operation_semaphore(storage)

        async def one_message() -> None:
            copy = storage._with_store_context(StorageDriverStoreContext(target=None))
            with message_scope(copy, driver_operations):
                await copy._store_payload_sequence([_payload(), _payload(), _payload()])

        first = asyncio.create_task(one_message())
        second = asyncio.create_task(one_message())
        await _settle()
        assert gate.peak == 3

        gate.release()
        await asyncio.gather(first, second)

    async def test_data_converter_store_context_copies_share_max_driver_operations(
        self,
    ):
        gate = _Gate()
        data_converter = DataConverter(
            external_storage=ExternalStorage(
                drivers=[_PermittingDriver(gate)],
                payload_size_threshold=0,
                concurrency=ExternalStorageConcurrency(
                    max_driver_operations=3, max_operations_per_message=10
                ),
            )
        )

        assert data_converter.external_storage is not None
        driver_operations = new_driver_operation_semaphore(
            data_converter.external_storage
        )

        async def one_message() -> None:
            copy = data_converter._with_store_context(
                StorageDriverStoreContext(target=None)
            )
            assert copy.external_storage is not None
            with message_scope(copy.external_storage, driver_operations):
                await copy._external_store_payload_sequence(
                    [_payload(), _payload(), _payload()]
                )

        first = asyncio.create_task(one_message())
        second = asyncio.create_task(one_message())
        await _settle()
        assert gate.peak == 3

        gate.release()
        await asyncio.gather(first, second)

    async def test_warns_when_driver_takes_no_permit(
        self, caplog: pytest.LogCaptureFixture
    ):
        storage = ExternalStorage(
            drivers=[InMemoryTestDriver()], payload_size_threshold=0
        )
        with caplog.at_level("WARNING", logger="temporalio.converter"):
            await storage._store_payload_sequence([_payload(), _payload()])
        assert any(
            "without using context.limiter" in r.message for r in caplog.records
        ), caplog.records

    async def test_no_warning_when_driver_takes_a_permit(
        self, caplog: pytest.LogCaptureFixture
    ):
        gate = _Gate()
        gate.release()
        storage = ExternalStorage(
            drivers=[_PermittingDriver(gate)], payload_size_threshold=0
        )
        with caplog.at_level("WARNING", logger="temporalio.converter"):
            await storage._store_payload_sequence([_payload(), _payload()])
        assert not [
            r for r in caplog.records if "without using context.limiter" in r.message
        ]
