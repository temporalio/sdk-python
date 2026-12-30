from __future__ import annotations

import asyncio
import base64
import importlib
import json
import os
import platform
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

import temporalio
import temporalio.workflow
from tests.history import replay
from tests.history.corpus import SCHEMA_VERSION, _publish_directory, canonical_json

_FACTORY = """
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
import os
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
    print("PROCESS", os.getpid())
    return CountingReplayer(workflows=[CommittedWorkflow])

def make_other_replayer():
    return make_replayer()
"""


def _expected_policy(
    tmp_path: Path,
) -> tuple[Path, Path, Path, dict[str, str]]:
    directory = tmp_path / "corpus"
    relative = "1.0/recipe/case/manifest.json"
    case = directory / relative
    case.parent.mkdir(parents=True)
    case.write_text("{}")
    entry = {
        "case": relative,
        "python": f"=={sys.version_info.major}.{sys.version_info.minor}.*",
        "message": "[TMPRL1100] Nondeterminism error: a specific timer mismatch",
        "reason": "A confirmed runtime-specific compatibility limitation",
    }
    policy = tmp_path / "expected.json"
    policy.write_text(json.dumps({"version": 1, "expected_failures": [entry]}))
    return directory, case, policy, entry


def test_expected_failure_runtime_scope(tmp_path: Path) -> None:
    directory, case, policy, entry = _expected_policy(tmp_path)
    assert replay._load_expected_failures(policy, directory) == {case: entry}
    changed = {**entry, "python": ">=99"}
    policy.write_text(json.dumps({"version": 1, "expected_failures": [changed]}))
    assert replay._load_expected_failures(policy, directory) == {}


@pytest.mark.parametrize(
    "versions,runtime,active",
    [
        (">=3.11,<3.13", "3.11.0", True),
        (">=3.11,<3.13", "3.12.10", True),
        (">=3.11,<3.13", "3.13.0", False),
        ("==3.11.*", "3.11.12", True),
        ("==3.11.*", "3.12.0", False),
        (">=3.11", "3.15.0a1", True),
        (">=3.12", "3.11.12", False),
    ],
)
def test_expected_failure_python_ranges(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    versions: str,
    runtime: str,
    active: bool,
) -> None:
    directory, case, policy, entry = _expected_policy(tmp_path)
    entry["python"] = versions
    policy.write_text(json.dumps({"version": 1, "expected_failures": [entry]}))
    monkeypatch.setattr(platform, "python_version", lambda: runtime)
    assert replay._load_expected_failures(policy, directory) == (
        {case: entry} if active else {}
    )


@pytest.mark.parametrize("runtime", ["3.11.12", "3.13.3", "3.15.0a1"])
def test_expected_failure_without_python_is_unconditional(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runtime: str
) -> None:
    directory, case, policy, entry = _expected_policy(tmp_path)
    del entry["python"]
    policy.write_text(json.dumps({"version": 1, "expected_failures": [entry]}))
    monkeypatch.setattr(platform, "python_version", lambda: runtime)
    assert replay._load_expected_failures(policy, directory) == {case: entry}


@pytest.mark.parametrize(
    "sdk,runtime,active",
    [
        ("1.37.0", "3.11.12", False),
        ("1.38.0", "3.11.12", True),
        ("1.39.0", "3.11.12", True),
        ("1.38.0", "3.12.10", False),
    ],
)
def test_expected_failure_sdk_and_python_scope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sdk: str,
    runtime: str,
    active: bool,
) -> None:
    directory, case, policy, entry = _expected_policy(tmp_path)
    entry.update(sdk=">=1.38.0", python="==3.11.*")
    policy.write_text(json.dumps({"version": 1, "expected_failures": [entry]}))
    monkeypatch.setattr(temporalio, "__version__", sdk)
    monkeypatch.setattr(platform, "python_version", lambda: runtime)
    assert replay._load_expected_failures(policy, directory) == (
        {case: entry} if active else {}
    )


@pytest.mark.parametrize(
    "change",
    [
        {"case": "../recipe/case/manifest.json"},
        {"case": "/absolute/recipe/case/manifest.json"},
        {"case": "1.0/recipe/*/manifest.json"},
        {"case": "1.0/recipe/case/other.json"},
        {"case": "1.0/recipe/missing/manifest.json"},
        {"python": "3.*"},
        {"python": "3.11"},
        {"python": ">=banana"},
        {"python": ""},
        {"sdk": ">=banana"},
        {"sdk": ""},
        {"implementation": "CPython"},
        {"message": ""},
        {"message": "[TMPRL1100] Nondeterminism error: "},
        {"message": "nondeterminism"},
        {"reason": ""},
        {"unknown_field": "typo"},
    ],
)
def test_expected_failure_rejects_invalid_rules(
    tmp_path: Path, change: dict[str, str]
) -> None:
    directory, _, policy, entry = _expected_policy(tmp_path)
    policy.write_text(
        json.dumps({"version": 1, "expected_failures": [{**entry, **change}]})
    )
    with pytest.raises(ValueError):
        replay._load_expected_failures(policy, directory)


