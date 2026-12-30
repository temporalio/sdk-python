import base64
import copy
import json
import os
import subprocess
from collections.abc import Mapping
from functools import cache
from pathlib import Path
from typing import Any

import pytest

from tests.history.dedup import (
    Equivalence,
    Fingerprints,
    Sources,
    Unresolved,
    core_fingerprints,
    same_test_key,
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


def test_matching_initializers_allow_unrelated_edits():
    texts = setup()
    for version in ("old", "new"):
        texts[version, "tests/models.py"] = (
            "from tests.settings import initialize\n"
            "STATE = initialize()\n"
            "assert isinstance(STATE, set)\n" + texts[version, "tests/models.py"]
        )
        texts[version, "tests/settings.py"] = "def initialize(): return set()"
    texts["new", "tests/models.py"] += "\n\ndef unrelated_test(): pass\n"
    assert fingerprint(texts, "old") == fingerprint(texts, "new")

    texts["new", "tests/settings.py"] = 'def initialize(): return {"different"}'
    assert fingerprint(texts, "old") != fingerprint(texts, "new")


def test_initializer_order_relative_to_bound_defaults_is_tracked():
    texts = setup()
    setup_source = "OPTIONS = []\ndef configure(): OPTIONS.append('prefix')\n"
    effect = "UNUSED = configure()\n"
    helper = (
        "def transform(value, options=tuple(OPTIONS)): return str(options) + value\n"
    )
    texts["old", "tests/models.py"] = setup_source + effect + helper
    texts["new", "tests/models.py"] = setup_source + helper + effect
    assert fingerprint(texts, "old") != fingerprint(texts, "new")


def test_order_and_contents_of_unreferenced_initializers_are_tracked():
    texts = setup()
    helper = texts["old", "tests/models.py"]
    prefix = "OPTIONS = []\n"
    first = "LEFT = OPTIONS.append('a')\n"
    second = "RIGHT = OPTIONS.append('b')\n"
    texts["old", "tests/models.py"] = prefix + first + second + helper
    texts["new", "tests/models.py"] = prefix + second + first + helper
    assert fingerprint(texts, "old") != fingerprint(texts, "new")
    texts["new", "tests/models.py"] = (
        prefix + first + second + "assert OPTIONS\n" + helper
    )
    assert fingerprint(texts, "old") != fingerprint(texts, "new")


@pytest.mark.parametrize(
    ("initializer", "reason"),
    [
        ("STATE = unknown()", "unbound"),
        ("unknown()", "unbound"),
        ('STATE = globals()["initialize"]()', "reflective"),
        (
            'from importlib import import_module as load\nSTATE = load("tests.models")',
            "dynamic import",
        ),
        ("assert (STATE := set())", "unsupported module initialization"),
    ],
)
def test_untracked_initializer_dependencies_are_unresolved(
    initializer: str, reason: str
):
    texts = setup(initializer + "\ndef transform(value): return value")
    with pytest.raises(Unresolved, match=reason):
        fingerprint(texts, "new")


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


def test_workflow_that_observes_build_id_is_not_matched():
    texts = setup()
    texts["new", "tests/flows.py"] = WORKFLOW.replace(
        "transform(value)", "workflow.info().get_current_build_id()"
    )
    with pytest.raises(Unresolved, match="version metadata"):
        fingerprint(texts, "new")


@pytest.mark.parametrize(
    "effect",
    [
        "ALIAS += [True]",
        "ALIAS[:] = [True]",
    ],
)
def test_mutation_through_a_module_global_alias_is_unresolved(effect: str):
    texts = setup()
    factory = FACTORY.replace(
        'namespace="default"', 'namespace="other" if OPTIONS else "default"'
    )
    texts["old", "tests/factory.py"] = "OPTIONS = []\nALIAS = OPTIONS\n" + factory
    texts["new", "tests/factory.py"] = (
        "OPTIONS = []\nALIAS = OPTIONS\n" + effect + "\n" + factory
    )
    comparator = equivalence(texts)
    assert comparator.key(manifest(), "core-key", {}) is not None
    assert comparator.key(manifest(source_revision="new"), "core-key", {}) is None
    assert "unsupported module" in comparator.unresolved_cases[0]["reason"]


@pytest.mark.parametrize(
    "effect", ["ALIAS.append(True)", "UNUSED = ALIAS.append(True)"]
)
def test_initializer_that_mutates_an_alias_changes_the_key(effect: str):
    texts = setup()
    factory = FACTORY.replace(
        'namespace="default"', 'namespace="other" if OPTIONS else "default"'
    )
    prefix = "OPTIONS = []\nALIAS = OPTIONS\n"
    texts["old", "tests/factory.py"] = prefix + factory
    texts["new", "tests/factory.py"] = prefix + effect + "\n" + factory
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
    old = e.key(manifest(), "core-key", {})
    new = e.key(
        manifest(
            source_revision="new", sdk_version="2.0", test_id="tests/test_b.py::test_b"
        ),
        "core-key",
        {},
    )
    assert old is not None and old == new
    # The same rule applies with the same producing SDK and source commit.
    assert old == e.key(manifest(test_id="different"), "core-key", {})


def test_replay_environments_remain_covered():
    e = equivalence()
    assert e.key(manifest(), "core-key", {}) != e.key(
        manifest(workflow_environment="time-skipping-v2"), "core-key", {}
    )


def test_unresolved_code_keeps_case_instead_of_guessing():
    e = equivalence(setup("def transform(value): return missing(value)"))
    assert e.key(manifest(source_revision="new"), "core-key", {}) is None
    assert e.unresolved
    report = e.report()
    assert report["unresolved_cases"][0]["test_id"] == manifest()["test_id"]
    assert report["unresolved_cases"][0]["source_revision"] == "new"
    assert "unbound" in report["unresolved_cases"][0]["reason"]


def test_same_test_key_requires_matching_case_inputs():
    case = manifest(source_revision="new")
    key = same_test_key(case, "core-key", {})
    assert key is not None
    for field, value in (
        ("source_revision", "missing"),
        ("sdk_version", "2.0"),
        ("test_id", "another-test"),
        ("replay_factory", "tests.factory:another_replayer"),
        ("workflow_type", "OtherWorkflow"),
        ("workflow_environment", "time-skipping-v2"),
    ):
        assert same_test_key({**case, field: value}, "core-key", {}) != key
    assert same_test_key(case, "different-core-key", {}) != key
    assert same_test_key(case, "core-key", {"memory": {"claim": b"data"}}) != key
    assert same_test_key(case, Unresolved("Core error"), {}) is None


def test_rebound_import_keeps_cases_with_early_bound_defaults():
    texts = setup("def transform(value): return value.upper()")
    for revision in ("old", "new"):
        texts[revision, "tests/flows.py"] = WORKFLOW.replace(
            "@workflow.defn",
            """
def apply(value, converter=transform):
    return converter(value)

from tests.other import transform

@workflow.defn""",
        ).replace("return transform(value)", "return apply(value)")
        texts[revision, "tests/other.py"] = "def transform(value): return value"

    e = equivalence(texts)
    for revision in ("old", "new"):
        assert e.key(manifest(source_revision=revision), "core-key", {}) is None
    assert e.report()["unresolved_reasons"] == {
        "rebound import tests.flows:transform": 2
    }


@pytest.mark.parametrize(
    "extra_import", ["import temporalio.worker", "import temporalio.converter"]
)
def test_repeated_imports_binding_the_same_module_are_resolved(extra_import: str):
    texts = setup()
    texts["new", "tests/factory.py"] = extra_import + "\n" + FACTORY
    assert fingerprint(texts, "old") == fingerprint(texts, "new")


def test_different_module_imported_under_same_alias_is_unresolved():
    texts = setup()
    texts["new", "tests/factory.py"] += "\nimport collections as temporalio\n"
    with pytest.raises(Unresolved, match="rebound import tests.factory:temporalio"):
        fingerprint(texts, "new")


@pytest.fixture
def core_history() -> Path:
    executable = os.environ.get("TEMPORAL_TEST_CORE_HISTORY")
    if not executable:
        pytest.skip("set TEMPORAL_TEST_CORE_HISTORY to the pinned Core comparator")
    path = Path(executable).resolve()
    assert path.is_file(), path
    return path


def test_recorded_local_activity_marker_result_is_application_data(
    core_history: Path, tmp_path: Path
):
    # Unmodified marker attributes from the 1.30.0 corpus's
    # CancelActivityWorkflow recording.
    marker = json.loads(
        (Path(__file__).parent / "fixtures/local-activity-marker.json").read_text()
    )
    history = {"events": [{"markerRecordedEventAttributes": marker}]}
    other = copy.deepcopy(history)
    details = other["events"][0]["markerRecordedEventAttributes"]["details"]
    details["result"]["payloads"][0]["data"] = "ImRpZmZlcmVudCI="
    third = copy.deepcopy(other)
    third["events"][0]["markerRecordedEventAttributes"]["details"]["data"]["payloads"][
        0
    ]["data"] = "e30="
    paths = [tmp_path / f"{i}.json" for i in range(3)]
    for path, value in zip(paths, (history, other, third), strict=True):
        path.write_text(json.dumps(value))
    first, equivalent, different = core_fingerprints(core_history, paths)
    assert isinstance(first, str)
    assert first == equivalent
    assert isinstance(different, str)
    assert first != different


def test_different_archived_payload_bytes_are_not_equivalent():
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

    key = e.key(manifest(), "core-key", stored(b'"one"'))
    assert key is not None
    assert key != e.key(manifest(), "core-key", stored(b'"two"'))
    assert key != e.key(manifest(), "core-key", {"other": stored(b'"one"')["memory"]})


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


def test_publication_plan_deduplicates_within_a_release(
    repository: Path, tmp_path: Path, core_history: Path
):
    from tests.history.corpus import Corpus
    from tests.history.dedup import publication_plan

    source, baseline = tmp_path / "fresh", tmp_path / "baseline"
    baseline.mkdir()
    corpus = Corpus(source, repository)
    assert corpus.add(**options())
    assert corpus.add(**options("two"))
    assert len(list(source.glob("*/*/*/manifest.json"))) == 2
    output = source / "deduplication.json"
    publication_plan(repository, source, baseline, output, core_history)
    plan = json.loads(output.read_text())
    assert len(plan["duplicates"]) == 1
    assert (
        next(iter(plan["duplicates"].values()))["representative"]["origin"] == "source"
    )
    assert "unresolved_cases" in plan["analysis"]


def test_publication_plan_uses_same_test_key_only_for_fresh_cases(
    repository: Path,
    tmp_path: Path,
    core_history: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    from tests.history.corpus import Corpus
    from tests.history.dedup import publication_plan

    factory = repository / "tests/factory.py"
    factory.write_text(factory.read_text() + "\nif True:\n    STATE = set()\n")
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-qam",
            "Add unresolved module initialization",
        ],
        cwd=repository,
        check=True,
    )
    source, baseline = tmp_path / "fresh", tmp_path / "baseline"
    assert Corpus(baseline, repository).add(**options())
    corpus = Corpus(source, repository)
    assert corpus.add(**options("two"))
    assert corpus.add(**options("three"))
    assert corpus.add(**options("four", test_id="another-test"))

    original_source_key = Equivalence.source_key
    analyzed: list[str] = []

    def source_key(
        self: Equivalence, manifest: Mapping[str, Any]
    ) -> tuple[str, str] | None:
        analyzed.append(manifest["test_id"])
        return original_source_key(self, manifest)

    monkeypatch.setattr(Equivalence, "source_key", source_key)
    plan_path = source / "deduplication.json"
    publication_plan(repository, source, baseline, plan_path, core_history)
    duplicates = json.loads(plan_path.read_text())["duplicates"]
    assert len(duplicates) == 1
    representative = next(iter(duplicates.values()))["representative"]
    assert representative["origin"] == "source"
    manifest_path = source / representative["path"] / "manifest.json"
    assert json.loads(manifest_path.read_text())["test_id"] == options()["test_id"]
    assert sorted(analyzed) == [
        "another-test",
        options()["test_id"],
        options()["test_id"],
    ]


