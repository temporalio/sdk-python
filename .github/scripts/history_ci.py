"""History corpus checks and release-wheel test entry points."""

from __future__ import annotations

import argparse
import hashlib
import importlib
import importlib.metadata
import json
import os
import re
import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Any

REPOSITORY = Path(__file__).resolve().parents[2]
SHA = re.compile(r"[0-9a-f]{40}")
FINGERPRINT = re.compile(r"[0-9a-f]{64}")


def corpus_ref(path: Path) -> str:
    value = path.read_text().strip()
    if not SHA.fullmatch(value):
        raise ValueError(f"Expected a full corpus commit SHA in {path}")
    return value


def cases(
    directory: Path,
    *,
    version: str | None = None,
    revision: str | None = None,
    environments: list[str] | None = None,
) -> list[tuple[Path, dict[str, Any]]]:
    result = []
    counts: Counter[str] = Counter()
    for path in sorted(directory.glob("*/*/*/manifest.json")):
        manifest = json.loads(path.read_text())
        if (
            manifest["schema_version"] != 2
            or path.parents[2].name != manifest["sdk_version"]
            or path.parent.name != manifest["fingerprint"]
            or not FINGERPRINT.fullmatch(path.parent.name)
            or not FINGERPRINT.fullmatch(path.parents[1].name)
            or not SHA.fullmatch(manifest["source_revision"])
        ):
            raise ValueError(f"Invalid corpus identity: {path}")
        if version is not None and manifest["sdk_version"] != version:
            raise ValueError(f"Unexpected producing SDK version: {path}")
        if revision is not None and manifest["source_revision"] != revision:
            raise ValueError(f"Unexpected producing source commit: {path}")
        counts[manifest["workflow_environment"]] += 1
        result.append((path, manifest))
    if not result:
        raise ValueError(f"No history cases found in {directory}")
    missing = set(environments or []) - counts.keys()
    if missing:
        raise ValueError(f"No histories produced for environments: {sorted(missing)}")
    print(f"Found {len(result)} histories: {dict(counts)}", flush=True)
    return result


def fetch_sources(directory: Path, repository: Path) -> None:
    revisions = {manifest["source_revision"] for _, manifest in cases(directory)}
    for revision in sorted(revisions):
        probe = subprocess.run(
            ["git", "cat-file", "-e", f"{revision}^{{commit}}"],
            cwd=repository,
            capture_output=True,
        )
        if probe.returncode:
            # Source SHAs come only from the explicitly pinned, trusted corpus.
            subprocess.run(
                ["git", "fetch", "--no-tags", "origin", revision],
                cwd=repository,
                check=True,
            )


def verify_wheel(version: str) -> None:
    actual = importlib.metadata.version("temporalio")
    if actual != version:
        raise ValueError(f"Expected SDK {version}, installed {actual}")
    prefix = Path(sys.prefix).resolve()
    for name in (
        "temporalio",
        "temporalio.bridge.temporal_sdk_bridge",
    ):
        module = importlib.import_module(name)
        if module.__file__ is None:
            raise ValueError(f"No installed module path for {name}")
        path = Path(module.__file__).resolve()
        if not path.is_relative_to(prefix):
            raise ValueError(
                f"Release tests loaded checkout code instead of wheel: {path}"
            )
        print(f"{name}: {path}", flush=True)
    service = importlib.import_module("temporalio.service")
    if service.__version__ != version:
        raise ValueError(f"Imported SDK reports version {service.__version__}")


def wheel_tests(version: str, arguments: list[str]) -> int:
    verify_wheel(version)
    # Spawned activity processes inherit sys.path, but not the imported wheel.
    # Keep the checkout after site-packages in both the parent and its children.
    sys.path.append(str(REPOSITORY))
    os.environ["TEMPORAL_INTEGRATION_TEST"] = "1"
    pytest = importlib.import_module("pytest")
    return int(pytest.main(["--import-mode=append", *arguments]))


def wheel_replay(
    version: str, directory: Path, jobs: int, expected_failures: Path | None = None
) -> int:
    verify_wheel(version)
    sys.path.insert(0, str(REPOSITORY))
    replay = importlib.import_module("tests.history.replay")
    original = sys.argv
    sys.argv = [
        str(REPOSITORY / "tests/history/replay.py"),
        str(directory.resolve()),
        "--repository",
        str(REPOSITORY),
        "--jobs",
        str(jobs),
    ]
    if expected_failures is not None:
        sys.argv.extend(["--expected-failures", str(expected_failures.resolve())])
    try:
        return int(replay.main())
    finally:
        sys.argv = original


