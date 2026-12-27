import base64
import copy
import json
import os
import subprocess
from functools import cache
from pathlib import Path
from typing import Any

import pytest

from tests.history.dedup import (
    Equivalence,
    Fingerprints,
    Sources,
    Unresolved,
    structural_history,
)


class MemorySources(Sources):
    def __init__(self, texts: dict[tuple[str, str], str]) -> None:
        super().__init__(Path("."))
        self.texts = texts

    @cache
    def read(self, revision: str, path: str) -> str:
        try:
            return self.texts[revision, path]
        except KeyError:
            raise Unresolved("missing " + path)


WORKFLOW = """
import temporalio.workflow as workflow
from tests.models import transform

@workflow.defn
class Echo:
    @workflow.run
    async def run(self, value: str) -> str:
        return transform(value)
"""
FACTORY = """
import temporalio.worker
from tests.flows import Echo
def make_replayer():
    return temporalio.worker.Replayer(workflows=[Echo], namespace="default")
"""


def setup(
    second_model: str = "def transform(value): return value",
) -> dict[tuple[str, str], str]:
    texts = {}
    for revision in ("old", "new"):
        texts[revision, "tests/flows.py"] = WORKFLOW
        texts[revision, "tests/factory.py"] = FACTORY
        texts[revision, "tests/models.py"] = "def transform(value): return value"
    texts["new", "tests/models.py"] = second_model
    return texts


def fingerprint(texts: dict[tuple[str, str], str], version: str) -> tuple[str, str]:
    return Fingerprints(MemorySources(texts)).case(
        version, "tests.factory:make_replayer", "Echo"
    )


def test_equal_across_commits_and_irrelevant_edits():
    texts = setup()
    texts["new", "tests/flows.py"] += "\n# Comment\nUNUSED = 12\n"
    assert fingerprint(texts, "old") == fingerprint(texts, "new")


def test_helper_change_invalidates_equal_workflow_class():
    texts = setup("def transform(value): return value.upper()")
    assert fingerprint(texts, "old")[0] != fingerprint(texts, "new")[0]


def test_configuration_change_only_invalidates_configuration():
    texts = setup()
    texts["new", "tests/factory.py"] = FACTORY.replace('"default"', '"other"')
    old, new = fingerprint(texts, "old"), fingerprint(texts, "new")
    assert old[0] == new[0]
    assert old[1] != new[1]


def test_module_global_change_is_tracked():
    texts = setup("PREFIX = 'new'\ndef transform(value): return PREFIX + value")
    texts["old", "tests/models.py"] = (
        "PREFIX = 'old'\ndef transform(value): return PREFIX + value"
    )
    assert fingerprint(texts, "old") != fingerprint(texts, "new")


def test_reflection_is_not_assumed_safe():
    texts = setup("def transform(value): return globals()['PREFIX'] + value")
    with pytest.raises(Unresolved, match="reflective"):
        fingerprint(texts, "new")


def test_missing_dependency_is_not_assumed_safe():
    texts = setup("def transform(value): return missing(value)")
    with pytest.raises(Unresolved, match="unbound"):
        fingerprint(texts, "new")


def test_local_helper_import_is_tracked():
    texts = setup("def transform(value): return value.upper()")
    for version in ("old", "new"):
        texts[version, "tests/flows.py"] = WORKFLOW.replace(
            "from tests.models import transform", ""
        ).replace(
            "        return transform(value)",
            "        from tests.models import transform\n        return transform(value)",
        )
    assert fingerprint(texts, "old")[0] != fingerprint(texts, "new")[0]


def test_local_module_import_is_tracked():
    texts = setup("def transform(value): return value.upper()")
    texts["old", "tests/__init__.py"] = texts["new", "tests/__init__.py"] = ""
    for version in ("old", "new"):
        texts[version, "tests/flows.py"] = WORKFLOW.replace(
            "from tests.models import transform", ""
        ).replace(
            "        return transform(value)",
            "        from tests import models as m\n        return m.transform(value)",
        )
    assert fingerprint(texts, "old")[0] != fingerprint(texts, "new")[0]


