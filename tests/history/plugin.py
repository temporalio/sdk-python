"""Opt-in pytest history collection; deliberately not part of the SDK API."""

from __future__ import annotations

import asyncio
import collections
import inspect
import json
import os
import subprocess
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

import temporalio.api.common.v1
import temporalio.api.history.v1
import temporalio.api.workflowservice.v1
import temporalio.client
import temporalio.service
import temporalio.testing._workflow
from tests.history.corpus import Corpus, factory_reference
from tests.history.in_memory_storage import Snapshot, capture_drivers
from tests.history.replay import has_replayable_workflow_task

_REPORTS = pytest.StashKey[dict[str, pytest.TestReport]]()
_COLLECTOR = pytest.StashKey["HistoryCollector"]()
_CORPUS = pytest.StashKey[Corpus]()
_EXPORT_REPORTS = pytest.StashKey[list[dict[str, Any]]]()
_ENROLLED = pytest.StashKey[set[str]]()
_OUTCOMES = pytest.StashKey[dict[str, dict[str, Any]]]()


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--export-histories",
        metavar="DIRECTORY",
        default=os.environ.get("TEMPORAL_TEST_HISTORY_DIR"),
        help="Accumulate replay histories from passing export_history-marked tests",
    )
    parser.addoption(
        "--export-history-environment",
        help="Keep only histories from this server environment",
    )


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "export_history(replay_factory, no_start_reason=None): collect histories using an importable "
        "zero-argument Replayer factory when --export-histories is enabled",
    )
    directory = config.getoption("--export-histories")
    if directory:
        config.stash[_EXPORT_REPORTS] = []
        config.stash[_ENROLLED] = set()
        config.stash[_OUTCOMES] = {}
        try:
            config.stash[_CORPUS] = Corpus(
                Path(directory).resolve(),
                Path(str(config.rootpath)),
            )
        except (ValueError, subprocess.CalledProcessError) as err:
            raise pytest.UsageError(str(err)) from err


def pytest_collection_finish(session: pytest.Session) -> None:
    if _CORPUS in session.config.stash:
        session.config.stash[_ENROLLED].update(
            item.nodeid
            for item in session.items
            if item.get_closest_marker("export_history")
        )


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node: Any, error: Any) -> None:
    if error is not None and not hasattr(node, "workeroutput"):
        return
    report = node.workeroutput.get("history_export_report")
    if report is not None:
        node.config.stash[_EXPORT_REPORTS].append(report)


def pytest_sessionfinish(session: pytest.Session) -> None:
    config = session.config
    if _CORPUS not in config.stash:
        return
    local_enrollment = config.stash[_ENROLLED]
    report: dict[str, Any] = {
        **config.stash[_CORPUS].report(),
        "enrolled": sorted(local_enrollment),
        "outcomes": config.stash[_OUTCOMES],
    }
    workeroutput = getattr(config, "workeroutput", None)
    if workeroutput is not None:
        workeroutput["history_export_report"] = report
        return
    reports = [report, *config.stash[_EXPORT_REPORTS]]
    counts: collections.Counter[str] = collections.Counter()
    reasons: collections.Counter[str] = collections.Counter()
    unresolved = []
    enrolled: set[str] = set()
    outcomes = {}
    for entry in reports:
        counts.update(entry["counts"])
        reasons.update(entry["analysis"]["unresolved_reasons"])
        unresolved.extend(entry["analysis"]["unresolved_cases"])
        enrolled.update(entry["enrolled"])
        for test_id, result in entry["outcomes"].items():
            outcomes[test_id] = (
                result if test_id not in outcomes else {"status": "duplicate-outcome"}
            )
    combined = {
        "version": 2,
        "counts": dict(counts),
        "enrolled": sorted(enrolled),
        "outcomes": outcomes,
        "unresolved_reasons": dict(reasons),
        "unresolved_cases": unresolved,
    }
    directory = config.stash[_CORPUS].directory
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "export-report.json").write_text(
        json.dumps(combined, sort_keys=True, indent=2) + "\n"
    )