@pytest.mark.parametrize(
    "contents",
    [
        {"version": 2, "expected_failures": []},
        {"version": 1, "expected_failures": {}},
    ],
)
def test_expected_failure_rejects_invalid_policy(
    tmp_path: Path, contents: dict[str, Any]
) -> None:
    directory, _, policy, _ = _expected_policy(tmp_path)
    policy.write_text(json.dumps(contents))
    with pytest.raises(ValueError):
        replay._load_expected_failures(policy, directory)


def test_expected_failure_rejects_duplicate_rules(tmp_path: Path) -> None:
    directory, _, policy, entry = _expected_policy(tmp_path)
    policy.write_text(json.dumps({"version": 1, "expected_failures": [entry, entry]}))
    with pytest.raises(ValueError, match="Duplicate"):
        replay._load_expected_failures(policy, directory)


@pytest.mark.parametrize("unconditional", [False, True])
def test_expected_failure_rejects_overlapping_active_ranges(
    tmp_path: Path, unconditional: bool
) -> None:
    directory, _, policy, entry = _expected_policy(tmp_path)
    other = {**entry, "python": ">=3"}
    if unconditional:
        del other["python"]
    policy.write_text(json.dumps({"version": 1, "expected_failures": [entry, other]}))
    with pytest.raises(ValueError, match="Overlapping"):
        replay._load_expected_failures(policy, directory)


def test_expected_failure_only_accepts_matching_nondeterminism(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, case, _, entry = _expected_policy(tmp_path)
    expected = {case: entry}
    error = temporalio.workflow.NondeterminismError("wrapper: " + entry["message"])
    assert replay._report_replay_result(case, error, expected) == 0
    assert capsys.readouterr().out.startswith("XFAIL ")
    for path, failure, rules in [
        (case, RuntimeError(entry["message"]), expected),
        (case, temporalio.workflow.NondeterminismError("different error"), expected),
        (case, error, {}),
        (case.parent / "other.json", error, expected),
    ]:
        assert replay._report_replay_result(path, failure, rules) == 1
        assert capsys.readouterr().out.startswith("FAIL replay ")


def test_expected_failure_unexpected_pass_is_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, case, _, entry = _expected_policy(tmp_path)
    assert replay._report_replay_result(case, None, {case: entry}) == 1
    assert capsys.readouterr().out.startswith("XPASS ")
    assert replay._report_replay_result(case, None, {}) == 0
    assert capsys.readouterr().out.startswith("PASS ")


def _load_failure_policy(tmp_path: Path) -> tuple[Path, Path, Path, dict[str, str]]:
    directory, case, policy, entry = _expected_policy(tmp_path)
    entry.update(
        phase="load",
        exception_type="builtins.AttributeError",
        message="module 'old_api' has no attribute 'RemovedContext'",
        reason="Recorded source annotations use a removed experimental API.",
    )
    policy.write_text(
        json.dumps(
            {
                "version": 1,
                "expected_failures": [],
                "expected_load_failures": [
                    {
                        **{
                            k: v for k, v in entry.items() if k not in {"case", "phase"}
                        },
                        "cases": [entry["case"]],
                    }
                ],
            }
        )
    )
    return directory, case, policy, entry


def test_expected_load_failure_expands_only_explicit_cases(tmp_path: Path) -> None:
    directory, case, policy, entry = _load_failure_policy(tmp_path)
    assert replay._load_expected_failures(policy, directory) == {case: entry}
    data = json.loads(policy.read_text())
    data["expected_load_failures"][0]["python"] = ">=99"
    policy.write_text(json.dumps(data))
    assert replay._load_expected_failures(policy, directory) == {}


@pytest.mark.parametrize("runtime", ["3.11.12", "3.13.3", "3.15.0a1"])
def test_expected_load_failure_without_python_is_unconditional(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runtime: str
) -> None:
    directory, case, policy, entry = _load_failure_policy(tmp_path)
    data = json.loads(policy.read_text())
    del data["expected_load_failures"][0]["python"]
    del entry["python"]
    policy.write_text(json.dumps(data))
    monkeypatch.setattr(platform, "python_version", lambda: runtime)
    assert replay._load_expected_failures(policy, directory) == {case: entry}


@pytest.mark.parametrize(
    "change",
    [
        {"cases": []},
        {"cases": "1.0/recipe/case/manifest.json"},
        {"cases": ["../case/manifest.json"]},
        {"cases": ["1.0/recipe/missing/manifest.json"]},
        {"exception_type": "*"},
        {"exception_type": "AttributeError"},
        {"unknown": "field"},
        {"message": ""},
    ],
)
def test_expected_load_failure_rejects_invalid_groups(
    tmp_path: Path, change: dict[str, Any]
) -> None:
    directory, _, policy, _ = _load_failure_policy(tmp_path)
    data = json.loads(policy.read_text())
    data["expected_load_failures"][0].update(change)
    policy.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        replay._load_expected_failures(policy, directory)


def test_expected_load_failure_rejects_duplicate_cases(tmp_path: Path) -> None:
    directory, _, policy, _ = _load_failure_policy(tmp_path)
    data = json.loads(policy.read_text())
    data["expected_load_failures"][0]["cases"] *= 2
    policy.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="Duplicate"):
        replay._load_expected_failures(policy, directory)


