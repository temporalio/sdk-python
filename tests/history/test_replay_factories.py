import inspect
from collections.abc import Callable

import pytest

import temporalio.worker
import temporalio.workflow
from tests import test_client
from tests.history.corpus import factory_reference
from tests.worker import (
    test_activity,
    test_event_groups,
    test_replayer,
    test_update_with_start,
    test_worker,
    test_workflow,
    test_workflow_flags,
)


@pytest.mark.parametrize(
    "factory",
    [
        function
        for module in (
            test_client,
            test_activity,
            test_event_groups,
            test_replayer,
            test_update_with_start,
            test_worker,
            test_workflow,
            test_workflow_flags,
        )
        for name, function in inspect.getmembers(module, inspect.isfunction)
        if function.__module__ == module.__name__
        and name.startswith("make_")
        and name.endswith("_replayer")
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
