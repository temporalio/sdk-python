"""Replay a local corpus with the installed SDK and committed SDK test sources.

Run with ``python -m tests.history.replay DIRECTORY``. Only replay
trusted corpora: their factories execute Python code from recorded SDK commits.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import io
import json
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from collections import defaultdict, deque
from collections.abc import AsyncIterator, Callable, Iterable, Iterator
from contextlib import ExitStack
from functools import partial
from itertools import chain
from pathlib import Path
from typing import Any

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import Version


def has_replayable_workflow_task(events: Iterable[Any]) -> bool:
    return any(
        event.HasField("workflow_task_completed_event_attributes") for event in events
    )


def _load_expected_failures(path: Path, directory: Path) -> dict[Path, dict[str, str]]:
    import temporalio

    policy = json.loads(path.read_text())
    if not isinstance(policy, dict) or policy.get("version") != 1:
        raise ValueError("Unsupported expected-failure policy version")
    entries = policy.get("expected_failures")
    if not isinstance(entries, list):
        raise ValueError("Expected a list of expected failures")
    entries = list(entries)
    loads = policy.get("expected_load_failures", [])
    if not isinstance(loads, list):
        raise ValueError("Expected a list of expected load failures")
    for group in loads:
        if (
            not isinstance(group, dict)
            or set(group) - {"python", "sdk"}
            != {
                "cases",
                "exception_type",
                "message",
                "reason",
            }
            or not isinstance(group["cases"], list)
            or not group["cases"]
        ):
            raise ValueError(
                "Expected load failures require explicit cases and an exact error"
            )
        entries.extend(
            {
                **{key: value for key, value in group.items() if key != "cases"},
                "case": case,
                "phase": "load",
            }
            for case in group["cases"]
        )
    fields = {"case", "message", "reason"}
    active = {}
    seen = set()
    runtime = Version(platform.python_version())
    sdk = Version(temporalio.__version__)
    for entry in entries:
        typed = (
            isinstance(entry, dict)
            and isinstance(entry.get("phase"), str)
            and entry["phase"] in {"load", "replay"}
        )
        required = fields | {"phase", "exception_type"} if typed else fields
        if (
            not isinstance(entry, dict)
            or set(entry) - {"python", "sdk"} != required
            or any(
                not isinstance(value, str) or not value.strip()
                for value in entry.values()
            )
        ):
            raise ValueError(
                "Each expected failure needs exact case/error and reason fields"
            )
        case = Path(entry["case"])
        if (
            case.is_absolute()
            or len(case.parts) != 4
            or any(part in {".", ".."} for part in case.parts)
            or "\\" in entry["case"]
            or case.as_posix() != entry["case"]
            or case.name != "manifest.json"
        ):
            raise ValueError(f"Invalid expected-failure identity: {entry['case']}")
        ranges = {}
        for field, label in (("python", "Python"), ("sdk", "SDK")):
            if field in entry:
                try:
                    ranges[field] = SpecifierSet(entry[field])
                except InvalidSpecifier as error:
                    raise ValueError(
                        f"Invalid {label} version range: {entry[field]}"
                    ) from error
        prefix = "[TMPRL1100] Nondeterminism error: "
        if typed:
            if not re.fullmatch(
                r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+", entry["exception_type"]
            ):
                raise ValueError(
                    "Typed expected failures require a qualified exception type"
                )
        elif (
            not entry["message"].startswith(prefix)
            or not entry["message"][len(prefix) :].strip()
        ):
            raise ValueError(
                "Expected failures require a specific nondeterminism message"
            )
        resolved = (directory / case).resolve()
        if not resolved.is_relative_to(directory.resolve()) or not resolved.is_file():
            raise ValueError(
                f"Expected failure references a missing corpus case: {case}"
            )
        key = (entry["case"], str(ranges.get("python")), str(ranges.get("sdk")))
        if key in seen:
            raise ValueError(f"Duplicate expected failure: {case}")
        seen.add(key)
        if all(
            field not in ranges or ranges[field].contains(version, prereleases=True)
            for field, version in (("python", runtime), ("sdk", sdk))
        ):
            if resolved in active:
                raise ValueError(
                    f"Overlapping expected failures for Python {runtime}, SDK {sdk}: {case}"
                )
            active[resolved] = entry
    return active


def _report_replay_result(
    path: Path,
    failure: Exception | None,
    expected: dict[Path, dict[str, str]],
) -> int:
    import temporalio.workflow

    rule = expected.get(path)
    if rule is not None:
        if rule.get("phase") == "load":
            print(
                f"XPASS load {path}: source is now loadable; review expected failure: "
                f"{rule['reason']}",
                flush=True,
            )
            if failure is not None:
                print(f"FAIL replay {path}: {failure}", flush=True)
            return 1
        if failure is None:
            print(
                f"XPASS {path}: remove or review expected failure: {rule['reason']}",
                flush=True,
            )
            return 1
        matches = (
            (
                f"{type(failure).__module__}.{type(failure).__qualname__}"
                == rule["exception_type"]
                and str(failure).startswith(rule["message"])
            )
            if "exception_type" in rule
            else (
                isinstance(failure, temporalio.workflow.NondeterminismError)
                and rule["message"] in str(failure)
            )
        )
        if matches:
            print(f"XFAIL {path}: {rule['message']} ({rule['reason']})", flush=True)
            return 0
    if failure is not None:
        print(f"FAIL replay {path}: {failure}", flush=True)
        return 1
    print(f"PASS {path}", flush=True)
    return 0


def _report_load_failure(
    path: Path, failure: Exception, expected: dict[Path, dict[str, str]]
) -> int:
    rule = expected.get(path)
    error_type = f"{type(failure).__module__}.{type(failure).__qualname__}"
    if (
        rule is not None
        and rule.get("phase") == "load"
        and rule["exception_type"] == error_type
        and rule["message"] == str(failure)
    ):
        print(
            f"XFAIL load {path}: {error_type}: {failure} ({rule['reason']})", flush=True
        )
        return 0
    print(f"FAIL load {path}: {failure}", flush=True)
    return 1


async def _replay(
    source: Path,
    manifests: list[Path],
    sdk_path: Path,
    expected: dict[Path, dict[str, str]] | None = None,
    *,
    require_all: bool = False,
) -> int:
    # Import the candidate SDK before making the old commit's tests importable.
    sys.path.insert(0, str(sdk_path))
    import temporalio.client
    import temporalio.worker

    sys.path.insert(0, str(source))
    failures = 0
    groups: dict[str, list[tuple[Path, dict[str, Any]]]] = defaultdict(list)
    for path in manifests:
        try:
            manifest = json.loads(path.read_text())
            groups[manifest["replay_factory"]].append((path, manifest))
        except Exception as err:  # noqa: BLE001 - report each invalid case
            print(f"FAIL load {path}: {err}", flush=True)
            failures += 1

    def read_histories(
        cases: list[tuple[Path, dict[str, Any]]],
        unreported: set[Path],
    ) -> Iterator[tuple[Path, temporalio.client.WorkflowHistory]]:
        nonlocal failures
        for path, manifest in cases:
            try:
                history = temporalio.client.WorkflowHistory.from_json(
                    manifest["workflow_id"],
                    (path.parent / manifest["history"]).read_text(),
                )
            except Exception as err:  # noqa: BLE001 - continue with valid histories
                print(f"FAIL replay {path}: {err}", flush=True)
                failures += 1
                unreported.remove(path)
                continue
            if not has_replayable_workflow_task(history.events):
                if require_all or (expected and path in expected):
                    reason = (
                        "fresh export has"
                        if require_all
                        else "expected-failure case has"
                    )
                    print(
                        f"FAIL replay {path}: {reason} no completed workflow tasks",
                        flush=True,
                    )
                    failures += 1
                else:
                    print(f"SKIP {path}: no completed workflow tasks", flush=True)
                unreported.remove(path)
                continue
            yield path, history

    async def history_iterator(
        cases: Iterable[tuple[Path, temporalio.client.WorkflowHistory]],
        pending: dict[tuple[str, str], deque[Path]],
        unreported: set[Path],
        before_history: Callable[[Path], None] | None,
    ) -> AsyncIterator[temporalio.client.WorkflowHistory]:
        nonlocal failures
        for path, history in cases:
            if before_history:
                try:
                    before_history(path)
                except Exception as err:  # noqa: BLE001 - validate other cases
                    print(f"FAIL replay {path}: {err}", flush=True)
                    unreported.remove(path)
                    failures += 1
                    continue
            # Prefix/reset cases can share execution IDs. Keep their file
            # identities in input order rather than overwriting a run-ID map.
            pending[(history.workflow_id, history.run_id)].append(path)
            yield history

    for reference, cases in groups.items():
        unreported = {path for path, _ in cases}
        histories = read_histories(cases, unreported)
        first = next(histories, None)
        if first is None:
            continue
        before_history = None
        try:
            module, name = reference.split(":", 1)
            factory: Any = importlib.import_module(module)
            for part in name.split("."):
                factory = getattr(factory, part)
            if any("in_memory_storage" in manifest for _, manifest in cases):
                # Import after selecting committed test sources. The driver
                # class must be the one those factories instantiate.
                from tests.history.in_memory_storage import capture_drivers

                with capture_drivers() as drivers:
                    replayer = factory()
                before_history = partial(
                    drivers.restore_case,
                    manifests=dict(cases),
                    baseline=drivers.snapshot(),
                )
            else:
                replayer = factory()
            if not isinstance(replayer, temporalio.worker.Replayer):
                raise TypeError("Replay factory must return a Replayer")
        except Exception as err:  # noqa: BLE001 - factories can raise arbitrary errors
            for path, _ in chain((first,), histories):
                failures += _report_load_failure(path, err, expected or {})
            continue

        pending: dict[tuple[str, str], deque[Path]] = defaultdict(deque)
        try:
            # One session amortizes worker and sandbox registration across all
            # histories using this exact committed replay configuration.
            async with replayer.workflow_replay_iterator(
                history_iterator(
                    chain((first,), histories), pending, unreported, before_history
                )
            ) as results:
                async for result in results:
                    key = (result.history.workflow_id, result.history.run_id)
                    paths = pending.get(key)
                    if not paths:
                        raise RuntimeError(
                            f"Replay returned an unknown execution: {key}"
                        )
                    path = paths.popleft()
                    if not paths:
                        del pending[key]
                    unreported.remove(path)
                    failures += _report_replay_result(
                        path, result.replay_failure, expected or {}
                    )
            if unreported:
                raise RuntimeError("Replay stream ended before reporting every history")
        except Exception as err:  # noqa: BLE001 - continue with other configurations
            if not unreported:
                print(f"FAIL session {reference}: {err}", flush=True)
                failures += 1
            for path in sorted(unreported):
                print(f"FAIL replay {path}: replay stream aborted: {err}", flush=True)
                failures += 1
    return int(failures > 0)


def _materialize_sources(repository: Path, revision: str, source: Path) -> None:
    from tests.history.corpus import TEST_SOURCE_PATHS

    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", revision):
        raise ValueError(f"Expected a full SDK commit ID, got {revision!r}")
    resolved = subprocess.check_output(
        ["git", "rev-parse", "--verify", f"{revision}^{{commit}}"],
        cwd=repository,
        text=True,
        stderr=subprocess.PIPE,
    ).strip()
    if resolved != revision:
        raise ValueError(f"Not an SDK commit ID: {revision}")
    paths = subprocess.check_output(
        ["git", "ls-tree", "--name-only", revision, "--", *TEST_SOURCE_PATHS],
        cwd=repository,
        text=True,
    ).splitlines()
    if "tests" not in paths:
        raise ValueError(f"No SDK tests at commit {revision}")
    data = subprocess.check_output(
        ["git", "archive", "--format=tar", revision, "--", *paths], cwd=repository
    )
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        for member in archive:
            if member.isdir():
                continue
            path = source / member.name
            if not member.isfile() or not path.resolve().is_relative_to(
                source.resolve()
            ):
                raise ValueError(f"Unsupported SDK source archive entry: {member.name}")
            contents = archive.extractfile(member)
            assert contents is not None
            path.parent.mkdir(parents=True, exist_ok=True)
            with contents, path.open("wb") as target:
                shutil.copyfileobj(contents, target)
            path.chmod(member.mode & 0o777)


def _shard_manifests(
    cases: list[tuple[Path, dict[str, Any]]], jobs: int
) -> list[tuple[int, list[Path]]]:
    factories: dict[str, list[Path]] = defaultdict(list)
    workflow_types: dict[str, set[str]] = defaultdict(set)
    for path, manifest in cases:
        reference = manifest["replay_factory"]
        factories[reference].append(path)
        workflow_types[reference].add(manifest.get("workflow_type", ""))
    shards: list[tuple[int, list[Path]]] = [
        (0, []) for _ in range(min(jobs, len(factories)))
    ]
    weighted = [
        (len(paths) + len(workflow_types[reference]), reference, paths)
        for reference, paths in factories.items()
    ]
    # Approximate both per-history sandbox execution and registration costs.
    # Keeping a factory together avoids repeating its registration preparation.
    for weight, _, paths in sorted(weighted, reverse=True):
        index = min(range(len(shards)), key=lambda index: shards[index][0])
        load, manifests = shards[index]
        manifests.extend(paths)
        shards[index] = (load + weight, manifests)
    return shards


async def _run_shards(
    shards: list[tuple[int, Path, list[Path]]],
    *,
    directory: Path,
    sdk_path: Path,
    jobs: int,
    expected: dict[Path, dict[str, str]] | None = None,
    require_all: bool = False,
) -> int:
    semaphore = asyncio.Semaphore(jobs)

    async def run(source: Path, manifests: list[Path]) -> int:
        async with semaphore:
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                str(Path(__file__).resolve()),
                str(directory),
                "--source",
                str(source),
                "--sdk-path",
                str(sdk_path),
                cwd=source,
                stdin=asyncio.subprocess.PIPE,
            )
            try:
                await process.communicate(
                    json.dumps(
                        {
                            "manifests": [str(path) for path in manifests],
                            "require_all": require_all,
                            "expected_failures": {
                                str(path): expected[path]
                                for path in manifests
                                if expected and path in expected
                            },
                        }
                    ).encode()
                )
            finally:
                if process.returncode is None:
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass
                    await process.wait()
            if process.returncode:
                print(
                    f"FAIL worker {process.pid}: exited with status {process.returncode}",
                    file=sys.stderr,
                    flush=True,
                )
            return int(process.returncode != 0)

    tasks = [
        asyncio.create_task(run(source, manifests))
        for _, source, manifests in sorted(
            shards, key=lambda shard: shard[0], reverse=True
        )
    ]
    try:
        return int(any(await asyncio.gather(*tasks)))
    finally:
        # Also reap active children before their source directories are removed
        # when interrupted or when another worker cannot be started.
        for task in tasks:
            if not task.done() and not task.cancelling():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument(
        "--jobs",
        type=int,
        default=1,
        metavar="N",
        help="Maximum concurrent replay processes (default: 1)",
    )
    parser.add_argument(
        "--repository",
        type=Path,
        default=Path(__file__).resolve().parents[2],
        help="SDK Git repository containing the recorded commits (defaults to this checkout)",
    )
    parser.add_argument(
        "--expected-failures",
        type=Path,
        help="Explicit reviewed policy for known case/runtime/error combinations (default: strict)",
    )
    parser.add_argument("--source", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--sdk-path", type=Path, help=argparse.SUPPRESS)
    parser.add_argument(
        "--require-all",
        action="store_true",
        help="Fail if any history would be skipped",
    )
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error("--jobs must be a positive integer")
    if args.require_all and args.expected_failures:
        parser.error("--require-all cannot be combined with an expected-failure policy")
    if args.source:
        request = json.load(sys.stdin)
        manifests = [Path(path) for path in request["manifests"]]
        expected = {
            Path(path): rule for path, rule in request["expected_failures"].items()
        }
        return asyncio.run(
            _replay(
                args.source,
                manifests,
                args.sdk_path,
                expected,
                require_all=request["require_all"],
            )
        )

    import temporalio
    from tests.history.corpus import SCHEMA_VERSION

    directory = args.directory.resolve()
    expected = {}
    if args.expected_failures:
        try:
            expected = _load_expected_failures(args.expected_failures, directory)
        except (ValueError, OSError) as err:
            parser.error(f"Invalid expected-failure policy: {err}")
        print(
            f"Using {len(expected)} expected failures for "
            f"Python {platform.python_version()}",
            flush=True,
        )
    groups: dict[str, list[tuple[Path, dict[str, Any]]]] = defaultdict(list)
    for path in sorted(directory.glob("*/*/*/manifest.json")):
        manifest = json.loads(path.read_text())
        if manifest["schema_version"] != SCHEMA_VERSION:
            parser.error(f"Unsupported manifest schema: {path}")
        groups[manifest["source_revision"]].append((path, manifest))
    if not groups:
        parser.error(f"No replay cases found in {directory}")
    with ExitStack() as stack:
        shards: list[tuple[int, Path, list[Path]]] = []
        for revision, cases in groups.items():
            source = Path(
                stack.enter_context(
                    tempfile.TemporaryDirectory(prefix="temporal-history-replay-")
                )
            )
            try:
                _materialize_sources(args.repository, revision, source)
            except (ValueError, subprocess.CalledProcessError) as err:
                parser.error(f"Unable to load SDK commit {revision}: {err}")
            # Shards never mix commits: cached tests.* imports must not select
            # workflow code from a different revision.
            shards.extend(
                (weight, source, manifests)
                for weight, manifests in _shard_manifests(cases, args.jobs)
            )
        return asyncio.run(
            _run_shards(
                shards,
                directory=directory,
                sdk_path=Path(temporalio.__file__).resolve().parent.parent,
                jobs=args.jobs,
                expected=expected,
                require_all=args.require_all,
            )
        )


if __name__ == "__main__":
    sys.exit(main())
