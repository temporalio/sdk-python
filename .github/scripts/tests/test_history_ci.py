"""Standalone tests: release orchestration must not depend on a built SDK."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import history_ci
import publish_history_corpus

VERSION = "1.38.0"
REVISION = "b" * 40


class HistoryWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.source = self.root / "generated"
        self.destination = self.root / "approved"
        self.local = self.make_case("local", "1")
        self.other = self.make_case("local", "2")

    def make_case(self, environment, digit):
        folder = self.source / VERSION / ("a" * 64) / (digit * 64)
        folder.mkdir(parents=True)
        manifest = {
            "schema_version": 2,
            "normalization_version": 1,
            "sdk_version": VERSION,
            "source_revision": REVISION,
            "test_id": "tests/test_example.py::test_example",
            "replay_factory": "tests.test_example:make_replayer",
            "workflow_environment": environment,
            "fingerprint": digit * 64,
            "history": "history.json",
            "workflow_id": "first-run",
        }
        (folder / "manifest.json").write_text(json.dumps(manifest))
        (folder / "history.json").write_text('{"events":[]}')
        return folder

    def change_manifest(self, folder, **changes):
        path = folder / "manifest.json"
        value = json.loads(path.read_text())
        value.update(changes)
        path.write_text(json.dumps(value))

    def test_ref_requires_full_immutable_sha(self):
        path = self.root / "pin"
        path.write_text(REVISION + "\n")
        self.assertEqual(history_ci.corpus_ref(path), REVISION)
        for bad in ("main", "abc123", "b" * 39, REVISION + "\nextra"):
            path.write_text(bad)
            with self.assertRaises(ValueError):
                history_ci.corpus_ref(path)

    def test_check_requires_each_generation_environment(self):
        self.change_manifest(self.other, workflow_environment="time-skipping-v2")
        result = history_ci.cases(
            self.source,
            version=VERSION,
            revision=REVISION,
            environments=["local", "time-skipping-v2"],
        )
        self.assertEqual(len(result), 2)
        with self.assertRaisesRegex(ValueError, "environments"):
            history_ci.cases(self.source, environments=["missing"])
        with self.assertRaisesRegex(ValueError, "No history cases"):
            history_ci.cases(self.root / "empty")

    def test_check_rejects_wrong_version_revision_and_identity(self):
        for version, revision in (("1.0.0", None), (None, "c" * 40)):
            with self.assertRaises(ValueError):
                history_ci.cases(self.source, version=version, revision=revision)
        self.change_manifest(self.local, fingerprint="3" * 64)
        with self.assertRaisesRegex(ValueError, "identity"):
            history_ci.cases(self.source)

    def test_fresh_requires_accounted_enrollment_and_exact_inventory(self):
        report_path = self.source / "export-report.json"
        test_id = "tests/test_example.py::test_example"
        paths = [
            p.relative_to(self.source).as_posix() for p in (self.local, self.other)
        ]
        report = {
            "version": 2,
            "enrolled": [test_id, "skipped", "unprocessed", "no_start"],
            "outcomes": {
                test_id: {
                    "status": "passed",
                    "cases": paths,
                    "executions": 2,
                    "unprocessed": 0,
                    "excluded": 0,
                },
                "skipped": {"status": "skipped"},
                "unprocessed": {
                    "status": "passed",
                    "cases": [],
                    "executions": 1,
                    "unprocessed": 1,
                    "excluded": 0,
                },
                "no_start": {
                    "status": "passed",
                    "cases": [],
                    "executions": 0,
                    "unprocessed": 0,
                    "excluded": 0,
                    "no_start_reason": "Fails before sending the start.",
                },
            },
            "counts": {"candidates": 2, "retained": 2},
        }

        def check():
            report_path.write_text(json.dumps(report))
            history_ci.check_fresh(self.source, version=VERSION, revision=REVISION)

        check()
        reason = report["outcomes"]["no_start"].pop("no_start_reason")
        with self.assertRaisesRegex(ValueError, "No workflow executions observed"):
            check()
        report["outcomes"]["no_start"]["no_start_reason"] = reason
        report["enrolled"].append("did_not_finish")
        with self.assertRaisesRegex(ValueError, "enrollment mismatch"):
            check()
        report["enrolled"].pop()
        paths.pop()
        with self.assertRaisesRegex(ValueError, "Unaccounted workflow executions"):
            check()
        report["outcomes"][test_id]["executions"] = 1
        with self.assertRaisesRegex(ValueError, "manifest mismatch"):
            check()
        self.change_manifest(self.other, workflow_environment="time-skipping-v2")
        with self.assertRaisesRegex(ValueError, "requires local-server histories"):
            check()

    def test_append_and_rerun_keep_first_normalized_representative(self):
        self.assertEqual(
            history_ci.append_cases(self.source, self.destination, VERSION, REVISION), 4
        )
        self.change_manifest(self.local, workflow_id="different-run")
        (self.local / "history.json").write_text(
            '{"events":[], "different_timestamp":true}'
        )
        self.assertEqual(
            history_ci.append_cases(self.source, self.destination, VERSION, REVISION), 0
        )
        retained = self.destination / self.local.relative_to(self.source)
        self.assertEqual(
            json.loads((retained / "manifest.json").read_text())["workflow_id"],
            "first-run",
        )
        self.assertEqual((retained / "history.json").read_text(), '{"events":[]}')

    def test_append_rejects_time_skipping_before_any_writes(self):
        self.change_manifest(self.other, workflow_environment="time-skipping-v2")
        with self.assertRaisesRegex(ValueError, "Only local-server histories"):
            history_ci.append_cases(self.source, self.destination, VERSION, REVISION)
        self.assertFalse(self.destination.exists())

    def test_append_refuses_conflicting_recipe_without_modification(self):
        history_ci.append_cases(self.source, self.destination, VERSION, REVISION)
        self.change_manifest(self.local, test_id="a-different-test")
        with self.assertRaisesRegex(ValueError, "identity"):
            history_ci.append_cases(self.source, self.destination, VERSION, REVISION)

    def test_append_validates_payloads_before_any_writes(self):
        data = b"\x00\x01payload"
        checksum = hashlib.sha256(data).hexdigest()
        name = f"payloads/{checksum}.payload"
        payload = self.local / name
        payload.parent.mkdir()
        payload.write_bytes(data)
        self.change_manifest(
            self.local,
            in_memory_storage={
                "version": 1,
                "drivers": {
                    "memory": {"payload-0": {"file": name, "sha256": checksum}}
                },
            },
        )
        payload.write_bytes(b"corrupt")
        with self.assertRaisesRegex(ValueError, "checksum"):
            history_ci.append_cases(self.source, self.destination, VERSION, REVISION)
        self.assertFalse(self.destination.exists())
        payload.write_bytes(data)
        self.assertEqual(
            history_ci.append_cases(self.source, self.destination, VERSION, REVISION), 5
        )

    def test_append_rejects_extra_files_and_symlinks(self):
        extra = self.local / "script.py"
        extra.write_text("not corpus data")
        with self.assertRaisesRegex(ValueError, "case files"):
            history_ci.append_cases(self.source, self.destination, VERSION, REVISION)
        extra.unlink()
        extra.symlink_to(self.local / "history.json")
        with self.assertRaisesRegex(ValueError, "Symlinks"):
            history_ci.append_cases(self.source, self.destination, VERSION, REVISION)
        self.assertFalse(self.destination.exists())

    def plan(self, folder, previous, origin="baseline"):
        root = self.source if origin == "source" else self.destination
        decision = {
            "digest": history_ci.case_digest(folder),
            "representative": {
                "origin": origin,
                "path": previous.relative_to(root).as_posix(),
                "digest": history_ci.case_digest(previous),
            },
        }
        (self.source / "deduplication.json").write_text(
            json.dumps(
                {
                    "version": 2,
                    "duplicates": {
                        folder.relative_to(self.source).as_posix(): decision
                    },
                }
            )
        )

    def older_representative(self):
        previous = self.destination / "1.0" / ("b" * 64) / ("c" * 64)
        shutil.copytree(self.local, previous)
        return previous

    def test_append_uses_baseline_plan_without_loading_sdk(self):
        previous = self.older_representative()
        self.plan(self.local, previous)
        self.assertEqual(
            history_ci.append_cases(self.source, self.destination, VERSION, REVISION), 2
        )
        self.assertFalse(
            (self.destination / self.local.relative_to(self.source)).exists()
        )
        self.assertTrue((previous / "history.json").exists())

    def test_append_rejects_plan_from_python_comparator(self):
        path = self.source / "deduplication.json"
        path.write_text(json.dumps({"version": 1, "duplicates": {}}))
        with self.assertRaisesRegex(ValueError, "Unsupported deduplication plan"):
            history_ci.append_cases(self.source, self.destination, VERSION, REVISION)
        self.assertFalse(self.destination.exists())

    def test_changed_baseline_keeps_fresh_case(self):
        previous = self.older_representative()
        self.plan(self.local, previous)
        (previous / "history.json").write_text('{"changed":true}')
        self.assertEqual(
            history_ci.append_cases(self.source, self.destination, VERSION, REVISION), 4
        )

    def test_all_cases_can_be_covered_by_baseline(self):
        decisions = {}
        for folder, digit in ((self.local, "4"), (self.other, "5")):
            previous = self.destination / "1.0" / ("b" * 64) / (digit * 64)
            shutil.copytree(folder, previous)
            self.plan(folder, previous)
            decisions.update(
                json.loads((self.source / "deduplication.json").read_text())[
                    "duplicates"
                ]
            )
        (self.source / "deduplication.json").write_text(
            json.dumps({"version": 2, "duplicates": decisions})
        )
        self.assertEqual(
            history_ci.append_cases(self.source, self.destination, VERSION, REVISION), 0
        )
        self.assertFalse((self.destination / VERSION).exists())

    def test_changed_input_invalidates_plan_before_writes(self):
        previous = self.older_representative()
        self.plan(self.local, previous)
        (self.local / "history.json").write_text('{"changed":true}')
        with self.assertRaisesRegex(ValueError, "input changed"):
            history_ci.append_cases(self.source, self.destination, VERSION, REVISION)
        self.assertFalse((self.destination / VERSION).exists())

    def test_append_deduplicates_same_batch_using_retained_case(self):
        third = self.make_case("local", "3")
        self.plan(third, self.local, "source")
        self.assertEqual(
            history_ci.append_cases(self.source, self.destination, VERSION, REVISION), 4
        )
        self.assertFalse((self.destination / third.relative_to(self.source)).exists())

    def test_plan_cannot_reference_another_directory(self):
        previous = self.older_representative()
        self.plan(self.local, previous)
        path = self.source / "deduplication.json"
        data = json.loads(path.read_text())
        data["duplicates"][self.local.relative_to(self.source).as_posix()][
            "representative"
        ]["path"] = "../../../outside"
        path.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "representative"):
            history_ci.append_cases(self.source, self.destination, VERSION, REVISION)
        self.assertFalse((self.destination / VERSION).exists())

    def test_fetch_only_missing_source_revisions(self):
        completed = subprocess.CompletedProcess
        with patch.object(
            history_ci.subprocess,
            "run",
            side_effect=[
                completed([], 1),
                completed([], 0),
            ],
        ) as run:
            history_ci.fetch_sources(self.source, self.root)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(
            run.call_args_list[1].args[0],
            ["git", "fetch", "--no-tags", "origin", REVISION],
        )
        with patch.object(
            history_ci.subprocess, "run", return_value=completed([], 0)
        ) as run:
            history_ci.fetch_sources(self.source, self.root)
        self.assertEqual(run.call_count, 1)

    def wheel_modules(self, bridge_outside=False):
        prefix = Path(sys.prefix)
        return {
            "temporalio": SimpleNamespace(
                __file__=str(prefix / "site-packages/temporalio/__init__.py")
            ),
            "temporalio.bridge.temporal_sdk_bridge": SimpleNamespace(
                __file__=str(
                    (self.root if bridge_outside else prefix) / "bridge.abi3.so"
                )
            ),
            "temporalio.service": SimpleNamespace(__version__=VERSION),
        }

    def test_wheel_verification_checks_native_and_python_paths(self):
        modules = self.wheel_modules()
        with (
            patch.object(
                history_ci.importlib.metadata, "version", return_value=VERSION
            ),
            patch.object(
                history_ci.importlib, "import_module", side_effect=modules.__getitem__
            ),
        ):
            history_ci.verify_wheel(VERSION)
        modules = self.wheel_modules(bridge_outside=True)
        with (
            patch.object(
                history_ci.importlib.metadata, "version", return_value=VERSION
            ),
            patch.object(
                history_ci.importlib, "import_module", side_effect=modules.__getitem__
            ),
            self.assertRaisesRegex(ValueError, "checkout code"),
        ):
            history_ci.verify_wheel(VERSION)

    def test_wheel_verification_rejects_wrong_distribution(self):
        with patch.object(
            history_ci.importlib.metadata, "version", return_value="0.0.0"
        ):
            with self.assertRaisesRegex(ValueError, "installed"):
                history_ci.verify_wheel(VERSION)

    def test_wheel_tests_keep_checkout_after_installed_packages(self):
        original = list(sys.path)
        self.addCleanup(lambda: sys.path.__setitem__(slice(None), original))
        order: list[str] = []

        def pytest_main(args):
            self.assertEqual(args, ["--import-mode=append", "-m", "export_history"])
            return 0

        def pytest_module(name):
            self.assertEqual(order, ["verified"])
            self.assertEqual(name, "pytest")
            self.assertEqual(sys.path, [*original, str(history_ci.REPOSITORY)])
            self.assertEqual(os.environ["TEMPORAL_INTEGRATION_TEST"], "1")
            return SimpleNamespace(main=pytest_main)

        with (
            patch.object(
                history_ci,
                "verify_wheel",
                side_effect=lambda v: order.append("verified"),
            ),
            patch.object(
                history_ci.importlib, "import_module", side_effect=pytest_module
            ),
            patch.dict(os.environ),
        ):
            self.assertEqual(
                history_ci.wheel_tests(VERSION, ["-m", "export_history"]), 0
            )

    def test_wheel_replay_uses_verified_wheel_and_restores_arguments(self):
        original_path = list(sys.path)
        original_argv = list(sys.argv)
        self.addCleanup(lambda: sys.path.__setitem__(slice(None), original_path))

        def replay_main():
            self.assertEqual(sys.argv[1], str(self.source.resolve()))
            self.assertEqual(sys.argv[-2:], ["--jobs", "2"])
            return 1

        with (
            patch.object(history_ci, "verify_wheel") as verify,
            patch.object(
                history_ci.importlib,
                "import_module",
                return_value=SimpleNamespace(main=replay_main),
            ),
        ):
            self.assertEqual(history_ci.wheel_replay(VERSION, self.source, 2), 1)
            verify.assert_called_once_with(VERSION)
        self.assertEqual(sys.argv, original_argv)

    def test_publication_reuses_pr_and_is_noop_after_merge(self):
        remote = self.root / "remote.git"
        seed = self.root / "seed"
        seed.mkdir()
        original_run = publish_history_corpus.run
        state = {"open": False, "created": 0, "pushes": 0}

        def fake_github(*command, cwd, check=True):
            if command[:3] == ("gh", "pr", "list"):
                prs = [{"url": "https://example.invalid/pr/1"}] if state["open"] else []
                return subprocess.CompletedProcess(command, 0, json.dumps(prs), "")
            if command[:3] == ("gh", "pr", "create"):
                state.update(open=True, created=state["created"] + 1)
                return subprocess.CompletedProcess(
                    command, 0, "https://example.invalid/pr/1", ""
                )
            if command[0] == "git" and "push" in command:
                state["pushes"] += 1
            return original_run(*command, cwd=cwd, check=check)

        def git(*args, cwd=seed):
            return original_run("git", *args, cwd=cwd).stdout.strip()

        def publish(attempt):
            checkout = self.root / f"attempt-{attempt}"
            git("clone", str(remote), str(checkout), cwd=self.root)
            publish_history_corpus.publish(
                self.source,
                checkout,
                version=VERSION,
                revision=REVISION,
                repository="example/corpus",
                run_url="https://example.invalid/run/1",
            )

        with (
            patch.dict(
                os.environ,
                {
                    "GIT_CONFIG_GLOBAL": os.devnull,
                    "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_EDITOR": "true",
                },
            ),
            patch.object(publish_history_corpus, "run", side_effect=fake_github),
        ):
            git("init", "--bare", "--initial-branch=main", str(remote))
            git("init", "--initial-branch=main")
            (seed / "README.md").write_text("corpus\n")
            git("add", ".")
            git(
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                "commit",
                "-m",
                "Initialize",
            )
            git("remote", "add", "origin", str(remote))
            git("push", "-u", "origin", "main")
            publish(1)
            self.assertEqual(state, {"open": True, "created": 1, "pushes": 1})
            self.change_manifest(self.local, workflow_id="rerun")
            publish(2)
            self.assertEqual(state, {"open": True, "created": 1, "pushes": 1})
            release_sha = git("rev-parse", f"python-histories/{VERSION}", cwd=remote)
            git("update-ref", "refs/heads/main", release_sha, cwd=remote)
            state["open"] = False
            publish(3)
            self.assertEqual(state, {"open": False, "created": 1, "pushes": 1})


if __name__ == "__main__":
    unittest.main()