def test_plain_local_module_import_is_unresolved():
    texts = setup()
    texts["new", "tests/flows.py"] = WORKFLOW.replace(
        "from tests.models import transform", ""
    ).replace(
        "        return transform(value)",
        "        import tests.models\n        return tests.models.transform(value)",
    )
    with pytest.raises(Unresolved, match="unsupported local test-module import"):
        fingerprint(texts, "new")


@pytest.mark.parametrize(
    "statement",
    [
        "if True:\n    PREFIX = 'changed'",
        "try:\n    PREFIX = 'changed'\nexcept Exception:\n    pass",
        "for PREFIX in ['changed']:\n    pass",
        "configure()",
    ],
)
def test_unsupported_module_initialization_is_unresolved(statement: str):
    texts = setup(
        "PREFIX = 'original'\n"
        + statement
        + "\ndef transform(value): return PREFIX + value"
    )
    with pytest.raises(Unresolved, match="unsupported module"):
        fingerprint(texts, "new")


def test_string_annotation_model_is_tracked():
    texts = setup()
    for version in ("old", "new"):
        texts[version, "tests/flows.py"] = WORKFLOW.replace(
            "from tests.models import transform",
            "from tests.models import transform, Input",
        ).replace("value: str", 'value: "Input"')
        texts[version, "tests/models.py"] += (
            f"\nclass Input:\n    version = {version!r}\n"
        )
    assert fingerprint(texts, "old")[0] != fingerprint(texts, "new")[0]


def test_feature_flags_and_payloads_are_preserved():
    history: dict[str, Any] = {
        "events": [
            {
                "workflowTaskCompletedEventAttributes": {
                    "sdkMetadata": {"sdkVersion": "1.0", "coreUsedFlags": [2, 1]},
                    "workerVersion": {"buildId": "a" * 32},
                }
            }
        ]
    }
    other = copy.deepcopy(history)
    attrs = other["events"][0]["workflowTaskCompletedEventAttributes"]
    attrs["sdkMetadata"]["sdkVersion"] = "2.0"
    attrs["workerVersion"]["buildId"] = "b" * 32
    assert structural_history(history) == structural_history(other)
    attrs["sdkMetadata"]["coreUsedFlags"].append(3)
    assert structural_history(history) != structural_history(other)


def test_explicit_versioning_is_not_normalized():
    history = {
        "events": [
            {
                "workflowTaskCompletedEventAttributes": {
                    "workerVersion": {"buildId": "a" * 32, "useVersioning": True},
                }
            }
        ]
    }
    other = copy.deepcopy(history)
    other["events"][0]["workflowTaskCompletedEventAttributes"]["workerVersion"][
        "buildId"
    ] = "b" * 32
    assert structural_history(history) != structural_history(other)


def test_application_payload_contents_are_not_significant():
    history = {
        "events": [
            {
                "workflowExecutionStartedEventAttributes": {
                    "input": {
                        "payloads": [
                            {
                                "metadata": {"encoding": "anNvbi9wbGFpbg=="},
                                "data": "MQ==",
                            }
                        ]
                    },
                }
            }
        ]
    }
    other = copy.deepcopy(history)
    other["events"][0]["workflowExecutionStartedEventAttributes"]["input"]["payloads"][
        0
    ]["data"] = "Mg=="
    assert structural_history(history) == structural_history(other)


def test_workflow_that_observes_build_id_is_not_matched():
    texts = setup()
    texts["new", "tests/flows.py"] = WORKFLOW.replace(
        "transform(value)", "workflow.info().get_current_build_id()"
    )
    with pytest.raises(Unresolved, match="version metadata"):
        fingerprint(texts, "new")


