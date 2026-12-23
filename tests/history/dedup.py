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
from collections.abc import Mapping
from functools import cache
from pathlib import Path
from typing import Any

from tests.history.corpus import digest, normalize_history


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
        self.mutations: dict[str, list[ast.AST]] = collections.defaultdict(list)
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
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = (
                    node.targets if isinstance(node, ast.Assign) else [node.target]
                )
                for target in targets:
                    if isinstance(target, ast.Name):
                        if target.id in self.bindings:
                            raise Unresolved("reassigned symbol in " + name)
                        self.bindings[target.id] = ("node", node)
                    elif isinstance(target, ast.Attribute):
                        root: ast.AST = target
                        while isinstance(root, ast.Attribute):
                            root = root.value
                        if isinstance(root, ast.Name):
                            self.mutations[root.id].append(node)
                    else:
                        for child in ast.walk(target):
                            if isinstance(child, ast.Name):
                                self.bindings[child.id] = ("opaque", node)
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    if alias.name == "*":
                        raise Unresolved("star import in " + name)
                    local = alias.asname or (
                        alias.name.split(".")[0]
                        if isinstance(node, ast.Import)
                        else alias.name
                    )
                    if isinstance(node, ast.Import):
                        self.bindings[local] = (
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
                        self.bindings[local] = ("import", (parent, alias.name))
            elif isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name):
                self.mutations[node.target.id].append(node)
            elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
                called = node.value.func
                if isinstance(called, ast.Attribute):
                    while isinstance(called, ast.Attribute):
                        called = called.value
                    if isinstance(called, ast.Name):
                        self.mutations[called.id].append(node)
                else:
                    raise Unresolved("unsupported module initialization in " + name)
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


