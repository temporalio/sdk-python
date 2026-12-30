from __future__ import annotations

import copy
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

import temporalio.api.history.v1
import temporalio.api.workflowservice.v1
import temporalio.client
from tests.history.corpus import (
    Corpus,
    _publish_directory,
    factory_reference,
    history_fingerprint,
)
from tests.history.in_memory_storage import load_snapshot
from tests.history.plugin import HistoryCollector


def example_factory() -> None:
    pass


def test_factory_rejects_pytest_short_module_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = ModuleType("short_test_module")
    monkeypatch.setattr(module, "example_factory", example_factory, raising=False)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setattr(example_factory, "__module__", module.__name__)
    with pytest.raises(ValueError, match="package-qualified"):
        factory_reference(example_factory)


def history_json(run_id: str = "run", workflow_id: str = "workflow") -> dict[str, Any]:
    return {
        "events": [
            {
                "eventId": "1",
                "eventTime": "2026-01-01T00:00:00Z",
                "eventType": "EVENT_TYPE_WORKFLOW_EXECUTION_STARTED",
                "workflowExecutionStartedEventAttributes": {
                    "workflowType": {"name": "ExampleWorkflow"},
                    "workflowId": workflow_id,
                    "originalExecutionRunId": run_id,
                    "firstExecutionRunId": run_id,
                    "identity": "client",
                    "input": {
                        "payloads": [
                            {
                                "metadata": {"encoding": "anNvbi9wbGFpbg=="},
                                "data": "MQ==",
                            }
                        ]
                    },
                },
            }
        ]
    }


def test_history_factory_reference() -> None:
    assert factory_reference(example_factory) == (
        "tests.history.test_corpus:example_factory"
    )
    with pytest.raises(ValueError, match="module-level"):
        factory_reference(lambda: None)

    def local_factory() -> None:
        pass

    with pytest.raises(ValueError, match="module-level"):
        factory_reference(local_factory)


def test_history_normalization() -> None:
    original = history_json()
    changed = history_json("other-run", "other-workflow")
    changed["events"][0]["eventTime"] = "2027-01-01T00:00:00Z"
    changed["events"][0]["workflowExecutionStartedEventAttributes"]["identity"] = (
        "other"
    )
    assert history_fingerprint(original) == history_fingerprint(changed)
    assert original == history_json()


def test_history_normalization_operational_metadata() -> None:
    original = history_json()
    attrs = original["events"][0]["workflowExecutionStartedEventAttributes"]
    attrs["taskQueue"] = {"name": "queue", "normalName": "queue"}
    attrs["parentWorkflowNamespaceId"] = "namespace-id"
    attrs["firstWorkflowTaskBackoff"] = "0.99s"
    attrs["prevAutoResetPoints"] = {
        "points": [{"createTime": "2026-01-01T00:00:00Z", "runId": "previous"}]
    }
    original["events"].append(
        {
            "taskId": "100",
            "workflowTaskStartedEventAttributes": {
                "requestId": "request",
                "historySizeBytes": "350",
            },
        }
    )
    original["events"].append(
        {
            "workflowTaskCompletedEventAttributes": {
                "sdkMetadata": {"coreUsedFlags": [3, 1, 2]}
            }
        }
    )
    changed = copy.deepcopy(original)
    attrs = changed["events"][0]["workflowExecutionStartedEventAttributes"]
    attrs["taskQueue"]["name"] = "other-queue"
    attrs["taskQueue"]["normalName"] = "other-queue"
    attrs["parentWorkflowNamespaceId"] = "other-namespace-id"
    attrs["firstWorkflowTaskBackoff"] = "0.75s"
    attrs["prevAutoResetPoints"]["points"][0]["createTime"] = "2027-01-01T00:00:00Z"
    changed["events"][1]["taskId"] = "999"
    started = changed["events"][1]["workflowTaskStartedEventAttributes"]
    started["requestId"] = "other-request"
    started["historySizeBytes"] = "348"
    changed["events"][2]["workflowTaskCompletedEventAttributes"]["sdkMetadata"][
        "coreUsedFlags"
    ] = [2, 3, 1]
    assert history_fingerprint(original) == history_fingerprint(changed)
    attrs["taskQueue"]["normalName"] = "unrelated-queue"
    assert history_fingerprint(original) != history_fingerprint(changed)


