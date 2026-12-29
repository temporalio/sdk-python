from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

from tests.history import plugin


def test_export_reporting_aggregates_workers(tmp_path: Path) -> None:
    def report(count: int) -> dict:
        return {
            "counts": {"candidates": count, "retained": count},
            "enrolled": [f"test_{count}"] if count else [],
            "outcomes": {f"test_{count}": {"status": "passed"}} if count else {},
            "analysis": {
                "unresolved_reasons": {"unsupported local import": count},
                "unresolved_cases": [
                    {"test_id": f"test_{count}", "reason": "unsupported local import"}
                ],
            },
        }

    config = SimpleNamespace(
        stash={
            plugin._CORPUS: SimpleNamespace(
                directory=tmp_path, report=lambda: report(0)
            ),
            plugin._EXPORT_REPORTS: [],
            plugin._ENROLLED: set(),
            plugin._OUTCOMES: {},
        }
    )
    for count in (1, 2):
        plugin.pytest_testnodedown(
            SimpleNamespace(
                config=config, workeroutput={"history_export_report": report(count)}
            ),
            None,
        )
    plugin.pytest_sessionfinish(SimpleNamespace(config=config))  # type: ignore[arg-type]
    combined = json.loads((tmp_path / "export-report.json").read_text())
    assert combined["counts"] == {"candidates": 3, "retained": 3}
    assert combined["enrolled"] == ["test_1", "test_2"]
    assert combined["outcomes"] == {
        "test_1": {"status": "passed"},
        "test_2": {"status": "passed"},
    }
    assert combined["unresolved_reasons"] == {"unsupported local import": 3}
    assert {"test_1", "test_2"} <= {
        case["test_id"] for case in combined["unresolved_cases"]
    }


def test_export_worker_returns_report_without_writing(tmp_path: Path) -> None:
    report = {"counts": {"retained": 1}}
    config = SimpleNamespace(
        stash={
            plugin._CORPUS: SimpleNamespace(report=lambda: report),
            plugin._ENROLLED: {"test_x"},
            plugin._OUTCOMES: {},
        },
        workeroutput={},
    )
    plugin.pytest_sessionfinish(SimpleNamespace(config=config))  # type: ignore[arg-type]
    assert config.workeroutput["history_export_report"] == {
        **report,
        "enrolled": ["test_x"],
        "outcomes": {},
    }
    assert not list(tmp_path.iterdir())


