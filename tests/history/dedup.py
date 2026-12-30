"""Conservative structural equivalence for recorded replay cases."""

from __future__ import annotations

import argparse
import ast
import builtins
import collections
import hashlib
import importlib.util
import json
import re
import subprocess
import symtable
from collections.abc import Iterator, Mapping
from functools import cache
from pathlib import Path
from typing import Any

from tests.history.corpus import digest


class Unresolved(ValueError):
    pass


class Sources:
    def __init__(self, repository: Path) -> None:
        self.repository = repository

    @cache
    def read(self, revision: str, path: str) -> str:
        result = subprocess.run(
            ["git", "show", f"{revision}:{path}"],
            cwd=self.repository,
            capture_output=True,
            text=True,
        )
        if result.returncode:
            raise Unresolved("missing source " + path)
        return result.stdout

    @cache
    def module(self, revision: str, module: str) -> Module:
        path = module.replace(".", "/")
        try:
            text = self.read(revision, path + ".py")
        except Unresolved:
            return Module(module, self.read(revision, path + "/__init__.py"), True)
        return Module(module, text, False)


class Module:
    def __init__(self, name: str, text: str, package: bool) -> None:
        self.name, self.text, self.package = name, text, package
        self.tree = ast.parse(text)
        self.bindings: dict[str, tuple[str, Any]] = {}
        self.binding_nodes: dict[str, ast.stmt] = {}
        self.initializers: set[ast.stmt] = set()
        self.future: list[str] = []
        for node in self.tree.body:
            if isinstance(node, ast.ImportFrom) and node.module == "__future__":
                self.future += [a.name for a in node.names]
            elif isinstance(
                node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            ):
                if node.name in self.bindings:
                    raise Unresolved("redefined symbol in " + name)
                self.bindings[node.name] = ("node", node)
                self.binding_nodes[node.name] = node
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = (
                    node.targets if isinstance(node, ast.Assign) else [node.target]
                )
                if any(not isinstance(target, ast.Name) for target in targets) or (
                    node.value is not None
                    and any(
                        isinstance(value, ast.NamedExpr)
                        for value in ast.walk(node.value)
                    )
                ):
                    raise Unresolved("unsupported module initialization in " + name)
                if node.value is not None and any(
                    isinstance(value, ast.Call) for value in ast.walk(node.value)
                ):
                    # A call can affect other bindings even if nobody reads its result.
                    self.initializers.add(node)
                for target in targets:
                    assert isinstance(target, ast.Name)
                    if target.id in self.bindings:
                        raise Unresolved("reassigned symbol in " + name)
                    self.bindings[target.id] = ("node", node)
                    self.binding_nodes[target.id] = node
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    if alias.name == "*":
                        raise Unresolved("star import in " + name)
                    local = alias.asname or (
                        alias.name.split(".")[0]
                        if isinstance(node, ast.Import)
                        else alias.name
                    )
                    binding: tuple[str, str | tuple[str, str]]
                    if isinstance(node, ast.Import):
                        binding = (
                            "module",
                            alias.name if alias.asname else alias.name.split(".")[0],
                        )
                    else:
                        parent = node.module or ""
                        if node.level:
                            context = name if package else name.rpartition(".")[0]
                            parent = importlib.util.resolve_name(
                                "." * node.level + parent, context
                            )
                        binding = ("import", (parent, alias.name))
                    previous = self.bindings.get(local)
                    if previous is not None and (
                        binding[0] != "module" or previous != binding
                    ):
                        # Defaults and decorators can capture an earlier binding.
                        # Reimporting the same module (or its submodules without aliases) binds
                        # the same module object; from-imports read the attribute again.
                        raise Unresolved(f"rebound import {name}:{local}")
                    self.bindings[local] = binding
                    self.binding_nodes.setdefault(local, node)
            elif isinstance(node, ast.Assert) or (
                isinstance(node, ast.Expr)
                and not (
                    isinstance(node.value, ast.Constant)
                    and isinstance(node.value.value, str)
                )
            ):
                if any(isinstance(value, ast.NamedExpr) for value in ast.walk(node)):
                    raise Unresolved("unsupported module initialization in " + name)
                self.initializers.add(node)
            elif not (
                isinstance(node, ast.Pass)
                or (
                    isinstance(node, ast.Expr)
                    and isinstance(node.value, ast.Constant)
                    and isinstance(node.value.value, str)
                )
            ):
                raise Unresolved(
                    f"unsupported module statement {type(node).__name__} in {name}"
                )


