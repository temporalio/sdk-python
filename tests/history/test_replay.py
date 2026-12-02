from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import temporalio
from tests.history.corpus import SCHEMA_VERSION, _publish_directory, canonical_json

_FACTORY = """
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
import temporalio
from temporalio import workflow
from temporalio.worker import Replayer

@workflow.defn(name="SayHelloWorkflow")
class CommittedWorkflow:
    def __init__(self):
        self.runs = 0

    @workflow.run
    async def run(self, params: dict) -> str:
        self.runs += 1
        assert self.runs == 1, "Workflow instances must not leak across histories"
        if params.get("skip_activity"):
            return "unexpected"
        return await workflow.execute_activity(
            "say_hello", params["name"], schedule_to_close_timeout=timedelta(seconds=60))

class CountingReplayer(Replayer):
    @asynccontextmanager
    async def workflow_replay_iterator(self, histories):
        print("SESSION", REVISION_LABEL)
        async with super().workflow_replay_iterator(histories) as results:
            yield results

def make_replayer():
    assert f"REVISION_LABEL = {REVISION_LABEL!r}" in Path("tests/committed.py").read_text()
    print("REVISION", REVISION_LABEL, "SDK", temporalio.__version__)
    return CountingReplayer(workflows=[CommittedWorkflow])
"""


def _git(repository: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", *args],
        cwd=repository,
        env={
            **os.environ,
            "GIT_EDITOR": "true",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.invalid",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.invalid",
        },
        text=True,
    ).strip()


def _commit(repository: Path, label: str, *, failure: str = "") -> str:
    if not repository.exists():
        (repository / "tests").mkdir(parents=True)
        (repository / "tests/__init__.py").write_text("")
        (repository / "temporalio").mkdir()
        (repository / "temporalio/__init__.py").write_text(
            'raise AssertionError("The old SDK must not be imported")\n'
        )
        _git(repository, "init", "--quiet")
    code = _FACTORY
    if failure == "replay":
        code = code.replace(
            "return await workflow.execute_activity(\n"
            '            "say_hello", params["name"], schedule_to_close_timeout=timedelta(seconds=60))',
            'return "unexpected"',
        )
    (repository / "tests/committed.py").write_text(
        f"REVISION_LABEL = {label!r}\n" + code
    )
    _git(repository, "add", ".")
    _git(repository, "commit", "--quiet", "-m", f"Add {label} test factory")
    return _git(repository, "rev-parse", "HEAD")


def _add_case(
    directory: Path,
    revision: str,
    *,
    failure: str = "",
    case_id: str | None = None,
    factory: str = "make_replayer",
) -> None:
    reference = (
        "tests.committed:missing" if failure == "load" else f"tests.committed:{factory}"
    )
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "source_revision": revision,
        "replay_factory": reference,
        "workflow_id": "workflow",
        "history": "history.json",
    }
    _publish_directory(
        directory / "1.0" / "recipe" / (case_id or revision),
        {
            "manifest.json": canonical_json(manifest).encode(),
            "history.json": (
                Path(__file__).parents[1] / "worker/test_replayer_complete_history.json"
            ).read_bytes(),
        },
    )


def _run(directory: Path, repository: Path) -> subprocess.CompletedProcess[str]:
    root = Path(__file__).resolve().parents[2]
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "tests.history.replay",
            str(directory),
            "--repository",
            str(repository),
        ],
        cwd=root,
        env={**os.environ, "PYTHONPATH": str(root)},
        check=False,
        text=True,
        capture_output=True,
        timeout=30,
    )


def test_history_replay_commit_isolation(tmp_path: Path) -> None:
    directory = tmp_path / "corpus"
    repository = tmp_path / "sdk"
    for label in ("first", "second"):
        _add_case(directory, _commit(repository, label))
    (repository / "tests/committed.py").write_text(
        'raise AssertionError("Working-tree test code must not be imported")\n'
    )
    result = _run(directory, repository)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("PASS ") == 2
    for label in ("first", "second"):
        assert f"REVISION {label} SDK {temporalio.__version__}" in result.stdout
    assert not (directory / "sources").exists()


def test_history_replay_reuses_session_without_reusing_workflow_state(
    tmp_path: Path,
) -> None:
    repository = tmp_path / "sdk"
    revision = _commit(repository, "shared")
    directory = tmp_path / "corpus"
    # These deliberately have identical workflow/run IDs and history contents.
    for case_id in ("first", "second", "third"):
        _add_case(directory, revision, case_id=case_id)
    result = _run(directory, repository)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("PASS ") == 3
    assert result.stdout.count("REVISION shared SDK") == 1
    assert result.stdout.count("SESSION shared") == 1


def test_history_replay_continues_after_nondeterminism(tmp_path: Path) -> None:
    repository = tmp_path / "sdk"
    revision = _commit(repository, "mixed")
    directory = tmp_path / "corpus"
    for case_id in ("a-good", "b-bad", "c-good"):
        _add_case(directory, revision, case_id=case_id)
    path = directory / "1.0/recipe/b-bad/history.json"
    history = json.loads(path.read_text())
    payload = history["events"][0]["workflowExecutionStartedEventAttributes"]["input"][
        "payloads"
    ][0]
    params = json.loads(base64.b64decode(payload["data"]))
    params["skip_activity"] = True
    payload["data"] = base64.b64encode(json.dumps(params).encode()).decode()
    path.write_text(json.dumps(history))
    result = _run(directory, repository)
    assert result.returncode == 1, result.stdout + result.stderr
    assert result.stdout.count("PASS ") == 2
    assert result.stdout.count("FAIL replay ") == 1
    assert "FAIL replay " + str(path.with_name("manifest.json")) in result.stdout
    assert result.stdout.count("SESSION mixed") == 1


