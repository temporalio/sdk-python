import ast
import importlib
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

import temporalio.worker
import temporalio.workflow
from tests.history.corpus import factory_reference


def _replay_factories() -> Iterator[Callable[[], temporalio.worker.Replayer]]:
    tests_root = Path(__file__).parents[1]
    for path in sorted(tests_root.rglob("test_*.py")):
        names = [
            node.name
            for node in ast.parse(path.read_bytes(), filename=str(path)).body
            if isinstance(node, ast.FunctionDef)
            and node.name.startswith("make_")
            and node.name.endswith("_replayer")
        ]
        if names:
            module = importlib.import_module(
                "tests." + ".".join(path.relative_to(tests_root).with_suffix("").parts)
            )
            for name in names:
                yield getattr(module, name)


@pytest.mark.parametrize(
    "factory",
    list(_replay_factories()),
    ids=lambda factory: f"{factory.__module__}:{factory.__name__}",
)
@pytest.mark.usefixtures("reset_otel_tracer_provider", "reset_otel_meter_provider")
def test_declared_replay_factory(
    factory: Callable[[], temporalio.worker.Replayer],
) -> None:
    assert factory_reference(factory) == f"{factory.__module__}:{factory.__qualname__}"
    replayer = factory()
    definitions = [
        temporalio.workflow._Definition.must_from_class(workflow)
        for workflow in replayer.config(active_config=True).get("workflows", [])
    ]
    names = [definition.name for definition in definitions]
    assert names
    assert len(names) == len(set(names)), "Replay registrations must be unambiguous"