def test_expected_load_failure_matches_type_message_and_phase(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, case, _, entry = _load_failure_policy(tmp_path)
    assert (
        replay._report_load_failure(
            case, AttributeError(entry["message"]), {case: entry}
        )
        == 0
    )
    assert capsys.readouterr().out.startswith("XFAIL load ")
    for path, failure, rules in [
        (case, TypeError(entry["message"]), {case: entry}),
        (case, AttributeError(entry["message"] + " extra"), {case: entry}),
        (case, AttributeError(entry["message"]), {}),
        (case.parent / "another.json", AttributeError(entry["message"]), {case: entry}),
        (case, AttributeError(entry["message"]), {case: {**entry, "phase": "replay"}}),
    ]:
        assert replay._report_load_failure(path, failure, rules) == 1
        assert capsys.readouterr().out.startswith("FAIL load ")
    assert replay._report_replay_result(case, None, {case: entry}) == 1
    assert capsys.readouterr().out.startswith("XPASS load ")
    assert (
        replay._report_replay_result(
            case, AttributeError(entry["message"]), {case: entry}
        )
        == 1
    )
    assert capsys.readouterr().out.startswith("XPASS load ")


def test_typed_replay_failure_requires_type_and_message_prefix(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory, case, policy, entry = _expected_policy(tmp_path)
    entry.update(
        phase="replay",
        exception_type="builtins.RuntimeError",
        message="specific activation failure:",
    )
    policy.write_text(json.dumps({"version": 1, "expected_failures": [entry]}))
    expected = replay._load_expected_failures(policy, directory)
    assert (
        replay._report_replay_result(
            case, RuntimeError(entry["message"] + " varying stack"), expected
        )
        == 0
    )
    assert capsys.readouterr().out.startswith("XFAIL ")
    for error in [
        ValueError(entry["message"]),
        RuntimeError("other " + entry["message"]),
    ]:
        assert replay._report_replay_result(case, error, expected) == 1
        assert capsys.readouterr().out.startswith("FAIL replay ")


async def test_factory_import_failure_uses_load_policy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    directory, case, policy, entry = _load_failure_policy(tmp_path)
    case.write_text(
        json.dumps(
            {
                "workflow_id": "workflow",
                "history": "history.json",
                "replay_factory": "unavailable_recorded_tests:factory",
            }
        )
    )
    (case.parent / "history.json").write_text(
        json.dumps(
            {
                "events": [
                    {
                        "eventType": "EVENT_TYPE_WORKFLOW_TASK_COMPLETED",
                        "workflowTaskCompletedEventAttributes": {},
                    }
                ]
            }
        )
    )
    original = importlib.import_module

    def importing(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "unavailable_recorded_tests":
            raise AttributeError(entry["message"])
        return original(name, *args, **kwargs)

    monkeypatch.setattr(importlib, "import_module", importing)
    monkeypatch.setattr(sys, "path", list(sys.path))
    sdk_path = Path(temporalio.__file__).resolve().parent.parent
    assert (
        await replay._replay(
            tmp_path,
            [case],
            sdk_path,
            replay._load_expected_failures(policy, directory),
        )
        == 0
    )
    assert any(
        line.startswith(f"XFAIL load {case}:")
        for line in capsys.readouterr().out.splitlines()
    )
    assert await replay._replay(tmp_path, [case], sdk_path) == 1
    assert capsys.readouterr().out.startswith("FAIL load ")


async def test_expected_failures_are_forwarded_only_to_their_shard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, case, _, entry = _expected_policy(tmp_path)
    other = case.parent / "other.json"
    requests: list[dict[str, Any]] = []

    class Process:
        returncode: int | None = None
        pid = 1

        async def communicate(self, data: bytes) -> None:
            requests.append(json.loads(data))
            self.returncode = 0

    async def create(*_args: Any, **_kwargs: Any) -> Process:
        return Process()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create)
    assert (
        await replay._run_shards(
            [(1, tmp_path, [case]), (1, tmp_path, [other])],
            directory=tmp_path,
            sdk_path=tmp_path,
            jobs=2,
            expected={case: entry},
        )
        == 0
    )
    by_case = {r["manifests"][0]: r["expected_failures"] for r in requests}
    assert by_case == {str(case): {str(case): entry}, str(other): {}}


async def test_expected_failure_case_cannot_be_skipped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, case, _, entry = _expected_policy(tmp_path)
    case.write_text(
        json.dumps(
            {
                "replay_factory": "tests.not_loaded:factory",
                "workflow_id": "workflow",
                "history": "history.json",
            }
        )
    )
    (case.parent / "history.json").write_text('{"events":[]}')
    monkeypatch.setattr(sys, "path", list(sys.path))
    assert (
        await replay._replay(
            tmp_path,
            [case],
            Path(temporalio.__file__).resolve().parent.parent,
            {case: entry},
        )
        == 1
    )
    assert (
        "expected-failure case has no completed workflow tasks"
        in capsys.readouterr().out
    )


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


def _run(
    directory: Path, repository: Path, *, jobs: int = 1, require_all: bool = False
) -> subprocess.CompletedProcess[str]:
    root = Path(__file__).resolve().parents[2]
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "tests.history.replay",
            str(directory),
            "--repository",
            str(repository),
            "--jobs",
            str(jobs),
            *(["--require-all"] if require_all else []),
        ],
        cwd=root,
        env={**os.environ, "PYTHONPATH": str(root)},
        check=False,
        text=True,
        capture_output=True,
        timeout=30,
    )


