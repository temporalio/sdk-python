"""Local, append-only storage for replay cases produced by the test suite."""

from __future__ import annotations

import errno
import hashlib
import importlib
import inspect
import json
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from tests.history.dedup import Index

from google.protobuf.descriptor import Descriptor

import temporalio.api.history.v1

SCHEMA_VERSION = 2
NORMALIZATION_VERSION = 1
TEST_SOURCE_PATHS = ("tests", "scripts", "conftest.py", "pyproject.toml", "uv.lock")


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, indent=2, ensure_ascii=True) + "\n"


def digest(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


def import_reference(reference: str) -> Any:
    module, name = reference.split(":", 1)
    value = importlib.import_module(module)
    for part in name.split("."):
        value = getattr(value, part)
    return value


def factory_reference(factory: Callable[..., Any]) -> str:
    module = getattr(factory, "__module__", "")
    name = getattr(factory, "__qualname__", "")
    if not module or not name or "<" in name:
        raise ValueError("Replay factories must be importable module-level callables")
    source = inspect.getsourcefile(factory)
    module_path = Path(__file__).resolve().parents[2].joinpath(*module.split("."))
    if source and Path(source).resolve() not in (
        module_path.with_suffix(".py"),
        module_path / "__init__.py",
    ):
        raise ValueError(
            f"Replay factory module {module!r} does not resolve from the SDK root. "
            "Add __init__.py to its test directories so pytest uses a package-qualified name."
        )
    reference = f"{module}:{name}"
    if import_reference(reference) is not factory:
        raise ValueError(f"Replay factory does not resolve by import: {reference}")
    return reference


def normalize_history(history: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize known incidental fields, without changing stored replay inputs.

    This is deliberately not an equivalence proof: code can observe IDs and time.
    Payloads, event ordering, command durations, failures, and SDK flags remain distinct.
    """
    identifiers: dict[str, dict[str, str]] = {}

    def normalize(
        value: Any,
        path: tuple[str, ...] = (),
        message: Descriptor | None = temporalio.api.history.v1.History.DESCRIPTOR,
    ) -> Any:
        field = path[-1] if path else ""
        if isinstance(value, list):
            if field in {"coreUsedFlags", "langUsedFlags"}:
                return sorted(value)
            return [normalize(item, path, message) for item in value]
        if isinstance(value, dict):
            if message is None or message.full_name in {
                "temporal.api.common.v1.Payload",
                "google.protobuf.Any",
                "google.protobuf.Struct",
            }:
                return value
            fields = {item.json_name: item for item in message.fields}
            result = {}
            for key, item in value.items():
                descriptor = fields.get(key)
                # Map keys and opaque payloads belong to applications, not the
                # history schema. Unknown fields are retained conservatively.
                if descriptor is None or (
                    descriptor.message_type
                    and descriptor.message_type.GetOptions().map_entry
                ):
                    result[key] = item
                    continue
                if (
                    key == "identity"
                    or (path == ("events",) and key in {"eventTime", "taskId"})
                    or (
                        field == "workflowExecutionStartedEventAttributes"
                        and key == "firstWorkflowTaskBackoff"
                    )
                    or (
                        path[-2:] == ("prevAutoResetPoints", "points")
                        and key in {"createTime", "expireTime"}
                    )
                ):
                    continue
                # Encoded timestamp/ID sizes also affect this byte count.
                if (
                    field == "workflowTaskStartedEventAttributes"
                    and key == "historySizeBytes"
                ):
                    continue
                result[key] = normalize(item, (*path, key), descriptor.message_type)
            return result
        if isinstance(value, str) and value:
            kind = ""
            if field == "workflowId":
                kind = "workflow"
            elif field == "runId" or field.endswith("RunId"):
                kind = "run"
            elif (
                len(path) > 1
                and path[-2] == "taskQueue"
                and field in {"name", "normalName"}
            ):
                kind = "queue"
            elif field == "namespaceId" or field.endswith("NamespaceId"):
                kind = "namespace"
            elif field == "requestId":
                kind = "request"
            if kind:
                symbols = identifiers.setdefault(kind, {})
                return symbols.setdefault(value, f"<{kind}-{len(symbols)}>")
        return value

    # Stable traversal is necessary for stable assignment of identifier symbols.
    return normalize(json.loads(canonical_json(history)))


def history_fingerprint(history: Mapping[str, Any]) -> str:
    return digest(
        {
            "normalization_version": NORMALIZATION_VERSION,
            "history": normalize_history(history),
        }
    )


def _publish_directory(destination: Path, files: Mapping[str, bytes]) -> bool:
    """Publish complete immutable directories, also across xdist processes."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        return False
    staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=destination.parent))
    try:
        for name, contents in files.items():
            path = staging / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(contents)
        try:
            staging.rename(destination)
        except OSError as err:
            if err.errno not in {errno.EEXIST, errno.ENOTEMPTY}:
                raise
            # A concurrent publisher won. Published directories are never empty.
            return False
        return True
    finally:
        if staging.exists():
            shutil.rmtree(staging)