def globals_used(node: ast.AST) -> set[str]:
    table = symtable.symtable(ast.unparse(node), "<fingerprint>", "exec")
    result: set[str] = set()

    def visit(table: symtable.SymbolTable) -> None:
        for symbol in table.get_symbols():
            if symbol.is_referenced() and symbol.is_global():
                result.add(symbol.get_name())
        for child in table.get_children():
            visit(child)

    visit(table)
    # With postponed annotations, symtable omits annotation dependencies.
    for child in ast.walk(node):
        annotations: list[ast.AST] = []
        if isinstance(child, ast.arg) and child.annotation:
            annotations.append(child.annotation)
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and child.returns:
            annotations.append(child.returns)
        if isinstance(child, ast.AnnAssign):
            annotations.append(child.annotation)
        for annotation in annotations:
            if isinstance(annotation, ast.Constant) and isinstance(
                annotation.value, str
            ):
                try:
                    annotation = ast.parse(annotation.value, mode="eval")
                except SyntaxError as e:
                    raise Unresolved("unparseable string annotation") from e
            result.update(n.id for n in ast.walk(annotation) if isinstance(n, ast.Name))
    return result


REFLECTIVE_NAMES = frozenset(
    {"eval", "exec", "globals", "locals", "vars", "__import__"}
)


def check_dynamic_dependencies(node: ast.AST, key: str) -> None:
    for part in ast.walk(node):
        if isinstance(part, ast.Import) and any(
            alias.name == "tests" or alias.name.startswith("tests.")
            for alias in part.names
        ):
            raise Unresolved("unsupported local test-module import in " + key)
        if isinstance(part, ast.Call):
            if isinstance(part.func, ast.Name) and part.func.id in REFLECTIVE_NAMES:
                raise Unresolved("reflective dependency in " + key)
            if (
                isinstance(part.func, ast.Attribute)
                and part.func.attr == "import_module"
            ):
                raise Unresolved("dynamic import in " + key)
        if (
            isinstance(part, ast.Subscript)
            and isinstance(part.value, ast.Attribute)
            and part.value.attr == "modules"
        ):
            raise Unresolved("module lookup in " + key)