def test_augmented_global_changes_are_tracked():
    texts = setup()
    for version in ("old", "new"):
        texts[version, "tests/models.py"] = (
            f"PREFIX = 'a'\nPREFIX += {version!r}\ndef transform(value): return PREFIX + value"
        )
    assert fingerprint(texts, "old") != fingerprint(texts, "new")


def test_module_doc_observation_is_not_assumed_safe():
    texts = setup("def transform(value): return __doc__ + value")
    with pytest.raises(Unresolved, match="module introspection"):
        fingerprint(texts, "new")


def sample_history(value: str = "one") -> dict[str, Any]:
    return {
        "events": [
            {
                "eventId": "1",
                "eventType": "EVENT_TYPE_WORKFLOW_EXECUTION_STARTED",
                "workflowExecutionStartedEventAttributes": {
                    "workflowType": {"name": "Echo"},
                    "input": {
                        "payloads": [
                            {
                                "metadata": {"encoding": "anNvbi9wbGFpbg=="},
                                "data": base64.b64encode(
                                    json.dumps(value).encode()
                                ).decode(),
                            }
                        ]
                    },
                },
            }
        ]
    }


def manifest(**changes: Any) -> dict[str, Any]:
    return {
        "source_revision": "old",
        "replay_factory": "tests.factory:make_replayer",
        "workflow_type": "Echo",
        "workflow_environment": "local",
        "sdk_version": "1.0",
        "test_id": "tests/test_a.py::test_a",
        **changes,
    }


def equivalence(texts: dict[tuple[str, str], str] | None = None) -> Equivalence:
    result = Equivalence(Path("."))
    result.fingerprints = Fingerprints(MemorySources(texts or setup()))
    return result


def test_one_rule_ignores_test_commit_and_sdk_identity():
    e = equivalence()
    old = e.key(manifest(), sample_history("old"))
    new = e.key(
        manifest(
            source_revision="new", sdk_version="2.0", test_id="tests/test_b.py::test_b"
        ),
        sample_history("new"),
    )
    assert old is not None and old == new
    # The same rule applies with the same producing SDK and source commit.
    assert old == e.key(manifest(test_id="different"), sample_history("different"))


def test_replay_environments_remain_covered():
    e = equivalence()
    assert e.key(manifest(), sample_history()) != e.key(
        manifest(workflow_environment="time-skipping-v2"), sample_history()
    )


def test_unresolved_code_keeps_case_instead_of_guessing():
    e = equivalence(setup("def transform(value): return missing(value)"))
    assert e.key(manifest(source_revision="new"), sample_history()) is None
    assert e.unresolved
    report = e.report()
    assert report["unresolved_cases"][0]["test_id"] == manifest()["test_id"]
    assert report["unresolved_cases"][0]["source_revision"] == "new"
    assert "unbound" in report["unresolved_cases"][0]["reason"]


def test_reset_point_auto_build_ids_use_same_symbols():
    def history(build: str, versioned: bool = False) -> dict[str, Any]:
        return {
            "events": [
                {
                    "workflowExecutionStartedEventAttributes": {
                        "prevAutoResetPoints": {
                            "points": [{"buildId": build, "resettable": True}]
                        },
                    }
                },
                {
                    "workflowTaskCompletedEventAttributes": {
                        "workerVersion": {"buildId": build, "useVersioning": versioned},
                    }
                },
            ]
        }

    assert structural_history(history("a" * 32)) == structural_history(
        history("b" * 32)
    )
    assert structural_history(history("a" * 32, True)) != structural_history(
        history("b" * 32, True)
    )


def test_control_marker_payloads_stay_significant():
    def marker(name: str, value: str) -> dict[str, Any]:
        return {
            "events": [
                {
                    "markerRecordedEventAttributes": {
                        "markerName": name,
                        "details": {
                            "data": {
                                "payloads": [
                                    {
                                        "metadata": {"encoding": "anNvbi9wbGFpbg=="},
                                        "data": value,
                                    }
                                ]
                            }
                        },
                    }
                }
            ]
        }

    for name in ("core_patch", "LocalActivity", "unknown"):
        assert structural_history(marker(name, "MQ==")) != structural_history(
            marker(name, "Mg==")
        )