def test_history_plugin_lifecycle(tmp_path: Path) -> None:
    source = tmp_path / "source"
    package = source / "tests/history"
    package.mkdir(parents=True)
    (source / "tests/__init__.py").write_text("")
    (package / "__init__.py").write_text("")
    (source / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n")
    for name in (
        "plugin.py",
        "corpus.py",
        "replay.py",
        "in_memory_storage.py",
        "dedup.py",
    ):
        (package / name).write_bytes(Path(__file__).with_name(name).read_bytes())
    (source / "pyproject.toml").write_text("""
[tool.pytest.ini_options]
asyncio_mode = "auto"
asyncio_default_fixture_loop_scope = "session"
asyncio_default_test_loop_scope = "session"
""")
    (source / "conftest.py").write_text("""
from types import SimpleNamespace

import pytest
import temporalio.api.history.v1
import temporalio.api.workflowservice.v1 as api
import temporalio.client
import temporalio.service
import temporalio.testing._workflow

pytest_plugins = ["tests.history.plugin"]
unavailable = set()
fetches = {}

def pytest_addoption(parser):
    parser.addoption("--workflow-environment", default="local")

async def fake_rpc(self, rpc, req, *args, **kwargs):
    if rpc == "start_workflow_execution":
        return api.StartWorkflowExecutionResponse(run_id="run-" + req.workflow_id)
    if rpc == "signal_with_start_workflow_execution":
        return api.SignalWithStartWorkflowExecutionResponse(
            run_id="run-" + req.workflow_id)
    if rpc == "reset_workflow_execution":
        return api.ResetWorkflowExecutionResponse(run_id="reset-successor")
    if rpc == "execute_multi_operation":
        return api.ExecuteMultiOperationResponse(responses=[
            api.ExecuteMultiOperationResponse.Response(
                start_workflow=api.StartWorkflowExecutionResponse(run_id="run-multi"))
        ])
    if rpc == "get_workflow_execution_history":
        assert self.config.target_host not in unavailable, "Fetched after shutdown/delete"
        fetches[self.config.target_host] = fetches.get(self.config.target_host, 0) + 1
        events = temporalio.client.WorkflowHistory.from_json("workflow", {
            "events": [{
                "eventId": "1",
                "eventType": "EVENT_TYPE_WORKFLOW_EXECUTION_STARTED",
                "workflowExecutionStartedEventAttributes": {
                    "workflowType": {"name": "Example"},
                    "originalExecutionRunId": req.execution.run_id,
                    "attempt": fetches[self.config.target_host]
                }
            }, {
                "eventId": "2",
                "eventType": "EVENT_TYPE_WORKFLOW_TASK_COMPLETED",
                "workflowTaskCompletedEventAttributes": {}
            }]
        }).events
        if req.execution.workflow_id == "unprocessed":
            events = events[:1]
        return api.GetWorkflowExecutionHistoryResponse(
            history=temporalio.api.history.v1.History(events=events))
    if rpc == "delete_workflow_execution":
        if req.workflow_execution.workflow_id == "delete-failed":
            raise RuntimeError("intentional delete failure")
        unavailable.add(self.config.target_host)
        return api.DeleteWorkflowExecutionResponse()
    raise AssertionError(rpc)

def pytest_configure():
    temporalio.service._BridgeServiceClient._rpc_call = fake_rpc

async def start(name, method="start_workflow_execution"):
    service = temporalio.service._BridgeServiceClient(
        temporalio.service.ConnectConfig(target_host=name))
    request_type = (api.StartWorkflowExecutionRequest
                    if method == "start_workflow_execution"
                    else api.SignalWithStartWorkflowExecutionRequest)
    await getattr(service.workflow_service, method)(
        request_type(namespace="default", workflow_id=name))
    return service

async def stop(service, time_skipping=False):
    async def shutdown():
        unavailable.add(service.config.target_host)
    class TimeSkipping(temporalio.testing._workflow._HasAServer):
        supports_time_skipping_v2 = True
    env_type = TimeSkipping if time_skipping else temporalio.testing._workflow._HasAServer
    env = env_type(
        temporalio.client.Client(service, namespace="default"),
        SimpleNamespace(shutdown=shutdown))
    await env.shutdown()
""")
    (source / "tests/test_sample.py").write_text("""
import pytest
import temporalio.api.common.v1
import temporalio.api.workflowservice.v1 as api
from conftest import start, stop

def make_replayer():
    pass

eligible = pytest.mark.export_history(replay_factory=make_replayer)

@eligible
async def test_pass():
    await start("pass")

@eligible
async def test_unprocessed():
    await start("unprocessed")

@pytest.mark.export_history(replay_factory=make_replayer, no_start_reason="no start in this test")
async def test_no_start():
    pass

@eligible
async def test_time_skipping():
    await stop(await start("time-skipping"), time_skipping=True)

async def test_unmarked():
    await start("unmarked")

@eligible
async def test_shutdown():
    await stop(await start("shutdown"))

@eligible
async def test_delete():
    service = await start("delete")
    await service.workflow_service.delete_workflow_execution(
        api.DeleteWorkflowExecutionRequest(namespace="default",
            workflow_execution=temporalio.api.common.v1.WorkflowExecution(
                workflow_id="delete", run_id="run-delete")))

@eligible
async def test_delete_failure():
    service = await start("delete-failed")
    with pytest.raises(RuntimeError, match="intentional"):
        await service.workflow_service.delete_workflow_execution(
            api.DeleteWorkflowExecutionRequest(namespace="default",
                workflow_execution=temporalio.api.common.v1.WorkflowExecution(
                    workflow_id="delete-failed", run_id="run-delete-failed")))

@eligible
async def test_signal_with_start():
    await start("signal", "signal_with_start_workflow_execution")

@eligible
async def test_reset():
    service = await start("reset")
    await service.workflow_service.reset_workflow_execution(
        api.ResetWorkflowExecutionRequest(namespace="default",
            workflow_execution=temporalio.api.common.v1.WorkflowExecution(
                workflow_id="reset", run_id="run-reset")))

@eligible
async def test_update_with_start():
    service = await start("multi")
    await service.workflow_service.execute_multi_operation(
        api.ExecuteMultiOperationRequest(namespace="default", operations=[
            api.ExecuteMultiOperationRequest.Operation(
                start_workflow=api.StartWorkflowExecutionRequest(workflow_id="multi"))
        ]))

@eligible
async def test_fail():
    await stop(await start("failed"))
    assert False

@eligible
async def test_skip():
    await stop(await start("skipped"))
    pytest.skip("intentional")

@pytest.fixture
async def bad_setup():
    await stop(await start("setup-failed"))
    raise RuntimeError("intentional setup failure")

@eligible
async def test_setup_failure(bad_setup):
    pass

@pytest.fixture
async def bad_teardown():
    yield
    await stop(await start("teardown-failed"))
    raise RuntimeError("intentional teardown failure")

@eligible
async def test_teardown_failure(bad_teardown):
    pass

@pytest.mark.export_history(replay_factory=lambda: None)
async def test_invalid_factory():
    await start("invalid")
""")
    env = {
        **os.environ,
        "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "GIT_EDITOR": "true",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    env.pop("TEMPORAL_TEST_HISTORY_DIR", None)
    for command in (
        ["git", "init", "--quiet"],
        ["git", "add", "."],
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "--quiet",
            "-m",
            "Initialize test sources",
        ],
    ):
        subprocess.run(command, cwd=source, env=env, check=True, capture_output=True)

    def run_pytest(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-p",
                "pytest_asyncio.plugin",
                "-q",
                *args,
            ],
            cwd=source,
            env=env,
            check=False,
            text=True,
            capture_output=True,
            timeout=60,
        )

    directory = tmp_path / "corpus"
    result = run_pytest(
        "-p",
        "xdist.plugin",
        "-n",
        "2",
        "--export-history-environment=local",
        f"--export-histories={directory}",
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "FileNotFoundError" not in result.stderr
    manifests = [
        json.loads(path.read_text()) for path in directory.glob("*/*/*/manifest.json")
    ]
    assert {manifest["test_id"] for manifest in manifests} == {
        "tests/test_sample.py::test_pass",
        "tests/test_sample.py::test_shutdown",
        "tests/test_sample.py::test_delete",
        "tests/test_sample.py::test_delete_failure",
        "tests/test_sample.py::test_signal_with_start",
        "tests/test_sample.py::test_reset",
        "tests/test_sample.py::test_update_with_start",
    }, result.stdout + result.stderr
    assert all(not manifest["closed"] for manifest in manifests)
    export_report = json.loads((directory / "export-report.json").read_text())
    assert export_report["counts"]["retained"] == len(manifests)
    outcomes = export_report["outcomes"]
    assert set(outcomes) == set(export_report["enrolled"])
    assert outcomes["tests/test_sample.py::test_unprocessed"]["unprocessed"] == 1
    assert outcomes["tests/test_sample.py::test_no_start"]["executions"] == 0
    assert outcomes["tests/test_sample.py::test_no_start"]["no_start_reason"] == (
        "no start in this test"
    )
    assert outcomes["tests/test_sample.py::test_time_skipping"]["excluded"] == 1
    assert outcomes["tests/test_sample.py::test_skip"]["status"] == "skipped"
    assert outcomes["tests/test_sample.py::test_setup_failure"]["status"] == "failed"
    assert export_report["unresolved_cases"]
    assert all(
        {"test_id", "source_revision", "replay_factory", "workflow_type", "reason"}
        <= entry.keys()
        for entry in export_report["unresolved_cases"]
    )
    assert "History export" in result.stdout
    assert all(
        manifest["replay_factory"] == "tests.test_sample:make_replayer"
        for manifest in manifests
    )
    for path in directory.glob("*/*/*/manifest.json"):
        if json.loads(path.read_text())["test_id"].endswith("::test_delete_failure"):
            history = json.loads((path.parent / "history.json").read_text())
            assert (
                history["events"][0]["workflowExecutionStartedEventAttributes"][
                    "attempt"
                ]
                == 2
            )

    disabled = tmp_path / "disabled"
    env["TEMPORAL_TEST_HISTORY_DIR"] = str(disabled)
    result = run_pytest("-k", "test_pass", f"--export-histories={directory}")
    assert result.returncode == 0, result.stdout + result.stderr
    assert not disabled.exists()
    assert len(list(directory.glob("*/*/*/manifest.json"))) == len(manifests)

    env.pop("TEMPORAL_TEST_HISTORY_DIR")
    result = run_pytest("-k", "test_invalid_factory")
    assert result.returncode == 0, result.stdout + result.stderr

    env["TEMPORAL_TEST_HISTORY_DIR"] = str(disabled)
    result = run_pytest("-k", "test_pass")
    assert result.returncode == 0, result.stdout + result.stderr
    assert len(list(disabled.glob("*/*/*/manifest.json"))) == 1
    with (source / "tests/test_sample.py").open("a") as test_source:
        test_source.write("\n# Uncommitted test change\n")
    result = run_pytest("-k", "test_pass")
    assert result.returncode == 4, result.stdout + result.stderr
    assert "requires committed test sources" in result.stderr
    assert len(list(disabled.glob("*/*/*/manifest.json"))) == 1
