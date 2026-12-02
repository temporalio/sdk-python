import inspect
from collections.abc import Callable

import pytest

import temporalio.worker
import temporalio.workflow
from tests.history import replay_factories
from tests.history.corpus import factory_reference


@pytest.mark.parametrize(
    "factory",
    [
        function
        for _, function in inspect.getmembers(replay_factories, inspect.isfunction)
        if function.__module__ == replay_factories.__name__
    ],
    ids=lambda factory: factory.__name__,
)
def test_declared_replay_factory(
    factory: Callable[[], temporalio.worker.Replayer],
) -> None:
    assert (
        factory_reference(factory) == f"{replay_factories.__name__}:{factory.__name__}"
    )
    replayer = factory()
    definitions = [
        temporalio.workflow._Definition.must_from_class(workflow)
        for workflow in replayer.config().get("workflows", [])
    ]
    names = [definition.name for definition in definitions]
    assert names
    assert len(names) == len(set(names)), "Replay registrations must be unambiguous"