def test_recorded_local_activity_marker_result_is_application_data():
    # Unmodified marker attributes from the 1.30.0 corpus's
    # CancelActivityWorkflow recording.
    marker = json.loads(
        (Path(__file__).parent / "fixtures/local-activity-marker.json").read_text()
    )
    history = {"events": [{"markerRecordedEventAttributes": marker}]}
    other = copy.deepcopy(history)
    details = other["events"][0]["markerRecordedEventAttributes"]["details"]
    details["result"]["payloads"][0]["data"] = "ImRpZmZlcmVudCI="
    assert structural_history(history) == structural_history(other)
    details["data"]["payloads"][0]["data"] = "e30="
    assert structural_history(history) != structural_history(other)


def test_payload_encoding_and_presence_are_structure():
    first = sample_history()
    second = copy.deepcopy(first)
    payloads = second["events"][0]["workflowExecutionStartedEventAttributes"]["input"][
        "payloads"
    ]
    payloads[0]["metadata"]["encoding"] = "YmluYXJ5L3BsYWlu"
    assert structural_history(first) != structural_history(second)
    payloads[0] = first["events"][0]["workflowExecutionStartedEventAttributes"][
        "input"
    ]["payloads"][0]
    payloads.append(copy.deepcopy(payloads[0]))
    assert structural_history(first) != structural_history(second)


def test_stored_application_values_are_not_extra_coverage():
    from temporalio.api.common.v1 import Payload

    e = equivalence()

    def stored(data: bytes) -> dict[str, dict[str, bytes]]:
        return {
            "memory": {
                "payload-0": Payload(
                    metadata={"encoding": b"json/plain"}, data=data
                ).SerializeToString()
            }
        }

    key = e.key(manifest(), sample_history(), stored(b'"one"'))
    assert key is not None
    assert key == e.key(manifest(), sample_history(), stored(b'"two"'))
    assert key != e.key(
        manifest(), sample_history(), {"other": stored(b'"two"')["memory"]}
    )


@pytest.fixture
def repository(tmp_path: Path) -> Path:
    source = tmp_path / "sdk"
    source.mkdir()
    for (revision, path), text in setup().items():
        if revision != "old":
            continue
        target = source / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    for command in (
        ["git", "init", "--quiet"],
        ["git", "add", "."],
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "--quiet",
            "-m",
            "Test sources",
        ],
    ):
        subprocess.run(
            command,
            cwd=source,
            check=True,
            env={
                **os.environ,
                "GIT_EDITOR": "true",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_NOSYSTEM": "1",
            },
        )
    return source


def options(value: str = "one", **changes: Any) -> dict[str, Any]:
    return {
        "sdk_version": "1.0",
        "test_id": "tests/test_a.py::test_a",
        "factory": "tests.factory:make_replayer",
        "environment": "local",
        "namespace": "default",
        "workflow_id": "workflow",
        "run_id": "run",
        "closed": False,
        "history": sample_history(value),
        **changes,
    }


def test_collection_preserves_variants_across_tests_runs_and_versions(
    repository: Path, tmp_path: Path
):
    from tests.history.corpus import Corpus

    output = tmp_path / "corpus"
    corpus = Corpus(output, repository)
    assert corpus.add(**options())
    assert corpus.add(**options("other", test_id="another-test"))
    assert Corpus(output, repository).add(**options("new", sdk_version="2.0"))
    assert not corpus.add(**options())
    paths = list(output.glob("*/*/*/manifest.json"))
    assert len(paths) == 3
    assert corpus.report()["counts"] == {
        "candidates": 3,
        "retained": 2,
        "exact_duplicates": 1,
    }


