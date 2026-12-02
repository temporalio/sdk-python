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
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from collections import defaultdict, deque
from collections.abc import AsyncIterator, Iterable, Iterator
from itertools import chain
from pathlib import Path
from typing import Any


def has_replayable_workflow_task(events: Iterable[Any]) -> bool:
    return any(
        event.HasField("workflow_task_completed_event_attributes") for event in events
    )


async def _replay(source: Path, manifests: list[Path], sdk_path: Path) -> int:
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
                print(f"SKIP {path}: no completed workflow tasks", flush=True)
                unreported.remove(path)
                continue
            yield path, history

    async def history_iterator(
        cases: Iterable[tuple[Path, temporalio.client.WorkflowHistory]],
        pending: dict[tuple[str, str], deque[Path]],
    ) -> AsyncIterator[temporalio.client.WorkflowHistory]:
        for path, history in cases:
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
        try:
            module, name = reference.split(":", 1)
            factory: Any = importlib.import_module(module)
            for part in name.split("."):
                factory = getattr(factory, part)
            replayer = factory()
            if not isinstance(replayer, temporalio.worker.Replayer):
                raise TypeError("Replay factory must return a Replayer")
        except Exception as err:  # noqa: BLE001 - factories can raise arbitrary errors
            for path, _ in chain((first,), histories):
                print(f"FAIL load {path}: {err}", flush=True)
                failures += 1
            continue

        pending: dict[tuple[str, str], deque[Path]] = defaultdict(deque)
        try:
            # One session amortizes worker and sandbox registration across all
            # histories using this exact committed replay configuration.
            async with replayer.workflow_replay_iterator(
                history_iterator(chain((first,), histories), pending)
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
                    if result.replay_failure:
                        print(
                            f"FAIL replay {path}: {result.replay_failure}", flush=True
                        )
                        failures += 1
                    else:
                        print(f"PASS {path}", flush=True)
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


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument(
        "--repository",
        type=Path,
        default=Path(__file__).resolve().parents[2],
        help="SDK Git repository containing the recorded commits (defaults to this checkout)",
    )
    parser.add_argument("--source", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--sdk-path", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.source:
        manifests = [Path(path) for path in json.load(sys.stdin)]
        return asyncio.run(_replay(args.source, manifests, args.sdk_path))

    import temporalio
    from tests.history.corpus import SCHEMA_VERSION

    directory = args.directory.resolve()
    groups: dict[str, list[Path]] = defaultdict(list)
    for path in sorted(directory.glob("*/*/*/manifest.json")):
        manifest = json.loads(path.read_text())
        if manifest["schema_version"] != SCHEMA_VERSION:
            parser.error(f"Unsupported manifest schema: {path}")
        groups[manifest["source_revision"]].append(path)
    if not groups:
        parser.error(f"No replay cases found in {directory}")
    failed = False
    for revision, manifests in groups.items():
        with tempfile.TemporaryDirectory(
            prefix="temporal-history-replay-"
        ) as temporary:
            source = Path(temporary)
            try:
                _materialize_sources(args.repository, revision, source)
            except (ValueError, subprocess.CalledProcessError) as err:
                parser.error(f"Unable to load SDK commit {revision}: {err}")
            # A fresh interpreter per commit prevents cached tests.* modules from
            # selecting workflow code belonging to a different SDK revision.
            result = subprocess.run(
                [
                    sys.executable,
                    str(Path(__file__).resolve()),
                    str(directory),
                    "--source",
                    str(source),
                    "--sdk-path",
                    str(Path(temporalio.__file__).resolve().parent.parent),
                ],
                cwd=source,
                check=False,
                input=json.dumps([str(path) for path in manifests]),
                text=True,
            )
            failed |= result.returncode != 0
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
