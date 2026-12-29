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


def check_fresh(directory: Path, *, version: str | None, revision: str) -> None:
    manifests = cases(
        directory, version=version, revision=revision, environments=["local"]
    )
    actual = set()
    for path, manifest in manifests:
        if manifest["workflow_environment"] != "local":
            raise ValueError(f"Fresh replay requires local-server histories: {path}")
        actual.add((manifest["test_id"], path.parent.relative_to(directory).as_posix()))

    report = json.loads((directory / "export-report.json").read_text())
    if report["version"] != 2:
        raise ValueError("Unsupported fresh history export report")
    enrolled = set(report["enrolled"])
    outcomes = report["outcomes"]
    if not enrolled or enrolled != outcomes.keys():
        raise ValueError(
            f"Fresh history enrollment mismatch: missing {sorted(enrolled - outcomes.keys())}, "
            f"unexpected {sorted(outcomes.keys() - enrolled)}"
        )

    reported = set()
    candidates = 0
    dispositions: Counter[str] = Counter()
    for test_id, outcome in outcomes.items():
        if outcome["status"] == "skipped":
            dispositions["skipped"] += 1
            continue
        if outcome["status"] != "passed":
            raise ValueError(
                f"Missing successful export outcome for {test_id}: {outcome}"
            )
        paths = outcome["cases"]
        unprocessed, excluded = outcome["unprocessed"], outcome["excluded"]
        if (
            min(unprocessed, excluded) < 0
            or len(paths) + unprocessed + excluded != outcome["executions"]
        ):
            raise ValueError(f"Unaccounted workflow executions for {test_id}")
        if paths:
            dispositions["produced"] += 1
        elif unprocessed or excluded:
            dispositions["non-replayable or excluded"] += 1
        else:
            reason = outcome.get("no_start_reason")
            if not isinstance(reason, str) or not reason.strip():
                raise ValueError(f"No workflow executions observed for {test_id}")
            dispositions["no observed executions"] += 1
        candidates += len(paths)
        reported.update((test_id, path) for path in paths)

    if actual != reported:
        raise ValueError(
            f"Fresh history manifest mismatch: missing {sorted(reported - actual)}, "
            f"unexpected {sorted(actual - reported)}"
        )
    counts = report["counts"]
    if (
        counts.get("candidates", 0) != candidates
        or counts.get("retained", 0) != len(actual)
        or counts.get("exact_duplicates", 0) != candidates - len(actual)
    ):
        raise ValueError("Fresh history report counts do not match manifest inventory")
    print(f"Accounted for {len(enrolled)} export-enrolled tests: {dict(dispositions)}")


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
    version: str,
    directory: Path,
    jobs: int,
    expected_failures: Path | None = None,
    *,
    require_all: bool = False,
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
    if require_all:
        sys.argv.append("--require-all")
    try:
        return int(replay.main())
    finally:
        sys.argv = original


def append_cases(source: Path, destination: Path, version: str, revision: str) -> int:
    pending = []
    plan_path = source / "deduplication.json"
    duplicates = {}
    if plan_path.exists():
        plan = json.loads(plan_path.read_text())
        # Old plans can omit cases without a result from the Core comparator.
        if plan.get("version") != 2 or not isinstance(plan.get("duplicates"), dict):
            raise ValueError("Unsupported deduplication plan")
        duplicates = plan["duplicates"]
    retained: set[str] = set()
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
        relative = folder.relative_to(source).as_posix()
        decision = duplicates.get(relative)
        if decision:
            if case_digest(folder) != decision["digest"]:
                raise ValueError(f"Deduplication input changed: {folder}")
            representative = decision["representative"]
            origin = representative["origin"]
            if origin not in {"source", "baseline"}:
                raise ValueError("Invalid deduplication origin")
            parts = Path(representative["path"]).parts
            if (
                len(parts) != 3
                or parts[0] in {".", ".."}
                or not FINGERPRINT.fullmatch(parts[1])
                or not FINGERPRINT.fullmatch(parts[2])
            ):
                raise ValueError("Invalid deduplication representative")
            root = source if origin == "source" else destination
            previous = root.joinpath(*parts)
            if not previous.resolve().is_relative_to(root.resolve()):
                raise ValueError("Deduplication representative escapes corpus")
            if origin == "source" and representative["path"] not in retained:
                raise ValueError("Deduplication representative is not retained")
            if previous.is_dir() and case_digest(previous) == representative["digest"]:
                # Baseline removal/change invalidates only this optimization.
                # The already validated fresh case is kept instead.
                continue
        retained.add(relative)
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


def case_digest(folder: Path) -> str:
    files = {}
    for path in sorted(folder.rglob("*")):
        if path.is_symlink():
            raise ValueError(f"Symlinks are not corpus data: {path}")
        if path.is_file():
            files[path.relative_to(folder).as_posix()] = hashlib.sha256(
                path.read_bytes()
            ).hexdigest()
    canonical = json.dumps(files, sort_keys=True, indent=2, ensure_ascii=True) + "\n"
    return hashlib.sha256(canonical.encode()).hexdigest()


def wheel_deduplication(
    version: str, source: Path, baseline: Path, executable: Path
) -> None:
    verify_wheel(version)
    sys.path.insert(0, str(REPOSITORY))
    module = importlib.import_module("tests.history.dedup")
    module.publication_plan(
        REPOSITORY,
        source.resolve(),
        baseline.resolve(),
        source / "deduplication.json",
        executable,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    ref = commands.add_parser("ref")
    ref.add_argument(
        "--file", type=Path, default=REPOSITORY / "tests/history/corpus-ref"
    )
    ref.add_argument("--github-output", type=Path)
    check = commands.add_parser("check")
    check.add_argument("directory", type=Path)
    check.add_argument("--version")
    check.add_argument("--source-revision")
    check.add_argument("--environment", action="append")
    check.add_argument(
        "--fresh", action="store_true", help="Require a local export report"
    )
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
    replay.add_argument("--require-all", action="store_true")
    append = commands.add_parser("append")
    append.add_argument("source", type=Path)
    append.add_argument("destination", type=Path)
    append.add_argument("--version", required=True)
    append.add_argument("--source-revision", required=True)
    deduplication = commands.add_parser("deduplication-plan")
    deduplication.add_argument("source", type=Path)
    deduplication.add_argument("--baseline", type=Path, required=True)
    deduplication.add_argument("--version", required=True)
    deduplication.add_argument("--core-history", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "ref":
        value = corpus_ref(args.file)
        if args.github_output:
            with args.github_output.open("a") as output:
                print(f"sha={value}", file=output)
        print(value)
    elif args.command == "check":
        if args.fresh:
            if not args.source_revision or args.environment:
                check.error(
                    "--fresh requires --source-revision and checks local histories"
                )
            check_fresh(
                args.directory, version=args.version, revision=args.source_revision
            )
        else:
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
            args.version,
            args.directory,
            args.jobs,
            args.expected_failures,
            require_all=args.require_all,
        )
    elif args.command == "append":
        print(
            f"Added {append_cases(args.source, args.destination, args.version, args.source_revision)} files"
        )
    elif args.command == "deduplication-plan":
        wheel_deduplication(args.version, args.source, args.baseline, args.core_history)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