@pytest.mark.parametrize("jobs", [1, 2])
def test_history_replay_commit_isolation(tmp_path: Path, jobs: int) -> None:
    directory = tmp_path / "corpus"
    repository = tmp_path / "sdk"
    for label in ("first", "second"):
        _add_case(directory, _commit(repository, label))
    (repository / "tests/committed.py").write_text(
        'raise AssertionError("Working-tree test code must not be imported")\n'
    )
    result = _run(directory, repository, jobs=jobs)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("PASS ") == 2
    for label in ("first", "second"):
        assert f"REVISION {label} SDK {temporalio.__version__}" in result.stdout
    assert not (directory / "sources").exists()


@pytest.mark.parametrize("jobs", [1, 4])
def test_history_replay_reuses_session_without_reusing_workflow_state(
    tmp_path: Path,
    jobs: int,
) -> None:
    repository = tmp_path / "sdk"
    revision = _commit(repository, "shared")
    directory = tmp_path / "corpus"
    # These deliberately have identical workflow/run IDs and history contents.
    for case_id in ("first", "second", "third"):
        _add_case(directory, revision, case_id=case_id)
    result = _run(directory, repository, jobs=jobs)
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


@pytest.mark.parametrize("jobs", [1, 2])
def test_history_replay_reports_each_factory_load_failure(
    tmp_path: Path, jobs: int
) -> None:
    repository = tmp_path / "sdk"
    revision = _commit(repository, "load")
    directory = tmp_path / "corpus"
    for case_id in ("a-bad", "b-bad"):
        _add_case(directory, revision, failure="load", case_id=case_id)
    _add_case(directory, revision, case_id="c-good")
    result = _run(directory, repository, jobs=jobs)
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
    strict = _run(directory, repository, require_all=True)
    assert strict.returncode == 1, strict.stdout + strict.stderr
    assert "fresh export has no completed workflow tasks" in strict.stdout


def test_history_replay_rejects_snapshot_schema(tmp_path: Path) -> None:
    _publish_directory(
        tmp_path / "1.0" / "recipe" / "case",
        {"manifest.json": canonical_json({"schema_version": 1}).encode()},
    )
    result = _run(tmp_path, tmp_path)
    assert result.returncode == 2
    assert "Unsupported manifest schema" in result.stderr


