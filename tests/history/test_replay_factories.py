import inspect
from collections.abc import Callable

import pytest

import temporalio.worker
import temporalio.workflow
from tests.history import replay_factories
from tests.history.corpus import factory_reference
from tests.worker import test_event_groups, test_workflow, test_workflow_flags


@pytest.mark.parametrize(
    "factory",
    [
        function
        for module in (
            replay_factories,
            test_workflow,
            test_event_groups,
            test_workflow_flags,
        )
        for name, function in inspect.getmembers(module, inspect.isfunction)
        if function.__module__ == module.__name__
        and (
            name == "default" or name.startswith("make_") and name.endswith("_replayer")
        )
    ],
    ids=lambda factory: factory.__name__,
)
def test_declared_replay_factory(
    factory: Callable[[], temporalio.worker.Replayer],
) -> None:
    assert factory_reference(factory) == f"{factory.__module__}:{factory.__qualname__}"
    replayer = factory()
    definitions = [
        temporalio.workflow._Definition.must_from_class(workflow)
        for workflow in replayer.config().get("workflows", [])
    ]
    names = [definition.name for definition in definitions]
    assert names
    assert len(names) == len(set(names)), "Replay registrations must be unambiguous"


def test_default_replayer_preserves_named_dispatch() -> None:
    workflows = replay_factories.default().config().get("workflows", [])
    definitions = [
        temporalio.workflow._Definition.must_from_class(workflow)
        for workflow in workflows
    ]
    assert all(definition.name is not None for definition in definitions)
    assert {
        test_workflow.HelloWorkflow,
        test_event_groups.LabelPayloadWorkflow,
        test_workflow_flags.DatetimeSignalWorkflow,
    }.issubset(workflows)