class Fingerprints:
    def __init__(self, sources: Sources) -> None:
        self.sources = sources

    @cache
    def closure(
        self, revision: str, module: str, name: str
    ) -> tuple[dict[str, Any], dict[str, str | None]]:
        graph: dict[str, Any] = {}
        workflow_classes: dict[str, str | None] = {}
        modules: dict[str, Module] = {}

        def add(module: str, name: str) -> None:
            key = module + ":" + name
            if key in graph:
                return
            graph[key] = {"pending": True}
            source = self.sources.module(revision, module)
            modules[module] = source
            binding = source.bindings.get(name)
            if binding is None:
                if name == "__name__":
                    graph[key] = {"module_name": module}
                    return
                if name in {
                    "__file__",
                    "__doc__",
                    "__spec__",
                    "__loader__",
                    "__package__",
                }:
                    raise Unresolved("module introspection in " + key)
                if name in dir(builtins):
                    graph[key] = {"builtin": name}
                    return
                raise Unresolved("unbound symbol " + key)
            kind, value = binding
            if kind == "import":
                parent, symbol = value
                if parent == "builtins" and symbol in REFLECTIVE_NAMES:
                    raise Unresolved("reflective dependency in " + key)
                if parent == "importlib" and symbol == "import_module":
                    raise Unresolved("dynamic import in " + key)
                if parent == "tests" or parent.startswith("tests."):
                    graph[key] = {"test_import": parent + ":" + symbol}
                    add(parent, symbol)
                else:
                    graph[key] = {"external_import": parent + ":" + symbol}
                return
            if kind == "module":
                if value == "tests" or value.startswith("tests."):
                    raise Unresolved("test module object dependency " + value)
                graph[key] = {"external_module": value}
                return
            node = value
            check_dynamic_dependencies(node, key)
            graph[key] = {
                "ast": ast.dump(node, include_attributes=False),
                "future": sorted(source.future),
            }
            for local in ast.walk(node):
                if not isinstance(local, ast.ImportFrom):
                    continue
                parent = local.module or ""
                if local.level:
                    context = module if source.package else module.rpartition(".")[0]
                    parent = importlib.util.resolve_name(
                        "." * local.level + parent, context
                    )
                if parent != "tests" and not parent.startswith("tests."):
                    continue
                for alias in local.names:
                    if alias.name == "*":
                        raise Unresolved("local star import in " + key)
                    imported = self.sources.module(revision, parent)
                    modules[parent] = imported
                    if alias.name in imported.bindings:
                        add(parent, alias.name)
                        continue
                    target = parent + "." + alias.name
                    modules[target] = self.sources.module(revision, target)
                    variable = alias.asname or alias.name
                    parents = {
                        id(child): ancestor
                        for ancestor in ast.walk(node)
                        for child in ast.iter_child_nodes(ancestor)
                    }
                    attributes = set()
                    for usage in ast.walk(node):
                        if not isinstance(usage, ast.Name) or usage.id != variable:
                            continue
                        ancestor = parents.get(id(usage))
                        if (
                            not isinstance(ancestor, ast.Attribute)
                            or ancestor.value is not usage
                        ):
                            raise Unresolved("opaque local test-module use in " + key)
                        attributes.add(ancestor.attr)
                    for attribute in sorted(attributes):
                        add(target, attribute)
                    graph[key].setdefault("local_modules", {})[target] = sorted(
                        attributes
                    )
            if isinstance(node, ast.ClassDef):
                for decorator in node.decorator_list:
                    expression = (
                        decorator.func if isinstance(decorator, ast.Call) else decorator
                    )
                    if not ast.unparse(expression).endswith(".defn"):
                        continue
                    logical: str | None = node.name
                    for keyword in (
                        decorator.keywords if isinstance(decorator, ast.Call) else []
                    ):
                        if keyword.arg == "name":
                            if not isinstance(keyword.value, ast.Constant):
                                raise Unresolved("computed workflow type " + key)
                            if not isinstance(keyword.value.value, str):
                                raise Unresolved("non-string workflow type " + key)
                            logical = keyword.value.value
                        if (
                            keyword.arg == "dynamic"
                            and isinstance(keyword.value, ast.Constant)
                            and keyword.value.value
                        ):
                            logical = None
                    workflow_classes[key] = logical
            for dependency in sorted(globals_used(node)):
                if dependency != name:
                    add(module, dependency)

        add(module, name)
        # Initializers also affect bindings the factory already uses, but their
        # references do not prove that the factory registers a workflow.
        classes = workflow_classes.copy()
        initialized: set[str] = set()
        while pending := modules.keys() - initialized:
            for owner in sorted(pending):
                initialized.add(owner)
                source = modules[owner]
                for node in source.tree.body:
                    if node in source.initializers:
                        check_dynamic_dependencies(node, owner + ":<initialization>")
                        for dependency in sorted(globals_used(node)):
                            add(owner, dependency)

        for owner, source in modules.items():
            if not source.initializers:
                continue
            tracked: dict[ast.stmt, set[str]] = collections.defaultdict(set)
            for symbol, statement in source.binding_nodes.items():
                if f"{owner}:{symbol}" in graph:
                    tracked[statement].add(symbol)
            bound: set[str] = set()
            ordered = []
            for statement in source.tree.body:
                if statement in source.initializers:
                    ordered.append(
                        {
                            "ast": ast.dump(statement, include_attributes=False),
                            "preceding_bindings": sorted(bound),
                        }
                    )
                bound.update(tracked.get(statement, ()))
            graph[owner + ":<initialization>"] = {
                "statements": ordered,
                "future": sorted(source.future),
            }
        return graph, classes

    @cache
    def case(
        self, revision: str, reference: str, workflow_type: str
    ) -> tuple[str, str]:
        module, name = reference.split(":")
        if "." in name:
            raise Unresolved("non-module-level factory")
        configuration, classes = self.closure(revision, module, name)
        matches = [key for key, logical in classes.items() if logical == workflow_type]
        if not matches:
            matches = [key for key, logical in classes.items() if logical is None]
        if len(matches) != 1:
            raise Unresolved("cannot uniquely resolve workflow implementation")
        workflow_module, workflow_name = matches[0].split(":")
        implementation, _ = self.closure(revision, workflow_module, workflow_name)
        encoded = json.dumps(implementation)
        if any(
            token in encoded
            for token in ("build_id", "buildId", "deployment_version", "__version__")
        ):
            raise Unresolved("workflow observes build or SDK version metadata")
        return digest(implementation), digest(configuration)