@pytest.mark.parametrize("jobs", [1, 2, 8])
def test_sharding_keeps_factories_together(jobs: int) -> None:
    cases = [
        (
            Path(f"{factory}-{index}"),
            {"replay_factory": factory, "workflow_type": f"Type{index % 2}"},
        )
        for factory, count in (("large", 5), ("medium", 3), ("small", 2))
        for index in range(count)
    ]
    shards = replay._shard_manifests(cases, jobs)
    assert len(shards) == min(jobs, 3)
    assert sorted(path for _, paths in shards for path in paths) == sorted(
        path for path, _ in cases
    )
    for factory in ("large", "medium", "small"):
        assert (
            sum(
                any(path.name.startswith(factory) for path in paths)
                for _, paths in shards
            )
            == 1
        )
    assert shards == replay._shard_manifests(cases, jobs)


def test_parallel_factories_use_separate_processes(tmp_path: Path) -> None:
    repository = tmp_path / "sdk"
    revision = _commit(repository, "parallel")
    directory = tmp_path / "corpus"
    _add_case(directory, revision, case_id="first")
    _add_case(directory, revision, case_id="second", factory="make_other_replayer")
    result = _run(directory, repository, jobs=2)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("PASS ") == 2
    processes = {
        line for line in result.stdout.splitlines() if line.startswith("PROCESS ")
    }
    assert len(processes) == 2


@pytest.mark.parametrize("jobs", [0, -1])
def test_history_replay_rejects_invalid_jobs(tmp_path: Path, jobs: int) -> None:
    result = _run(tmp_path, tmp_path, jobs=jobs)
    assert result.returncode == 2
    assert "--jobs must be a positive integer" in result.stderr


async def test_parallel_replay_cancellation_reaps_children(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = asyncio.Event()
    spawned = []

    class Process:
        returncode: int | None = None
        pid = 123
        reaped = False

        async def communicate(self, _data: bytes) -> None:
            started.set()
            await asyncio.Event().wait()

        def kill(self) -> None:
            self.returncode = -9

        async def wait(self) -> int:
            self.reaped = True
            assert self.returncode is not None
            return self.returncode

    async def create_process(*_args: Any, **_kwargs: Any) -> Process:
        process = Process()
        spawned.append(process)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_process)
    task = asyncio.create_task(
        replay._run_shards(
            [(2, tmp_path, [Path("first")]), (1, tmp_path, [Path("second")])],
            directory=tmp_path,
            sdk_path=tmp_path,
            jobs=1,
        )
    )
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(spawned) == 1
    assert spawned[0].returncode == -9
    assert spawned[0].reaped


@pytest.mark.parametrize("jobs", [1, 2, 4])
async def test_parallel_replay_bounds_active_processes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, jobs: int
) -> None:
    active = peak = 0

    class Process:
        returncode: int | None = None
        pid = 123

        async def communicate(self, _data: bytes) -> None:
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0)
            active -= 1
            self.returncode = 0

    async def create_process(*_args: Any, **_kwargs: Any) -> Process:
        return Process()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_process)
    assert (
        await replay._run_shards(
            [(1, tmp_path, [Path(str(index))]) for index in range(8)],
            directory=tmp_path,
            sdk_path=tmp_path,
            jobs=jobs,
        )
        == 0
    )
    assert peak == jobs
    assert active == 0


def test_parallel_replay_materializes_each_commit_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = tmp_path / "sdk"
    revision = _commit(repository, "materialized")
    directory = tmp_path / "corpus"
    _add_case(directory, revision, case_id="first")
    _add_case(directory, revision, case_id="second", factory="make_other_replayer")
    sources = []
    materialize = replay._materialize_sources

    def tracked(repository: Path, revision: str, source: Path) -> None:
        sources.append(source)
        materialize(repository, revision, source)

    async def run_shards(
        shards: list[tuple[int, Path, list[Path]]], **_kwargs: Any
    ) -> int:
        assert len(shards) == 2
        assert all(source == sources[0] and source.exists() for _, source, _ in shards)
        return 0

    monkeypatch.setattr(replay, "_materialize_sources", tracked)
    monkeypatch.setattr(replay, "_run_shards", run_shards)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "replay",
            str(directory),
            "--repository",
            str(repository),
            "--jobs",
            "2",
        ],
    )
    assert replay.main() == 0
    assert len(sources) == 1
    assert not sources[0].exists()
