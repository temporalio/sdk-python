from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import temporalio
from tests.history.corpus import SCHEMA_VERSION, _publish_directory, canonical_json

_FACTORY = """
from datetime import timedelta
from pathlib import Path
import temporalio
from temporalio import workflow
from temporalio.worker import Replayer

@workflow.defn(name="SayHelloWorkflow")
class CommittedWorkflow:
    @workflow.run
    async def run(self, params: dict) -> str:
        return await workflow.execute_activity(
            "say_hello", params["name"], schedule_to_close_timeout=timedelta(seconds=60))

def make_replayer():
    assert f"REVISION_LABEL = {REVISION_LABEL!r}" in Path("tests/committed.py").read_text()
    print("REVISION", REVISION_LABEL, "SDK", temporalio.__version__)
    return Replayer(workflows=[CommittedWorkflow])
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


def _add_case(directory: Path, revision: str, *, failure: str = "") -> None:
    reference = (
        "tests.committed:missing"
        if failure == "load"
        else "tests.committed:make_replayer"
    )
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "source_revision": revision,
        "replay_factory": reference,
        "workflow_id": "workflow",
        "history": "history.json",
    }
    _publish_directory(
        directory / "1.0" / "recipe" / revision,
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


def test_history_replay_rejects_snapshot_schema(tmp_path: Path) -> None:
    _publish_directory(
        tmp_path / "1.0" / "recipe" / "case",
        {"manifest.json": canonical_json({"schema_version": 1}).encode()},
    )
    result = _run(tmp_path, tmp_path)
    assert result.returncode == 2
    assert "Unsupported manifest schema" in result.stderr