def pytest_terminal_summary(terminalreporter: Any) -> None:
    config = terminalreporter.config
    if _CORPUS not in config.stash or hasattr(config, "workeroutput"):
        return
    path = config.stash[_CORPUS].directory / "export-report.json"
    report = json.loads(path.read_text())
    terminalreporter.section("History export")
    terminalreporter.write_line(
        f"{report['counts'].get('candidates', 0)} candidates; "
        f"{report['counts'].get('retained', 0)} retained; "
        f"{report['counts'].get('exact_duplicates', 0)} exact repeats"
    )
    for reason, count in sorted(report["unresolved_reasons"].items()):
        terminalreporter.write_line(f"Kept unresolved ({count} comparisons): {reason}")
    terminalreporter.write_line(f"Export report: {path}")


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_makereport(item: pytest.Item):
    outcome = yield
    marker = item.get_closest_marker("export_history")
    if _CORPUS not in item.config.stash or marker is None:
        return
    report = outcome.get_result()
    reports = item.stash.setdefault(_REPORTS, {})
    reports[report.when] = report
    if report.when == "teardown":
        collector = item.stash.get(_COLLECTOR, None)
        del item.stash[_REPORTS]
        outcomes = item.config.stash[_OUTCOMES]
        if any(phase.failed for phase in reports.values()):
            outcomes[item.nodeid] = {"status": "failed"}
            return
        if any(phase.skipped for phase in reports.values()):
            outcomes[item.nodeid] = {"status": "skipped"}
            return
        if collector is None or not {"setup", "call", "teardown"} <= reports.keys():
            outcomes[item.nodeid] = {"status": "missing"}
            return
        try:
            exported = collector.publish(
                item.config.stash[_CORPUS],
                item.config.getoption("--export-history-environment"),
            )
            if not exported["executions"]:
                exported["no_start_reason"] = marker.kwargs.get("no_start_reason")
            outcomes[item.nodeid] = exported
        except Exception as err:  # noqa: BLE001 - report export errors as test failures
            outcomes[item.nodeid] = {"status": "failed"}
            report.outcome = "failed"
            report.longrepr = f"History export failed for {item.nodeid}: {err}"


@dataclass(frozen=True)
class Execution:
    target: str
    namespace: str
    workflow_id: str
    run_id: str


class HistoryCollector:
    def __init__(
        self,
        test_id: str,
        factory: Callable[..., Any],
        environment: str,
    ) -> None:
        self.test_id = test_id
        self.factory_path = factory_reference(factory)
        inspect.signature(factory).bind()
        self.environment = environment
        self.server_environments: dict[str, str] = {}
        self.executions: dict[Execution, temporalio.service.ServiceClient] = {}
        self.histories: dict[Execution, temporalio.client.WorkflowHistory] = {}
        self.frozen: set[Execution] = set()
        self._lock = asyncio.Lock()
        self.in_memory_storage: Snapshot = {}

    def record(
        self,
        client: temporalio.service.ServiceClient,
        namespace: str,
        workflow_id: str,
        run_id: str,
    ) -> None:
        if not run_id:
            raise ValueError(
                "Cannot collect a workflow start without a concrete run ID"
            )
        self.executions[
            Execution(client.config.target_host, namespace, workflow_id, run_id)
        ] = client

    async def capture(self, target: str | None = None) -> None:
        async with asyncio.timeout(30), self._lock:
            pending = list(self.executions)
            visited: set[Execution] = set()
            while pending:
                execution = pending.pop()
                if execution in visited or (target and execution.target != target):
                    continue
                visited.add(execution)
                if execution in self.frozen:
                    continue
                client = self.executions[execution]
                events: list[temporalio.api.history.v1.HistoryEvent] = []
                token = b""
                while True:
                    response = await client.workflow_service.get_workflow_execution_history(
                        temporalio.api.workflowservice.v1.GetWorkflowExecutionHistoryRequest(
                            namespace=execution.namespace,
                            execution=temporalio.api.common.v1.WorkflowExecution(
                                workflow_id=execution.workflow_id,
                                run_id=execution.run_id,
                            ),
                            next_page_token=token,
                        ),
                        retry=True,
                        timeout=timedelta(seconds=10),
                    )
                    if response.raw_history:
                        raise ValueError(
                            "History collection requires non-raw histories"
                        )
                    events.extend(response.history.events)
                    token = response.next_page_token
                    if not token:
                        break
                if not events:
                    raise ValueError(f"Empty history for {execution}")
                self.histories[execution] = temporalio.client.WorkflowHistory(
                    execution.workflow_id, events
                )
                for event in events:
                    if event.HasField(
                        "child_workflow_execution_started_event_attributes"
                    ):
                        child = event.child_workflow_execution_started_event_attributes
                        self.record(
                            client,
                            child.namespace or execution.namespace,
                            child.workflow_execution.workflow_id,
                            child.workflow_execution.run_id,
                        )
                    attributes = getattr(
                        event, event.WhichOneof("attributes") or "", None
                    )
                    successor = getattr(attributes, "new_execution_run_id", "")
                    if successor:
                        self.record(
                            client,
                            execution.namespace,
                            execution.workflow_id,
                            successor,
                        )
                pending.extend(key for key in self.executions if key not in visited)

    def track_server(self, env: temporalio.testing._workflow._HasAServer) -> None:
        target = env.client.service_client.config.target_host
        if env.supports_time_skipping_v1:
            self.server_environments[target] = "time-skipping-v1"
        elif env.supports_time_skipping_v2:
            self.server_environments[target] = "time-skipping-v2"
        else:
            self.server_environments[target] = "local"

    def publish(self, corpus: Corpus, only_environment: str | None) -> dict[str, Any]:
        if self.histories.keys() != self.executions.keys():
            raise ValueError("Not every observed execution has a captured history")
        cases = []
        unprocessed = excluded = 0
        for execution, history in self.histories.items():
            environment = self.server_environments.get(
                execution.target, self.environment
            )
            if only_environment is not None and environment != only_environment:
                excluded += 1
                continue
            # Replayer needs a completed task; unprocessed starts have no
            # durable workflow commands and can otherwise wait indefinitely.
            if not has_replayable_workflow_task(history.events):
                unprocessed += 1
                continue
            last = history.events[-1].WhichOneof("attributes") or ""
            closed = last in {
                "workflow_execution_completed_event_attributes",
                "workflow_execution_failed_event_attributes",
                "workflow_execution_timed_out_event_attributes",
                "workflow_execution_canceled_event_attributes",
                "workflow_execution_terminated_event_attributes",
                "workflow_execution_continued_as_new_event_attributes",
            }
            case, _ = corpus.add(
                sdk_version=temporalio.service.__version__,
                test_id=self.test_id,
                factory=self.factory_path,
                environment=environment,
                namespace=execution.namespace,
                workflow_id=execution.workflow_id,
                run_id=execution.run_id,
                history=history.to_json_dict(),
                closed=closed,
                in_memory_storage=self.in_memory_storage,
            )
            cases.append(case.relative_to(corpus.directory).as_posix())
        return {
            "status": "passed",
            "executions": len(self.executions),
            "unprocessed": unprocessed,
            "excluded": excluded,
            "cases": sorted(cases),
        }