def append_cases(source: Path, destination: Path, version: str, revision: str) -> int:
    pending = []
    for manifest_path, manifest in cases(
        source,
        version=version,
        revision=revision,
        environments=["local"],
    ):
        if manifest["workflow_environment"] != "local":
            raise ValueError(
                f"Only local-server histories can be published: {manifest_path}"
            )
        folder = manifest_path.parent
        if manifest["history"] != "history.json":
            raise ValueError(f"Unexpected history path: {manifest_path}")
        allowed = {"manifest.json", "history.json"}
        storage = manifest.get("in_memory_storage")
        if storage:
            if storage["version"] != 1:
                raise ValueError("Unsupported storage snapshot version")
            for claims in storage["drivers"].values():
                for entry in claims.values():
                    checksum = entry["sha256"]
                    name = f"payloads/{checksum}.payload"
                    if not FINGERPRINT.fullmatch(checksum) or entry["file"] != name:
                        raise ValueError(f"Invalid payload reference: {manifest_path}")
                    payload = folder / name
                    if hashlib.sha256(payload.read_bytes()).hexdigest() != checksum:
                        raise ValueError(f"Payload checksum mismatch: {payload}")
                    allowed.add(name)
        actual = set()
        for path in folder.rglob("*"):
            if path.is_symlink():
                raise ValueError(f"Symlinks are not corpus data: {path}")
            if path.is_file():
                actual.add(path.relative_to(folder).as_posix())
        if actual != allowed:
            raise ValueError(f"Unexpected or missing case files: {folder}")
        target_folder = destination / folder.relative_to(source)
        if not target_folder.resolve().is_relative_to(destination.resolve()):
            raise ValueError(f"Destination escapes corpus: {target_folder}")
        if target_folder.exists():
            if target_folder.is_symlink():
                raise ValueError(f"Symlink at existing case: {target_folder}")
            existing = json.loads((target_folder / "manifest.json").read_text())
            identity = (
                "schema_version",
                "sdk_version",
                "source_revision",
                "test_id",
                "replay_factory",
                "workflow_environment",
                "normalization_version",
                "fingerprint",
            )
            if any(existing[key] != manifest[key] for key in identity):
                raise ValueError(f"Conflicting existing case identity: {target_folder}")
            # A new run can have different raw IDs/timestamps but the same
            # normalized fingerprint. Keep the first representative immutable.
            continue
        for name in sorted(allowed):
            path = folder / name
            target = destination / path.relative_to(source)
            if not target.resolve().is_relative_to(destination.resolve()):
                raise ValueError(f"Destination escapes corpus: {target}")
            if target.exists():
                if target.read_bytes() != path.read_bytes():
                    raise ValueError(f"Refusing to modify an existing case: {target}")
            else:
                pending.append((path, target))
    # Preflight every case before changing the publication checkout.
    for path, target in pending:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)
    return len(pending)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    ref = commands.add_parser("ref")
    ref.add_argument(
        "--file", type=Path, default=REPOSITORY / ".github/history-corpus-revision"
    )
    ref.add_argument("--github-output", type=Path)
    check = commands.add_parser("check")
    check.add_argument("directory", type=Path)
    check.add_argument("--version")
    check.add_argument("--source-revision")
    check.add_argument("--environment", action="append")
    fetch = commands.add_parser("fetch-sources")
    fetch.add_argument("directory", type=Path)
    fetch.add_argument("--repository", type=Path, default=REPOSITORY)
    wheel = commands.add_parser("wheel-tests")
    wheel.add_argument("--version", required=True)
    wheel.add_argument("arguments", nargs=argparse.REMAINDER)
    verify = commands.add_parser("verify-wheel")
    verify.add_argument("--version", required=True)
    replay = commands.add_parser("wheel-replay")
    replay.add_argument("directory", type=Path)
    replay.add_argument("--version", required=True)
    replay.add_argument("--jobs", type=int, default=4)
    replay.add_argument("--expected-failures", type=Path)
    append = commands.add_parser("append")
    append.add_argument("source", type=Path)
    append.add_argument("destination", type=Path)
    append.add_argument("--version", required=True)
    append.add_argument("--source-revision", required=True)
    args = parser.parse_args()
    if args.command == "ref":
        value = corpus_ref(args.file)
        if args.github_output:
            with args.github_output.open("a") as output:
                print(f"sha={value}", file=output)
        print(value)
    elif args.command == "check":
        cases(
            args.directory,
            version=args.version,
            revision=args.source_revision,
            environments=args.environment,
        )
    elif args.command == "fetch-sources":
        fetch_sources(args.directory, args.repository)
    elif args.command == "wheel-tests":
        return wheel_tests(
            args.version,
            args.arguments[1:] if args.arguments[:1] == ["--"] else args.arguments,
        )
    elif args.command == "verify-wheel":
        verify_wheel(args.version)
    elif args.command == "wheel-replay":
        return wheel_replay(
            args.version, args.directory, args.jobs, args.expected_failures
        )
    elif args.command == "append":
        print(
            f"Added {append_cases(args.source, args.destination, args.version, args.source_revision)} files"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