class Corpus:
    def __init__(
        self, directory: Path, source_root: Path, baseline: Path | None = None
    ) -> None:
        self.directory = directory.resolve()
        self.source_root = source_root.resolve()
        if baseline is not None and not baseline.is_dir():
            raise ValueError(f"History baseline directory does not exist: {baseline}")
        self.baseline = baseline
        self._dedup: Index | None = None
        self.source_revision = subprocess.check_output(
            ["git", "rev-parse", "--verify", "HEAD^{commit}"],
            cwd=self.source_root,
            text=True,
        ).strip()
        changes = subprocess.check_output(
            [
                "git",
                "--no-optional-locks",
                "status",
                "--porcelain=v1",
                "--untracked-files=all",
                "--",
                *TEST_SOURCE_PATHS,
            ],
            cwd=self.source_root,
            text=True,
        )
        if changes:
            raise ValueError(
                "History export requires committed test sources. Commit changes to "
                "SDK test sources and test configuration before collecting:\n" + changes
            )

    def validate_factory(self, factory: Callable[..., Any]) -> None:
        source = inspect.getsourcefile(factory)
        if source is None or not Path(source).resolve().is_relative_to(
            self.source_root
        ):
            raise ValueError("Replay factories must be defined in the SDK repository")
        relative = Path(source).resolve().relative_to(self.source_root)
        if relative.parts[0] not in TEST_SOURCE_PATHS:
            raise ValueError("Replay factories must be defined in SDK test sources")
        try:
            subprocess.run(
                [
                    "git",
                    "cat-file",
                    "-e",
                    f"{self.source_revision}:{relative.as_posix()}",
                ],
                cwd=self.source_root,
                check=True,
                capture_output=True,
            )
        except subprocess.CalledProcessError as err:
            raise ValueError(
                f"Replay factory source is not committed: {relative}"
            ) from err

    def add(
        self,
        *,
        sdk_version: str,
        test_id: str,
        factory: str,
        environment: str,
        namespace: str,
        workflow_id: str,
        run_id: str,
        history: dict[str, Any],
        closed: bool,
        in_memory_storage: Mapping[str, Mapping[str, bytes]] | None = None,
    ) -> bool:
        recipe = {
            "sdk_version": sdk_version,
            "test_id": test_id,
            "replay_factory": factory,
            "workflow_environment": environment,
            "source_revision": self.source_revision,
            "normalization_version": NORMALIZATION_VERSION,
        }
        fingerprint = history_fingerprint(history)
        files: dict[str, bytes] = {}
        storage: dict[str, Any] = {"version": 1, "drivers": {}}
        if in_memory_storage:
            for driver, payloads in sorted(in_memory_storage.items()):
                entries = storage["drivers"].setdefault(driver, {})
                for key, data in sorted(payloads.items()):
                    checksum = hashlib.sha256(data).hexdigest()
                    filename = f"payloads/{checksum}.payload"
                    files[filename] = data
                    entries[key] = {"file": filename, "sha256": checksum}
            fingerprint = digest({"history": fingerprint, "in_memory_storage": storage})
        manifest = {
            "schema_version": SCHEMA_VERSION,
            **recipe,
            "fingerprint": fingerprint,
            "namespace": namespace,
            "workflow_id": workflow_id,
            "run_id": run_id,
            "workflow_type": history["events"][0][
                "workflowExecutionStartedEventAttributes"
            ]["workflowType"]["name"],
            "closed": closed,
            "history": "history.json",
        }
        if in_memory_storage:
            manifest["in_memory_storage"] = storage
        files.update(
            {
                "manifest.json": canonical_json(manifest).encode(),
                "history.json": canonical_json(history).encode(),
            }
        )
        from tests.history.dedup import Index

        if self._dedup is None:
            directories = [self.directory]
            if self.baseline is not None and self.baseline.resolve() != self.directory:
                directories.insert(0, self.baseline)
            self._dedup = Index(self.source_root, directories)
        equivalence_key = self._dedup.equivalence.key(
            manifest, history, in_memory_storage
        )
        if equivalence_key is not None and equivalence_key in self._dedup.cases:
            return False
        destination = self.directory / sdk_version / digest(recipe) / fingerprint
        added = _publish_directory(destination, files)
        if equivalence_key is None:
            return added
        # Publish the complete case before claiming its equivalence key. A crash
        # may leave an extra case, but must never leave a claim without its data.
        cache = self.directory / ".equivalence"
        cache.mkdir(exist_ok=True)
        (cache / ".gitignore").write_text("*\n")
        claim = cache / equivalence_key
        relative = destination.relative_to(self.directory).as_posix()
        if not _publish_directory(claim, {"case": relative.encode()}):
            previous = self.directory / (claim / "case").read_text()
            if not previous.resolve().is_relative_to(self.directory):
                raise ValueError(f"Invalid equivalence cache entry: {claim}")
            if (
                previous.is_dir()
                and (previous / "manifest.json").relative_to(self.directory).as_posix()
                not in self._dedup.excluded
            ):
                self._dedup.add(equivalence_key, previous / "manifest.json")
                if added and previous != destination:
                    shutil.rmtree(destination)
                    return False
            # Stale caches are safe to ignore: retaining an extra case is better
            # than discarding the only surviving representative.
        self._dedup.add(equivalence_key, destination / "manifest.json")
        return added