@pytest.fixture(autouse=True)
def _enable_history_export(request: pytest.FixtureRequest) -> None:  # pyright: ignore[reportUnusedFunction]
    if _CORPUS in request.config.stash and request.node.get_closest_marker(
        "export_history"
    ):
        request.getfixturevalue("_export_test_histories")


@pytest_asyncio.fixture  # type: ignore[reportUntypedFunctionDecorator]
async def _export_test_histories(  # pyright: ignore[reportUnusedFunction]
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[None]:
    marker = request.node.get_closest_marker("export_history")
    if _CORPUS not in request.config.stash or marker is None:
        yield
        return
    factory = marker.kwargs.get("replay_factory")
    if marker.args or not callable(factory):
        raise pytest.UsageError(
            "Use @pytest.mark.export_history(replay_factory=module_level_function)"
        )
    request.config.stash[_CORPUS].validate_factory(factory)
    collector = HistoryCollector(
        request.node.nodeid,
        factory,
        str(request.config.getoption("--workflow-environment")),
    )
    request.node.stash[_COLLECTOR] = collector
    rpc_call = temporalio.service._BridgeServiceClient._rpc_call
    init_server = temporalio.testing._workflow._HasAServer.__init__
    shutdown = temporalio.testing._workflow._HasAServer.shutdown

    async def collect_rpc(
        client: temporalio.service._BridgeServiceClient,
        rpc: str,
        req: Any,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        deleting: set[Execution] = set()
        if rpc == "delete_workflow_execution":
            await collector.capture(client.config.target_host)
            deleting.update(
                key
                for key in collector.histories
                if key.target == client.config.target_host
                and key.namespace == req.namespace
                and key.workflow_id == req.workflow_execution.workflow_id
                and (
                    not req.workflow_execution.run_id
                    or key.run_id == req.workflow_execution.run_id
                )
            )
        response = await rpc_call(client, rpc, req, *args, **kwargs)
        collector.frozen.update(deleting)
        if rpc in {"start_workflow_execution", "signal_with_start_workflow_execution"}:
            collector.record(client, req.namespace, req.workflow_id, response.run_id)
        elif rpc == "reset_workflow_execution":
            collector.record(
                client,
                req.namespace,
                req.workflow_execution.workflow_id,
                response.run_id,
            )
        elif rpc == "execute_multi_operation":
            for operation, result in zip(
                req.operations, response.responses, strict=True
            ):
                if operation.HasField("start_workflow"):
                    collector.record(
                        client,
                        req.namespace,
                        operation.start_workflow.workflow_id,
                        result.start_workflow.run_id,
                    )
        return response

    async def collect_before_shutdown(
        env: temporalio.testing._workflow._HasAServer,
    ) -> None:
        target = env.client.service_client.config.target_host
        collector.track_server(env)
        try:
            await collector.capture(target)
        finally:
            await shutdown(env)
        collector.frozen.update(
            key for key in collector.histories if key.target == target
        )

    def track_server(
        env: temporalio.testing._workflow._HasAServer,
        client: temporalio.client.Client,
        server: Any,
    ) -> None:
        init_server(env, client, server)
        collector.track_server(env)

    monkeypatch.setattr(
        temporalio.service._BridgeServiceClient, "_rpc_call", collect_rpc
    )
    monkeypatch.setattr(
        temporalio.testing._workflow._HasAServer, "__init__", track_server
    )
    monkeypatch.setattr(
        temporalio.testing._workflow._HasAServer, "shutdown", collect_before_shutdown
    )
    with capture_drivers() as drivers:
        yield
        reports = request.node.stash.get(_REPORTS, {})
        if all(report.passed for report in reports.values()):
            await collector.capture()
            collector.in_memory_storage = drivers.snapshot()