def test_publication_plan_deduplicates_within_a_release(
    repository: Path, tmp_path: Path
):
    from tests.history.corpus import Corpus
    from tests.history.dedup import publication_plan

    source, baseline = tmp_path / "fresh", tmp_path / "baseline"
    baseline.mkdir()
    corpus = Corpus(source, repository)
    assert corpus.add(**options())
    assert corpus.add(**options("two"))
    assert corpus.report()["counts"] == {"candidates": 2, "retained": 2}
    assert len(list(source.glob("*/*/*/manifest.json"))) == 2
    output = source / "deduplication.json"
    publication_plan(repository, source, baseline, output)
    plan = json.loads(output.read_text())
    assert len(plan["duplicates"]) == 1
    assert (
        next(iter(plan["duplicates"].values()))["representative"]["origin"] == "source"
    )
    assert "unresolved_cases" in plan["analysis"]


def test_explicit_baseline_is_not_modified(repository: Path, tmp_path: Path):
    from tests.history.corpus import Corpus
    from tests.history.dedup import publication_plan

    approved = tmp_path / "approved"
    assert Corpus(approved, repository).add(**options())
    before = {
        p.relative_to(approved): p.read_bytes()
        for p in approved.rglob("*")
        if p.is_file()
    }
    fresh = tmp_path / "fresh"
    assert Corpus(fresh, repository).add(**options("new", sdk_version="2.0"))
    plan = tmp_path / "plan.json"
    publication_plan(repository, fresh, approved, plan)
    assert len(json.loads(plan.read_text())["duplicates"]) == 1
    assert before == {
        p.relative_to(approved): p.read_bytes()
        for p in approved.rglob("*")
        if p.is_file()
    }


def test_workers_keep_equivalent_variants_for_validation(
    repository: Path, tmp_path: Path
):
    from tests.history.corpus import Corpus

    output = tmp_path / "corpus"
    first, second = Corpus(output, repository), Corpus(output, repository)
    assert first.add(**options())
    assert second.add(**options("different", test_id="second-worker"))
    assert len(list(output.glob("*/*/*/manifest.json"))) == 2


def test_publication_plan_leaves_validated_cases_intact(
    repository: Path, tmp_path: Path
):
    from tests.history.corpus import Corpus
    from tests.history.dedup import publication_plan

    baseline = tmp_path / "baseline"
    source = tmp_path / "fresh"
    assert Corpus(baseline, repository).add(**options())
    assert Corpus(source, repository).add(**options("new", sdk_version="2.0"))
    before = {
        p.relative_to(source): p.read_bytes() for p in source.rglob("*") if p.is_file()
    }
    plan = tmp_path / "deduplication.json"
    publication_plan(repository, source, baseline, plan)
    decisions = json.loads(plan.read_text())["duplicates"]
    assert len(decisions) == 1
    assert next(iter(decisions.values()))["representative"]["origin"] == "baseline"
    assert before == {
        p.relative_to(source): p.read_bytes() for p in source.rglob("*") if p.is_file()
    }


@pytest.mark.parametrize("loading", [False, True])
def test_expected_failures_are_not_baseline_representatives(
    repository: Path, tmp_path: Path, loading: bool
):
    from tests.history.corpus import Corpus
    from tests.history.dedup import Index

    output = tmp_path / "corpus"
    assert Corpus(output, repository).add(**options())
    case = next(output.glob("*/*/*/manifest.json"))
    policy = repository / "tests/history/expected-failures.json"
    policy.parent.mkdir()
    policy.write_text(
        json.dumps(
            {
                "version": 1,
                "expected_failures": (
                    [] if loading else [{"case": case.relative_to(output).as_posix()}]
                ),
                "expected_load_failures": (
                    [{"cases": [case.relative_to(output).as_posix()]}]
                    if loading
                    else []
                ),
            }
        )
    )
    assert not Index(repository, [output]).cases