POLICY_VERSION = 3
CORE_FINGERPRINT = re.compile(r"core-v1:[0-9a-f]{64}")


def core_fingerprints(
    executable: Path, histories: list[Path]
) -> Iterator[str | Unresolved]:
    # Fingerprint the original files: Python JSON round-tripping would hide
    # numeric literals the Core tool rejects as lossy.
    for start in range(0, len(histories), 64):
        batch = histories[start : start + 64]
        result = subprocess.run(
            [str(executable.resolve()), "fingerprint", *batch],
            capture_output=True,
            text=True,
            timeout=60,
        )
        rows = result.stdout.splitlines()
        if len(rows) != len(batch):
            raise ValueError(f"Invalid core-history output: {result.stderr.strip()}")
        fingerprints: list[str | Unresolved] = []
        for history, line in zip(batch, rows, strict=True):
            row = json.loads(line)
            if not isinstance(row, dict) or row.get("path") != str(history):
                raise ValueError(f"Unexpected core-history result for {history}")
            key, error = row.get("fingerprint"), row.get("error")
            if (
                set(row) == {"path", "fingerprint"}
                and isinstance(key, str)
                and CORE_FINGERPRINT.fullmatch(key)
            ):
                fingerprints.append(key)
            elif set(row) == {"path", "error"} and isinstance(error, str) and error:
                fingerprints.append(Unresolved("core-history: " + error))
            else:
                raise ValueError(f"Invalid core-history result for {history}")
        expected_status = int(
            any(isinstance(value, Unresolved) for value in fingerprints)
        )
        if result.returncode != expected_status:
            raise ValueError(
                f"core-history exited with {result.returncode}: {result.stderr.strip()}"
            )
        yield from fingerprints


def replay_inputs(
    manifest: Mapping[str, Any],
    history: str,
    storage: Mapping[str, Mapping[str, bytes]],
) -> dict[str, Any]:
    return {
        "workflow_type": manifest["workflow_type"],
        "environment": manifest["workflow_environment"],
        "history": history,
        # Core cannot see archived payloads.
        "storage": {
            driver: {
                claim: hashlib.sha256(data).hexdigest()
                for claim, data in claims.items()
            }
            for driver, claims in storage.items()
        },
    }


def same_test_key(
    manifest: Mapping[str, Any],
    history: str | Unresolved,
    storage: Mapping[str, Mapping[str, bytes]],
) -> str | None:
    if isinstance(history, Unresolved):
        return None
    return digest(
        {
            **replay_inputs(manifest, history, storage),
            **{
                field: manifest[field]
                for field in (
                    "source_revision",
                    "sdk_version",
                    "test_id",
                    "replay_factory",
                )
            },
        }
    )