class Fingerprints:
    def __init__(self, sources: Sources) -> None:
        self.sources = sources

    @cache
    def closure(
        self, revision: str, module: str, name: str
    ) -> tuple[dict[str, Any], dict[str, str | None]]:
        graph: dict[str, Any] = {}
        workflow_classes: dict[str, str | None] = {}

        def add(module: str, name: str) -> None:
            key = module + ":" + name
            if key in graph:
                return
            graph[key] = {"pending": True}
            source = self.sources.module(revision, module)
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
            if kind == "opaque":
                raise Unresolved("destructured binding " + key)
            node = value
            for n in ast.walk(node):
                if isinstance(n, ast.Import) and any(
                    alias.name == "tests" or alias.name.startswith("tests.")
                    for alias in n.names
                ):
                    raise Unresolved("unsupported local test-module import in " + key)
                if (
                    isinstance(n, ast.Call)
                    and isinstance(n.func, ast.Name)
                    and n.func.id
                    in {
                        "eval",
                        "exec",
                        "globals",
                        "locals",
                        "vars",
                        "__import__",
                    }
                ):
                    raise Unresolved("reflective dependency in " + key)
                if (
                    isinstance(n, ast.Call)
                    and isinstance(n.func, ast.Attribute)
                    and n.func.attr == "import_module"
                ):
                    raise Unresolved("dynamic import in " + key)
                if (
                    isinstance(n, ast.Subscript)
                    and isinstance(n.value, ast.Attribute)
                    and n.value.attr == "modules"
                ):
                    raise Unresolved("module lookup in " + key)
            nodes = [node, *source.mutations.get(name, [])]
            graph[key] = {
                "ast": [ast.dump(n, include_attributes=False) for n in nodes],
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
                    if alias.name in imported.bindings:
                        add(parent, alias.name)
                        continue
                    target = parent + "." + alias.name
                    self.sources.module(revision, target)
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
            for n in nodes:
                for dependency in sorted(globals_used(n)):
                    if dependency != name:
                        add(module, dependency)

        add(module, name)
        return graph, workflow_classes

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


def structural_history(history: Any) -> Any:
    from temporalio.api.history.v1 import History

    automatic: dict[str, str] = {}
    for event in history.get("events", []):
        for attribute in (
            "workflowTaskStartedEventAttributes",
            "workflowTaskCompletedEventAttributes",
        ):
            stamp = event.get(attribute, {}).get("workerVersion", {})
            build = stamp.get("buildId", "")
            if not stamp.get("useVersioning", False) and re.fullmatch(
                "[0-9a-f]{32}", build
            ):
                automatic.setdefault(build, f"<automatic-build-{len(automatic)}>")

    def normalize(value: Any, descriptor: Any = None, control: bool = False) -> Any:
        if isinstance(value, list):
            return [normalize(item, descriptor, control) for item in value]
        if not isinstance(value, dict):
            return value
        if (
            descriptor is not None
            and descriptor.full_name == "temporal.api.common.v1.Payload"
        ):
            if control or value.get("externalPayloads"):
                result = dict(value)
                if "externalPayloads" in result:
                    result["externalPayloads"] = [
                        {k: v for k, v in details.items() if k != "sizeBytes"}
                        for details in result["externalPayloads"]
                    ]
                return result
            return {
                "metadata": value.get("metadata", {}),
                "data": "<application-payload>",
            }
        fields = {f.json_name: f for f in descriptor.fields} if descriptor else {}
        marker = bool(
            descriptor
            and descriptor.full_name.endswith(".MarkerRecordedEventAttributes")
        )
        result = {}
        for k, v in value.items():
            field = fields.get(k)
            if (
                field is not None
                and field.message_type is not None
                and field.message_type.GetOptions().map_entry
            ):
                mapped = field.message_type.fields_by_name["value"].message_type
                result[k] = {
                    name: normalize(
                        item,
                        mapped,
                        marker
                        and k == "details"
                        and (
                            value.get("markerName") != "core_local_activity"
                            or name != "result"
                        ),
                    )
                    for name, item in v.items()
                }
            else:
                result[k] = normalize(
                    v, field.message_type if field is not None else None, control
                )
        metadata = result.get("sdkMetadata")
        if isinstance(metadata, dict):
            metadata.pop("sdkVersion", None)
        worker = result.get("workerVersion")
        if isinstance(worker, dict) and worker.get("buildId") in automatic:
            worker["buildId"] = automatic[worker["buildId"]]
        reset = result.get("prevAutoResetPoints")
        if isinstance(reset, dict):
            for point in reset.get("points", []):
                if point.get("buildId") in automatic:
                    point["buildId"] = automatic[point["buildId"]]
        return result

    return normalize(normalize_history(history), History.DESCRIPTOR)


POLICY_VERSION = 2


def storage_structure(storage: Mapping[str, Mapping[str, bytes]]) -> dict[str, Any]:
    """Keep storage representation, not the archived application values."""
    from google.protobuf.json_format import MessageToDict

    from temporalio.api.common.v1 import Payload

    result: dict[str, Any] = {}
    for driver, claims in storage.items():
        result[driver] = {}
        for key, data in claims.items():
            payload = Payload()
            try:
                payload.ParseFromString(data)
            except Exception as error:
                raise Unresolved("unparseable stored payload") from error
            value = MessageToDict(payload)
            result[driver][key] = {
                "metadata": value.get("metadata", {}),
                "externalPayloads": value.get("externalPayloads", []),
            }
    return result


class Equivalence:
    """One equivalence policy for all tests, commits and producing SDK versions."""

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

    def key(
        self,
        manifest: Mapping[str, Any],
        history: Mapping[str, Any],
        storage: Mapping[str, Mapping[str, bytes]] | None = None,
    ) -> str | None:
        try:
            workflow, configuration = self.fingerprints.case(
                manifest["source_revision"],
                manifest["replay_factory"],
                manifest["workflow_type"],
            )
            return digest(
                {
                    "policy": POLICY_VERSION,
                    "workflow": workflow,
                    "configuration": configuration,
                    "workflow_type": manifest["workflow_type"],
                    # Both server modes remain represented in generation/validation.
                    "environment": manifest["workflow_environment"],
                    "history": structural_history(history),
                    "storage": storage_structure(storage or {}),
                }
            )
        except (Unresolved, SyntaxError, RecursionError) as error:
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
            return None

    def recorded(self, path: Path) -> str | None:
        from tests.history.in_memory_storage import load_snapshot

        manifest = json.loads(path.read_text())
        if manifest.get("history") != "history.json":
            raise ValueError(f"Unexpected history path: {path}")
        if manifest.get("schema_version") != 2:
            raise ValueError(f"Unsupported manifest schema: {path}")
        return self.key(
            manifest,
            json.loads((path.parent / "history.json").read_text()),
            load_snapshot(path.parent, manifest),
        )


class Index:
    def __init__(self, repository: Path, directories: list[Path]) -> None:
        self.equivalence = Equivalence(repository)
        self.cases: dict[str, Path] = {}
        policy = repository / "tests/history/expected-failures.json"
        self.excluded: set[str] = set()
        if policy.exists():
            rules = json.loads(policy.read_text())
            self.excluded = {entry["case"] for entry in rules["expected_failures"]}
            for group in rules.get("expected_load_failures", []):
                self.excluded.update(group["cases"])
        for directory in directories:
            for path in sorted(directory.glob("*/*/*/manifest.json")):
                # Never replace fresh coverage with a known-incompatible source
                # snapshot, even when that exception targets another runtime.
                if path.relative_to(directory).as_posix() in self.excluded:
                    continue
                key = self.equivalence.recorded(path)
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
    repository: Path, source: Path, baseline: Path, output: Path
) -> None:
    """Annotate duplicates after replay; keep every fresh case for validation."""
    source, baseline = source.resolve(), baseline.resolve()
    if not baseline.is_dir() or source == baseline:
        raise ValueError("Expected a separate existing baseline corpus")
    index = Index(repository, [baseline])
    duplicates = {}
    for path in sorted(source.glob("*/*/*/manifest.json")):
        key = index.equivalence.recorded(path)
        if key is None:
            continue
        previous = index.add(key, path)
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
                "version": 1,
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


def compare(repository: Path, corpus: Path, output: Path) -> None:
    """Describe candidates without modifying any recorded case."""
    index = Index(repository, [])
    groups: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    cases = 0
    for path in sorted(corpus.glob("*/*/*/manifest.json")):
        cases += 1
        key = index.equivalence.recorded(path)
        if key is not None:
            manifest = json.loads(path.read_text())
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
        "unresolved": dict(index.equivalence.unresolved),
        "unresolved_cases": index.equivalence.unresolved_cases,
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
    parser.add_argument(
        "--against",
        type=Path,
        help="Write a publication plan against an existing corpus",
    )
    args = parser.parse_args()
    if args.against:
        publication_plan(
            args.repository, args.corpus.resolve(), args.against.resolve(), args.output
        )
    else:
        compare(args.repository, args.corpus, args.output)


if __name__ == "__main__":
    main()