def test_history_replay_continues_after_invalid_history(tmp_path: Path) -> None:
    repository = tmp_path / "sdk"
    revision = _commit(repository, "invalid")
    directory = tmp_path / "corpus"
    for case_id in ("a-good", "b-bad", "c-good"):
        _add_case(directory, revision, case_id=case_id)
    path = directory / "1.0/recipe/b-bad/history.json"
    path.write_text("invalid JSON")
    result = _run(directory, repository)
    assert result.returncode == 1, result.stdout + result.stderr
    assert result.stdout.count("PASS ") == 2
    assert result.stdout.count("FAIL replay ") == 1
    assert result.stdout.count("SESSION invalid") == 1


def test_history_replay_reports_each_factory_load_failure(tmp_path: Path) -> None:
    repository = tmp_path / "sdk"
    revision = _commit(repository, "load")
    directory = tmp_path / "corpus"
    for case_id in ("a-bad", "b-bad"):
        _add_case(directory, revision, failure="load", case_id=case_id)
    _add_case(directory, revision, case_id="c-good")
    result = _run(directory, repository)
    assert result.returncode == 1, result.stdout + result.stderr
    assert result.stdout.count("FAIL load ") == 2
    assert result.stdout.count("PASS ") == 1


def test_history_replay_reports_unfinished_batch_after_stream_error(
    tmp_path: Path,
) -> None:
    repository = tmp_path / "sdk"
    _commit(repository, "stream")
    with (repository / "tests/committed.py").open("a") as source:
        source.write("""
class BrokenReplayer(Replayer):
    @asynccontextmanager
    async def workflow_replay_iterator(self, histories):
        async def results():
            async for history in histories:
                raise RuntimeError("injected stream failure")
                yield history
        yield results()

def make_broken_replayer():
    return BrokenReplayer(workflows=[CommittedWorkflow])
""")
    _git(repository, "add", ".")
    _git(repository, "commit", "--quiet", "-m", "Add broken stream")
    revision = _git(repository, "rev-parse", "HEAD")
    directory = tmp_path / "corpus"
    for case_id in ("a-bad", "b-bad"):
        _add_case(directory, revision, case_id=case_id, factory="make_broken_replayer")
    _add_case(directory, revision, case_id="c-good")
    result = _run(directory, repository)
    assert result.returncode == 1, result.stdout + result.stderr
    assert result.stdout.count("FAIL replay ") == 2
    assert result.stdout.count("PASS ") == 1
    assert "replay stream aborted: injected stream failure" in result.stdout


def test_history_replay_session_cleanup_error_fails_run(tmp_path: Path) -> None:
    repository = tmp_path / "sdk"
    _commit(repository, "cleanup")
    with (repository / "tests/committed.py").open("a") as source:
        source.write("""
class CleanupReplayer(CountingReplayer):
    @asynccontextmanager
    async def workflow_replay_iterator(self, histories):
        async with super().workflow_replay_iterator(histories) as results:
            yield results
        raise RuntimeError("injected cleanup failure")

def make_cleanup_replayer():
    return CleanupReplayer(workflows=[CommittedWorkflow])
""")
    _git(repository, "add", ".")
    _git(repository, "commit", "--quiet", "-m", "Add broken cleanup")
    revision = _git(repository, "rev-parse", "HEAD")
    directory = tmp_path / "corpus"
    _add_case(directory, revision, case_id="a-cleanup", factory="make_cleanup_replayer")
    _add_case(directory, revision, case_id="b-good")
    result = _run(directory, repository)
    assert result.returncode == 1, result.stdout + result.stderr
    assert result.stdout.count("PASS ") == 2
    assert result.stdout.count("FAIL session ") == 1
    assert "injected cleanup failure" in result.stdout


@pytest.mark.parametrize("failure", ["load", "replay"])
def test_history_replay_failure(tmp_path: Path, failure: str) -> None:
    repository = tmp_path / "sdk"
    revision = _commit(repository, "failure", failure=failure)
    directory = tmp_path / "corpus"
    _add_case(directory, revision, failure=failure)
    result = _run(directory, repository)
    assert result.returncode == 1, result.stdout + result.stderr
    assert f"FAIL {failure} " in result.stdout


def test_history_replay_missing_commit(tmp_path: Path) -> None:
    repository = tmp_path / "sdk"
    _commit(repository, "available")
    directory = tmp_path / "corpus"
    _add_case(directory, "0" * 40)
    result = _run(directory, repository)
    assert result.returncode == 2
    assert "Unable to load SDK commit" in result.stderr


def test_history_replay_empty_corpus(tmp_path: Path) -> None:
    result = _run(tmp_path, tmp_path)
    assert result.returncode == 2
    assert "No replay cases found" in result.stderr


def test_history_replay_skips_unprocessed_start(tmp_path: Path) -> None:
    repository = tmp_path / "sdk"
    revision = _commit(repository, "unprocessed")
    directory = tmp_path / "corpus"
    _add_case(directory, revision)
    path = next(directory.glob("*/*/*/history.json"))
    history = json.loads(path.read_text())
    history["events"] = history["events"][:1]
    path.write_text(json.dumps(history))
    result = _run(directory, repository)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "SKIP " in result.stdout
    assert "no completed workflow tasks" in result.stdout
    assert "PASS " not in result.stdout
    assert "REVISION unprocessed SDK" not in result.stdout


def test_history_replay_rejects_snapshot_schema(tmp_path: Path) -> None:
    _publish_directory(
        tmp_path / "1.0" / "recipe" / "case",
        {"manifest.json": canonical_json({"schema_version": 1}).encode()},
    )
    result = _run(tmp_path, tmp_path)
    assert result.returncode == 2
    assert "Unsupported manifest schema" in result.stderr