def recorded(
    paths: list[Path], executable: Path
) -> Iterator[
    tuple[Path, dict[str, Any], str | Unresolved, Mapping[str, Mapping[str, bytes]]]
]:
    from tests.history.in_memory_storage import load_snapshot

    histories = [path.parent / "history.json" for path in paths]
    for path, history in zip(
        paths, core_fingerprints(executable, histories), strict=True
    ):
        manifest = json.loads(path.read_text())
        if manifest.get("history") != "history.json":
            raise ValueError(f"Unexpected history path: {path}")
        if manifest.get("schema_version") != 2:
            raise ValueError(f"Unsupported manifest schema: {path}")
        yield path, manifest, history, load_snapshot(path.parent, manifest)


class Equivalence:
    """Compare the committed workflow and replay factory across cases."""

    def __init__(self, repository: Path) -> None:
        self.fingerprints = Fingerprints(Sources(repository))
        self.unresolved: collections.Counter[str] = collections.Counter()
        self.unresolved_cases: list[dict[str, str]] = []

    def report(self) -> dict[str, Any]:
        return {
            "policy_version": POLICY_VERSION,
            "unresolved_reasons": dict(self.unresolved),
            "unresolved_cases": self.unresolved_cases,
        }

    def source_key(self, manifest: Mapping[str, Any]) -> tuple[str, str] | None:
        try:
            return self.fingerprints.case(
                manifest["source_revision"],
                manifest["replay_factory"],
                manifest["workflow_type"],
            )
        except (Unresolved, SyntaxError, RecursionError) as error:
            self._record_unresolved(manifest, error)
            return None

    def _record_unresolved(self, manifest: Mapping[str, Any], error: Exception) -> None:
        self.unresolved[str(error)] += 1
        self.unresolved_cases.append(
            {
                **{
                    key: manifest[key]
                    for key in (
                        "sdk_version",
                        "source_revision",
                        "test_id",
                        "replay_factory",
                        "workflow_type",
                    )
                },
                "reason": str(error),
            }
        )

    def key(
        self,
        manifest: Mapping[str, Any],
        history: str | Unresolved,
        storage: Mapping[str, Mapping[str, bytes]],
    ) -> str | None:
        if isinstance(history, Unresolved):
            self._record_unresolved(manifest, history)
            return None
        provenance = self.source_key(manifest)
        if provenance is None:
            return None
        workflow, configuration = provenance
        return digest(
            {
                "policy": POLICY_VERSION,
                "workflow": workflow,
                "configuration": configuration,
                **replay_inputs(manifest, history, storage),
            }
        )


class Index:
    def __init__(self, repository: Path, baseline: Path, executable: Path) -> None:
        self.equivalence = Equivalence(repository)
        self.cases: dict[str, Path] = {}
        policy = repository / "tests/history/expected-failures.json"
        excluded: set[str] = set()
        if policy.exists():
            rules = json.loads(policy.read_text())
            excluded = {entry["case"] for entry in rules["expected_failures"]}
            for group in rules.get("expected_load_failures", []):
                excluded.update(group["cases"])
        # Never replace fresh coverage with a known-incompatible source snapshot,
        # even when that exception targets another runtime.
        paths = [
            path
            for path in sorted(baseline.glob("*/*/*/manifest.json"))
            if path.relative_to(baseline).as_posix() not in excluded
        ]
        for path, manifest, history, storage in recorded(paths, executable):
            key = self.equivalence.key(manifest, history, storage)
            if key is not None:
                self.cases.setdefault(key, path)

    def add(self, key: str, path: Path) -> Path | None:
        previous = self.cases.get(key)
        if previous is None:
            self.cases[key] = path
        return previous