@pytest.mark.parametrize(
    "change", ["payload", "flags", "relationship", "events", "timer"]
)
def test_history_normalization_preserves_replay_differences(change: str) -> None:
    original = history_json()
    changed = copy.deepcopy(original)
    attrs = changed["events"][0]["workflowExecutionStartedEventAttributes"]
    if change == "payload":
        attrs["input"]["payloads"][0]["data"] = "Mg=="
    elif change == "flags":
        changed["events"].append(
            {
                "workflowTaskCompletedEventAttributes": {
                    "sdkMetadata": {"langUsedFlags": [1]}
                }
            }
        )
    elif change == "relationship":
        attrs["firstExecutionRunId"] = "different-run"
    elif change == "events":
        changed["events"].append(copy.deepcopy(changed["events"][0]))
    else:
        changed["events"].append(
            {"timerStartedEventAttributes": {"startToFireTimeout": "3s"}}
        )
    assert history_fingerprint(original) != history_fingerprint(changed)


def test_history_normalization_preserves_payload_metadata() -> None:
    original = history_json()
    changed = copy.deepcopy(original)
    changed["events"][0]["workflowExecutionStartedEventAttributes"]["input"][
        "payloads"
    ][0]["metadata"]["identity"] = "YQ=="
    assert history_fingerprint(original) != history_fingerprint(changed)


@pytest.mark.parametrize("key", ["identity", "requestId", "workflowId"])
def test_history_normalization_preserves_application_map_keys(key: str) -> None:
    original = history_json()
    original["events"][0]["workflowExecutionStartedEventAttributes"]["memo"] = {
        "fields": {key: {"metadata": {"encoding": "anNvbi9wbGFpbg=="}, "data": "MQ=="}}
    }
    changed = copy.deepcopy(original)
    changed["events"][0]["workflowExecutionStartedEventAttributes"]["memo"]["fields"][
        key
    ]["data"] = "Mg=="
    assert history_fingerprint(original) != history_fingerprint(changed)


def test_history_publish_concurrent(tmp_path: Path) -> None:
    destination = tmp_path / "case"
    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(
            executor.map(
                lambda _: _publish_directory(
                    destination, {"history.json": b"complete"}
                ),
                range(20),
            )
        )
    assert sum(results) == 1
    assert (destination / "history.json").read_bytes() == b"complete"
    assert sorted(tmp_path.iterdir()) == [destination]


@pytest.mark.parametrize(
    "changes",
    [" M tests/example.py\n", "M  scripts/example.py\n", "?? tests/new.py\n"],
)
def test_history_corpus_requires_committed_sources(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    changes: str,
) -> None:
    def check_output(command: list[str], **_kwargs: Any) -> str:
        return "1" * 40 + "\n" if "rev-parse" in command else changes

    monkeypatch.setattr(subprocess, "check_output", check_output)
    with pytest.raises(ValueError, match="requires committed test sources"):
        Corpus(tmp_path / "corpus", tmp_path)