def test_explicit_baseline_is_not_modified(
    repository: Path, tmp_path: Path, core_history: Path
):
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
    corpus = Corpus(fresh, repository)
    assert corpus.add(**options("new", sdk_version="2.0"))
    assert corpus.add(**options("repeat", sdk_version="2.0"))
    plan = tmp_path / "plan.json"
    publication_plan(repository, fresh, approved, plan, core_history)
    duplicates = json.loads(plan.read_text())["duplicates"]
    assert len(duplicates) == 2
    assert all(
        case["representative"]["origin"] == "baseline" for case in duplicates.values()
    )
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
    repository: Path, tmp_path: Path, core_history: Path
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
    publication_plan(repository, source, baseline, plan, core_history)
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
    assert not Index(repository, output, tmp_path / "not-invoked").cases


def test_publication_plan_keeps_core_differences_and_unresolved_inputs(
    repository: Path, tmp_path: Path, core_history: Path
):
    from tests.history.corpus import Corpus
    from tests.history.dedup import publication_plan

    baseline = tmp_path / "baseline"
    source = tmp_path / "fresh"
    manual = Corpus(baseline, repository)
    recorded = Corpus(source, repository)
    assert manual.add(**options())
    assert recorded.add(**options("equivalent", test_id="equivalent"))
    future = sample_history()
    payload = future["events"][0]["workflowExecutionStartedEventAttributes"]["input"][
        "payloads"
    ][0]
    payload["futureField"] = 1
    assert recorded.add(**options(history=future, test_id="future field"))
    assert recorded.add(**options(history=future, test_id="lossy number"))
    assert recorded.add(
        **options(
            test_id="extra event",
            history={"events": [*sample_history()["events"], {"eventId": "2"}]},
        )
    )
    cases = {
        json.loads(manifest_path.read_text())["test_id"]: manifest_path.parent
        for manifest_path in source.glob("*/*/*/manifest.json")
    }
    lossy = cases["lossy number"] / "history.json"
    lossy.write_text(
        lossy.read_text().replace(
            '"futureField": 1', '"futureField": 1.25000000000000001'
        )
    )
    output = source / "deduplication.json"
    publication_plan(repository, source, baseline, output, core_history)
    plan = json.loads(output.read_text())
    assert set(plan["duplicates"]) == {
        cases["equivalent"].relative_to(source).as_posix()
    }
    unresolved = plan["analysis"]["unresolved_cases"]
    assert [case["test_id"] for case in unresolved] == ["lossy number"]
    assert unresolved[0]["reason"].startswith("core-history: numeric literal")
    assert len(list(source.glob("*/*/*/manifest.json"))) == len(cases)