def case_digest(folder: Path) -> str:
    """Bind a publication decision to complete, immutable case bytes."""
    files = {}
    for path in sorted(folder.rglob("*")):
        if path.is_symlink():
            raise ValueError(f"Symlink in corpus case: {path}")
        if path.is_file():
            files[path.relative_to(folder).as_posix()] = hashlib.sha256(
                path.read_bytes()
            ).hexdigest()
    return digest(files)


def publication_plan(
    repository: Path, source: Path, baseline: Path, output: Path, executable: Path
) -> None:
    """Annotate duplicates after replay; keep every fresh case for validation."""
    source, baseline = source.resolve(), baseline.resolve()
    if not baseline.is_dir() or source == baseline:
        raise ValueError("Expected a separate existing baseline corpus")
    index = Index(repository, baseline, executable)
    duplicates = {}
    same_test_representatives: dict[str, Path] = {}
    for path, manifest, history, storage in recorded(
        sorted(source.glob("*/*/*/manifest.json")), executable
    ):
        # Only the fresh batch has replayed with the same release runtime.
        batch_key = same_test_key(manifest, history, storage)
        previous = (
            same_test_representatives.get(batch_key) if batch_key is not None else None
        )
        if previous is None:
            key = index.equivalence.key(manifest, history, storage)
            if key is not None:
                previous = index.add(key, path)
            if batch_key is not None:
                same_test_representatives[batch_key] = previous or path
        if previous is None:
            continue
        origin = "source" if previous.is_relative_to(source) else "baseline"
        root = source if origin == "source" else baseline
        duplicates[path.parent.relative_to(source).as_posix()] = {
            "digest": case_digest(path.parent),
            "representative": {
                "origin": origin,
                "path": previous.parent.relative_to(root).as_posix(),
                "digest": case_digest(previous.parent),
            },
        }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(
            {
                "version": 2,
                "duplicates": duplicates,
                "analysis": index.equivalence.report(),
            },
            sort_keys=True,
            indent=2,
        )
        + "\n"
    )
    print(f"Publication plan: {len(duplicates)} duplicate cases")
    print(f"Unresolved comparisons: {sum(index.equivalence.unresolved.values())}")


def compare(repository: Path, corpus: Path, output: Path, executable: Path) -> None:
    """Describe candidates without modifying any recorded case."""
    equivalence = Equivalence(repository)
    groups: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    paths = sorted(corpus.glob("*/*/*/manifest.json"))
    cases = len(paths)
    for path, manifest, history, storage in recorded(paths, executable):
        key = equivalence.key(manifest, history, storage)
        if key is not None:
            groups[key].append(
                {
                    "path": str(path.relative_to(corpus)),
                    "test_id": manifest["test_id"],
                    "sdk_version": manifest["sdk_version"],
                    "source_revision": manifest["source_revision"],
                    "workflow_type": manifest["workflow_type"],
                    "key": key,
                }
            )
    duplicates = [values for values in groups.values() if len(values) > 1]
    report = {
        "policy_version": POLICY_VERSION,
        "cases": cases,
        "unresolved": dict(equivalence.unresolved),
        "unresolved_cases": equivalence.unresolved_cases,
        "duplicate_groups": duplicates,
        "extra_entries": sum(len(values) - 1 for values in duplicates),
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2) + "\n")
    print(
        f"{cases} cases; {len(duplicates)} duplicate groups; {report['extra_entries']} redundant entries"
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Compare structural replay equivalence without modifying the corpus."
    )
    parser.add_argument("corpus", type=Path)
    parser.add_argument("--repository", type=Path, default=Path.cwd())
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--core-history", type=Path, required=True)
    parser.add_argument(
        "--against",
        type=Path,
        help="Write a publication plan against an existing corpus",
    )
    args = parser.parse_args()
    if args.against:
        publication_plan(
            args.repository,
            args.corpus.resolve(),
            args.against.resolve(),
            args.output,
            args.core_history,
        )
    else:
        compare(args.repository, args.corpus.resolve(), args.output, args.core_history)


if __name__ == "__main__":
    main()