def test_history_factory_must_belong_to_sdk_repository(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def check_output(command: list[str], **_kwargs: Any) -> str:
        return "1" * 40 + "\n" if "rev-parse" in command else ""

    monkeypatch.setattr(subprocess, "check_output", check_output)
    corpus = Corpus(tmp_path / "corpus", tmp_path)
    with pytest.raises(ValueError, match="defined in the SDK repository"):
        corpus.validate_factory(example_factory)


def test_history_corpus_accumulates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "source"
    (source / "tests").mkdir(parents=True)
    (source / "tests" / "example.py").write_text("original source")

    def check_output(command: list[str], **_kwargs: Any) -> str:
        return "1" * 40 + "\n" if "rev-parse" in command else ""

    monkeypatch.setattr(subprocess, "check_output", check_output)
    directory = tmp_path / "corpus"
    corpus = Corpus(directory, source)
    options: dict[str, Any] = {
        "sdk_version": "1.0",
        "test_id": "tests/test_example.py::test_example[value]",
        "factory": "tests.example:make_replayer",
        "environment": "local",
        "namespace": "default",
        "workflow_id": "workflow",
        "run_id": "run",
        "closed": False,
    }
    assert corpus.add(**options, history=history_json())[1]
    assert corpus.add(**options, history=history_json("new-run", "new-workflow"))[1]
    assert not corpus.add(**options, history=history_json())[1]
    distinct = history_json()
    distinct["events"][0]["workflowExecutionStartedEventAttributes"]["attempt"] = 2
    assert corpus.add(**options, history=distinct)[1]
    assert len(list(directory.glob("*/*/*/manifest.json"))) == 3
    assert not (directory / "sources").exists()
    assert not list(directory.rglob("*.py"))
    manifests = [
        json.loads(path.read_text()) for path in directory.glob("*/*/*/manifest.json")
    ]
    assert all(manifest["source_revision"] == "1" * 40 for manifest in manifests)
    assert all(manifest["test_id"] == options["test_id"] for manifest in manifests)
    assert all(manifest["schema_version"] == 2 for manifest in manifests)
    assert all("normalization_version" not in manifest for manifest in manifests)

    stored = {"memory": {"payload-0": b"first", "payload-1": b"first"}}
    assert corpus.add(**options, history=history_json(), in_memory_storage=stored)[1]
    assert not corpus.add(**options, history=history_json(), in_memory_storage=stored)[
        1
    ]
    stored["memory"]["payload-0"] = b"second"
    assert corpus.add(**options, history=history_json(), in_memory_storage=stored)[1]
    storage_manifests = [
        path
        for path in directory.glob("*/*/*/manifest.json")
        if "in_memory_storage" in json.loads(path.read_text())
    ]
    assert len(storage_manifests) == 2
    assert sorted(
        load_snapshot(path.parent, json.loads(path.read_text()))["memory"]["payload-0"]
        for path in storage_manifests
    ) == [b"first", b"second"]
    assert sorted(
        len(list((path.parent / "payloads").glob("*.payload")))
        for path in storage_manifests
    ) == [1, 2]


async def test_history_collects_paginated_children_and_successors() -> None:
    histories = {
        "parent": [
            history_json("parent")["events"][0],
            {
                "eventId": "2",
                "eventType": "EVENT_TYPE_CHILD_WORKFLOW_EXECUTION_STARTED",
                "childWorkflowExecutionStartedEventAttributes": {
                    "namespace": "child-namespace",
                    "workflowExecution": {"workflowId": "child", "runId": "child"},
                },
            },
        ],
        "child": [
            history_json("child", "child")["events"][0],
            {
                "eventId": "2",
                "eventType": "EVENT_TYPE_WORKFLOW_EXECUTION_CONTINUED_AS_NEW",
                "workflowExecutionContinuedAsNewEventAttributes": {
                    "newExecutionRunId": "successor",
                },
            },
        ],
        "successor": history_json("successor", "child")["events"],
    }
    calls: list[tuple[str, str, bytes]] = []

    async def fetch(req: Any, **_kwargs: Any) -> Any:
        calls.append((req.namespace, req.execution.run_id, req.next_page_token))
        events = histories[req.execution.run_id]
        offset = int(req.next_page_token or b"0")
        parsed = temporalio.client.WorkflowHistory.from_json(
            req.execution.workflow_id, {"events": events[offset : offset + 1]}
        )
        return temporalio.api.workflowservice.v1.GetWorkflowExecutionHistoryResponse(
            history=temporalio.api.history.v1.History(events=parsed.events),
            next_page_token=str(offset + 1).encode()
            if offset + 1 < len(events)
            else b"",
        )

    client = SimpleNamespace(
        config=SimpleNamespace(target_host="server"),
        workflow_service=SimpleNamespace(get_workflow_execution_history=fetch),
    )
    collector = HistoryCollector("test", example_factory, "local")  # type: ignore[arg-type]
    collector.record(client, "default", "workflow", "parent")  # type: ignore[arg-type]
    await collector.capture()
    assert {execution.run_id for execution in collector.histories} == {
        "parent",
        "child",
        "successor",
    }
    assert ("default", "parent", b"1") in calls
    assert ("child-namespace", "child", b"1") in calls
    assert ("child-namespace", "successor", b"") in calls
    collector.frozen.update(collector.histories)
    calls.clear()
    await collector.capture()
    assert calls == []


async def test_history_collection_rejects_empty_history() -> None:
    client = SimpleNamespace(
        config=SimpleNamespace(target_host="server"),
        workflow_service=SimpleNamespace(
            get_workflow_execution_history=AsyncMock(
                return_value=temporalio.api.workflowservice.v1.GetWorkflowExecutionHistoryResponse()
            )
        ),
    )
    collector = HistoryCollector("test", example_factory, "local")  # type: ignore[arg-type]
    collector.record(client, "default", "workflow", "run")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="Empty history"):
        await collector.capture()
