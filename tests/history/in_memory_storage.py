"""Capture and restore test-driver payloads without replacing storage behavior."""

from __future__ import annotations

import hashlib
from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

if TYPE_CHECKING:
    from tests.test_extstore import InMemoryTestDriver

Snapshot = dict[str, dict[str, bytes]]


class InMemoryDrivers:
    def __init__(self) -> None:
        self.instances: list[InMemoryTestDriver] = []

    def snapshot(self) -> Snapshot:
        result: Snapshot = {}
        for driver in self.instances:
            if not driver._storage:
                continue
            payloads = result.setdefault(driver.name(), {})
            for key, value in driver._storage.items():
                if key in payloads and payloads[key] != value:
                    raise ValueError(
                        f"Conflicting in-memory payloads for {driver.name()!r}/{key!r}"
                    )
                payloads[key] = bytes(value)
        return result

    def restore(self, snapshot: Mapping[str, Mapping[str, bytes]]) -> None:
        names = {driver.name() for driver in self.instances}
        missing = snapshot.keys() - names
        if missing:
            raise ValueError(
                f"Replay factory did not create in-memory drivers: {sorted(missing)}"
            )
        for driver in self.instances:
            # A shared replay session must not retain writes from another case.
            driver._storage.clear()
            driver._storage.update(snapshot.get(driver.name(), {}))

    def restore_case(
        self,
        path: Path,
        *,
        manifests: Mapping[Path, Mapping[str, Any]],
        baseline: Snapshot,
    ) -> None:
        manifest = manifests[path]
        self.restore(
            load_snapshot(path.parent, manifest)
            if "in_memory_storage" in manifest
            else baseline
        )


@contextmanager
def capture_drivers() -> Iterator[InMemoryDrivers]:
    drivers = InMemoryDrivers()
    try:
        from tests.test_extstore import InMemoryTestDriver
    except ModuleNotFoundError as err:
        if err.name != "tests.test_extstore":
            raise
        # Older SDK test commits may predate external storage.
        yield drivers
        return
    initialize = InMemoryTestDriver.__init__

    def initialize_and_record(
        driver: InMemoryTestDriver, *args: Any, **kwargs: Any
    ) -> None:
        initialize(driver, *args, **kwargs)
        drivers.instances.append(driver)

    with ExitStack() as stack:
        stack.enter_context(patch.object(InMemoryTestDriver, "__init__", initialize_and_record))
        # Older releases' context-tracking backend did not inherit the common driver.
        module = sys.modules.get("tests.worker.test_extstore")
        tracking = getattr(module, "ContextTrackingStorageDriver", None)
        if tracking is not None and not issubclass(tracking, InMemoryTestDriver):
            initialize_tracking = tracking.__init__
            def record_tracking(driver, *args, **kwargs):
                initialize_tracking(driver, *args, **kwargs)
                drivers.instances.append(driver)
            stack.enter_context(patch.object(tracking, "__init__", record_tracking))
        yield drivers


def load_snapshot(directory: Path, manifest: Mapping[str, Any]) -> Snapshot:
    storage = manifest.get("in_memory_storage")
    if storage is None:
        return {}
    if storage.get("version") != 1:
        raise ValueError("Unsupported in-memory storage snapshot version")
    snapshot: Snapshot = {}
    for driver, claims in storage["drivers"].items():
        payloads = snapshot.setdefault(driver, {})
        for key, entry in claims.items():
            path = directory / entry["file"]
            if not path.resolve().is_relative_to(directory.resolve()):
                raise ValueError(f"In-memory payload path escapes its case: {path}")
            data = path.read_bytes()
            if hashlib.sha256(data).hexdigest() != entry["sha256"]:
                raise ValueError(f"In-memory payload checksum mismatch: {path}")
            payloads[key] = data
    return snapshot
