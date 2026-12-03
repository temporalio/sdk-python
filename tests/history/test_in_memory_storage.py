from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import pytest

from temporalio.api.common.v1 import Payload
from temporalio.converter import (
    StorageDriverClaim,
    StorageDriverRetrieveContext,
    StorageDriverStoreContext,
)
from tests.history.in_memory_storage import (
    InMemoryDrivers,
    capture_drivers,
    load_snapshot,
)
from tests.test_extstore import InMemoryTestDriver


async def test_capture_preserves_real_driver_claims_and_behavior() -> None:
    class DerivedDriver(InMemoryTestDriver):
        pass

    with capture_drivers() as drivers:
        driver = DerivedDriver("memory")
        claims = await driver.store(
            StorageDriverStoreContext(), [Payload(data=b"one"), Payload(data=b"two")]
        )
    assert [dict(c.claim_data) for c in claims] == [
        {"key": "payload-0"},
        {"key": "payload-1"},
    ]
    assert driver._store_calls == 1
    assert drivers.instances == [driver]
    assert drivers.snapshot() == {"memory": dict(driver._storage)}
    # The constructor hook is removed after collection.
    InMemoryTestDriver("not-captured")
    assert len(drivers.instances) == 1


async def test_restore_uses_real_driver_for_reads_and_new_writes() -> None:
    driver = InMemoryTestDriver()
    original = Payload(metadata={"encoding": b"test"}, data=b"stored")
    drivers = InMemoryDrivers()
    drivers.instances.append(driver)
    snapshot = {driver.name(): {"payload-0": original.SerializeToString()}}
    drivers.restore(snapshot)
    assert await driver.retrieve(
        StorageDriverRetrieveContext(),
        [StorageDriverClaim(claim_data={"key": "payload-0"})],
    ) == [original]
    assert driver._retrieve_calls == 1
    claims = await driver.store(StorageDriverStoreContext(), [Payload(data=b"new")])
    assert dict(claims[0].claim_data) == {"key": "payload-1"}
    assert driver._storage["payload-0"] == original.SerializeToString()
    assert snapshot[driver.name()] == {"payload-0": original.SerializeToString()}
    replacement = Payload(data=b"another case")
    drivers.restore({driver.name(): {"payload-0": replacement.SerializeToString()}})
    assert "payload-1" not in driver._storage
    assert await driver.retrieve(
        StorageDriverRetrieveContext(),
        [StorageDriverClaim(claim_data={"key": "payload-0"})],
    ) == [replacement]


def test_snapshot_rejects_ambiguous_driver_claims() -> None:
    drivers = InMemoryDrivers()
    for data in (b"first", b"second"):
        driver = InMemoryTestDriver()
        driver._storage["payload-0"] = data
        drivers.instances.append(driver)
    with pytest.raises(ValueError, match="Conflicting"):
        drivers.snapshot()


def test_restore_requires_factory_driver() -> None:
    with pytest.raises(ValueError, match="did not create"):
        InMemoryDrivers().restore({"missing": {"payload-0": b"data"}})


def test_snapshot_copies_payloads() -> None:
    with capture_drivers() as drivers:
        driver = InMemoryTestDriver()
        driver._storage["payload-0"] = b"data"
    snapshot = drivers.snapshot()
    driver._storage.clear()
    assert snapshot == {"test-driver": {"payload-0": b"data"}}


@pytest.mark.parametrize("invalid", ["missing", "checksum", "escape", "version"])
def test_load_snapshot_validates_assets(tmp_path: Path, invalid: str) -> None:
    data = Payload(data=b"data").SerializeToString()
    path = tmp_path / "payload"
    path.write_bytes(data)
    manifest: dict[str, Any] = {
        "in_memory_storage": {
            "version": 1,
            "drivers": {
                "memory": {
                    "payload-0": {
                        "file": path.name,
                        "sha256": hashlib.sha256(data).hexdigest(),
                    }
                }
            },
        }
    }
    assert load_snapshot(tmp_path, manifest) == {"memory": {"payload-0": data}}
    entry = manifest["in_memory_storage"]["drivers"]["memory"]["payload-0"]
    if invalid == "missing":
        path.unlink()
    elif invalid == "checksum":
        path.write_bytes(b"changed")
    elif invalid == "escape":
        entry["file"] = "../outside"
    else:
        manifest["in_memory_storage"]["version"] = 999
    with pytest.raises((ValueError, FileNotFoundError)):
        load_snapshot(tmp_path, manifest)
