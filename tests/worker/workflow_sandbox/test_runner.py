from __future__ import annotations

import asyncio
import dataclasses
import functools
import importlib.util
import inspect
import os
import sys
import time
import uuid
import warnings
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import IntEnum
from pathlib import Path
from typing import Any

import pytest

import temporalio.worker
from temporalio import activity, workflow
from temporalio.client import Client, WorkflowFailureError, WorkflowHandle
from temporalio.exceptions import ApplicationError
from temporalio.worker import Worker, WorkflowInboundInterceptor
from temporalio.worker._interceptor import (
    ExecuteWorkflowInput,
    Interceptor,
    WorkflowInterceptorClassInput,
)
from temporalio.worker.workflow_sandbox import (
    RestrictedWorkflowAccessError,
    SandboxedWorkflowRunner,
    SandboxMatcher,
    SandboxRestrictions,
    UnintentionalPassthroughError,
)
from temporalio.workflow import SandboxImportNotificationPolicy
from tests.helpers import assert_eq_eventually
from tests.worker.workflow_sandbox.testmodules import stateful_module
from tests.worker.workflow_sandbox.testmodules.from_import_workflow import (
    FromImportPassthroughWorkflow,
)
from tests.worker.workflow_sandbox.testmodules.proto import SomeMessage

global_state = ["global orig"]
# We just access os.name in here to show we _can_. It's access-restricted at
# runtime only
_ = os.name

# This used to fail because our __init__ couldn't handle metaclass init
import zipfile  # noqa: E402


def make_workflow_sandbox_global_state_temporal_replayer() -> (
    temporalio.worker.Replayer
):
    restrictions = dataclasses.replace(
        SandboxRestrictions.default,
        passthrough_modules=SandboxRestrictions.passthrough_modules_with_temporal,
    )
    return temporalio.worker.Replayer(
        workflows=[GlobalStateWorkflow],
        workflow_runner=SandboxedWorkflowRunner(restrictions),
    )


def make_workflow_sandbox_global_state_maximum_replayer() -> temporalio.worker.Replayer:
    restrictions = dataclasses.replace(
        SandboxRestrictions.default,
        passthrough_modules=SandboxRestrictions.passthrough_modules_maximum,
    )
    return temporalio.worker.Replayer(
        workflows=[GlobalStateWorkflow],
        workflow_runner=SandboxedWorkflowRunner(restrictions),
    )


def make_workflow_sandbox_operator_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[DateOperatorWorkflow],
    )


def make_workflow_sandbox_assert_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[InSandboxWorkflow],
    )


def make_workflow_sandbox_access_stack_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[AccessStackWorkflow],
    )


def make_workflow_sandbox_instance_check_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[InstanceCheckWorkflow],
    )


def make_workflow_sandbox_with_proto_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[UseProtoWorkflow],
    )


def make_workflow_sandbox_known_issues_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[KnownIssuesWorkflow],
    )


def make_workflow_sandbox_bad_asyncio_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[BadAsyncioWorkflow],
    )


def make_workflow_sandbox_task_group_warning_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[UnsupportedTaskGroupWorkflow],
    )


def make_workflow_sandbox_import_default_warnings_replayer() -> (
    temporalio.worker.Replayer
):
    restrictions = dataclasses.replace(
        SandboxRestrictions.default,
        passthrough_modules=SandboxRestrictions.passthrough_modules_default
        | {__name__},
    )
    return temporalio.worker.Replayer(
        workflows=[LazyImportWorkflow],
        workflow_runner=SandboxedWorkflowRunner(restrictions),
    )


def make_workflow_sandbox_import_all_warnings_replayer() -> temporalio.worker.Replayer:
    restrictions = dataclasses.replace(
        SandboxRestrictions.default,
        passthrough_modules=SandboxRestrictions.passthrough_modules_default
        | {__name__},
        import_notification_policy=SandboxImportNotificationPolicy.WARN_ON_DYNAMIC_IMPORT
        | SandboxImportNotificationPolicy.WARN_ON_UNINTENTIONAL_PASSTHROUGH,
    )
    return temporalio.worker.Replayer(
        workflows=[LazyImportWorkflow],
        interceptors=[_TestInterceptor()],
        workflow_runner=SandboxedWorkflowRunner(restrictions),
    )


def make_workflow_sandbox_import_errors_replayer() -> temporalio.worker.Replayer:
    restrictions = dataclasses.replace(
        SandboxRestrictions.default,
        passthrough_modules=SandboxRestrictions.passthrough_modules_default
        | {__name__},
        import_notification_policy=SandboxImportNotificationPolicy.WARN_ON_DYNAMIC_IMPORT
        | SandboxImportNotificationPolicy.RAISE_ON_UNINTENTIONAL_PASSTHROUGH,
    )
    return temporalio.worker.Replayer(
        workflows=[LazyImportWorkflow],
        workflow_runner=SandboxedWorkflowRunner(restrictions),
    )


def make_workflow_sandbox_import_suppress_warnings_replayer() -> (
    temporalio.worker.Replayer
):
    restrictions = dataclasses.replace(
        SandboxRestrictions.default,
        passthrough_modules=SandboxRestrictions.passthrough_modules_default
        | {__name__},
    )
    return temporalio.worker.Replayer(
        workflows=[SupressWarningsLazyImportWorkflow],
        workflow_runner=SandboxedWorkflowRunner(restrictions),
    )


def make_workflow_sandbox_passthrough_from_import_of_sibling_module_replayer() -> (
    temporalio.worker.Replayer
):
    restrictions = dataclasses.replace(
        SandboxRestrictions.default,
        passthrough_modules=SandboxRestrictions.passthrough_modules_default
        | {__name__},
    )
    return temporalio.worker.Replayer(
        workflows=[FromImportPassthroughWorkflow],
        workflow_runner=SandboxedWorkflowRunner(restrictions),
    )


class MyZipFile(zipfile.ZipFile):
    pass


# This used to fail because subclass checks were inaccurate
assert issubclass(datetime, datetime)


@dataclass
class GlobalStateWorkflowParams:
    fail_on_first_attempt: bool = False


@workflow.defn
class GlobalStateWorkflow:
    def __init__(self) -> None:
        # We sleep here to defer to other threads so we can test the
        # thread-safety of global state isolation
        with workflow.unsafe.sandbox_unrestricted():
            time.sleep(0)
        self.append("inited")

    @workflow.run
    async def run(self, params: GlobalStateWorkflowParams) -> dict[str, list[str]]:
        self.append("started")
        if params.fail_on_first_attempt:
            raise ApplicationError("Failing first attempt")
        # Wait for "finish" to be in the state
        await workflow.wait_condition(lambda: "finish" in global_state)
        return self.state()

    @workflow.signal
    def append(self, str: str) -> None:
        global_state.append(str)
        stateful_module.module_state.append(str)

    @workflow.query
    def state(self) -> dict[str, list[str]]:
        return {"global": global_state, "module": stateful_module.module_state}


@pytest.mark.parametrize(
    "sandboxed_passthrough_modules",
    [
        # TODO(cretz): Disabling until https://github.com/protocolbuffers/upb/pull/804
        # SandboxRestrictions.passthrough_modules_minimum,
        pytest.param(
            SandboxRestrictions.passthrough_modules_with_temporal,
            marks=pytest.mark.export_history(
                replay_factory=make_workflow_sandbox_global_state_temporal_replayer
            ),
        ),
        pytest.param(
            SandboxRestrictions.passthrough_modules_maximum,
            marks=pytest.mark.export_history(
                replay_factory=make_workflow_sandbox_global_state_maximum_replayer
            ),
        ),
    ],
)
async def test_workflow_sandbox_global_state(
    client: Client,
    sandboxed_passthrough_modules: set[str],
):
    global global_state
    async with new_worker(
        client,
        GlobalStateWorkflow,
        sandboxed_passthrough_modules=sandboxed_passthrough_modules,
    ) as worker:
        # Start several workflows in the sandbox and make sure none of it
        # clashes
        handles: list[WorkflowHandle] = []
        for _ in range(10):
            handles.append(
                await client.start_workflow(
                    GlobalStateWorkflow.run,
                    GlobalStateWorkflowParams(),
                    id=f"workflow-{uuid.uuid4()}",
                    task_queue=worker.task_queue,
                )
            )

        # Wait until every workflow started
        async def handle_started(handle: WorkflowHandle) -> bool:
            return (
                "started" in (await handle.query(GlobalStateWorkflow.state))["global"]
            )

        for handle in handles:
            await assert_eq_eventually(True, functools.partial(handle_started, handle))

        # Send a signal to each one, but specific to its index
        for i, handle in enumerate(handles):
            await handle.signal(GlobalStateWorkflow.append, f"signal{i}")

        # Tell each one to finish
        for handle in handles:
            await handle.signal(GlobalStateWorkflow.append, "finish")

        # Get result of each and confirm state is as expected
        for i, handle in enumerate(handles):
            assert {
                "global": ["global orig", "inited", "started", f"signal{i}", "finish"],
                "module": ["module orig", "inited", "started", f"signal{i}", "finish"],
            } == await handle.result()

        # Confirm that _this_ global state wasn't even touched
        assert global_state == ["global orig"]
        assert stateful_module.module_state == ["module orig"]


@workflow.defn
class RunCodeWorkflow:
    @workflow.run
    async def run(self, code: str) -> None:
        try:
            exec(code)
        except RestrictedWorkflowAccessError as err:
            raise ApplicationError(
                str(err), type="RestrictedWorkflowAccessError"
            ) from err


async def test_workflow_sandbox_restrictions(client: Client):
    async with new_worker(client, RunCodeWorkflow) as worker:
        # Check restricted stuff
        invalid_code_to_check = [
            # Restricted module-level callable
            "import os\nos.getcwd()",
            # Even if called from import
            "import os\nfrom os import getcwd\ngetcwd()",
            # Wildcard "use"
            "import glob\nglob.glob('whatever')",
            # Runtime-only access restriction on var
            "import os\n_ = os.name",
            # Builtin
            "open('somefile')",
            # Importing module calling bad thing
            "import tests.worker.workflow_sandbox.testmodules.module_calling_invalid",
            # General library restrictions
            "import datetime\ndatetime.date.today()",
            "import datetime\ndatetime.datetime.now()",
            "import os\ngetattr(os.environ, 'foo')",
            "import os\nos.getenv('foo')",
            "import random\nrandom.choice(['foo', 'bar'])",
            "import secrets\nsecrets.choice(['foo', 'bar'])",
            "import threading\nthreading.current_thread()",
            "import time\ntime.sleep(1)",
            "import concurrent.futures\nconcurrent.futures.ThreadPoolExecutor()",
            "import urllib.request\nurllib.request.urlopen('example.com')",
            "import http.client\nhttp.client.HTTPConnection('example.com')",
            "import uuid\nuuid.uuid4()",
        ]

        # We can only validate this restriction prior to 3.13.12 because we had to exempt it due to
        # https://github.com/python/cpython/issues/140228
        if sys.version_info < (3, 13, 12):
            invalid_code_to_check.append("import os.path\nos.path.abspath('foo')")  # type: ignore[reportUnreachable]

        # uuid7 was only added to the stdlib in 3.14
        if sys.version_info >= (3, 14):
            invalid_code_to_check.append("import uuid\nuuid.uuid7()")  # type: ignore[reportUnreachable]

        # clock_gettime is not available on every platform (e.g. Windows)
        if hasattr(time, "clock_gettime"):
            invalid_code_to_check += [
                "import time\ntime.clock_gettime(time.CLOCK_REALTIME)",
                "import time\ntime.clock_gettime_ns(time.CLOCK_REALTIME)",
            ]

        for code in invalid_code_to_check:
            with pytest.raises(WorkflowFailureError) as err:
                await client.execute_workflow(
                    RunCodeWorkflow.run,
                    code,
                    id=f"workflow-{uuid.uuid4()}",
                    task_queue=worker.task_queue,
                )
            assert isinstance(err.value.cause, ApplicationError)
            assert err.value.cause.type == "RestrictedWorkflowAccessError"

        # Check unrestricted stuff
        valid_code_to_check = [
            # It is totally ok to reference a callable that you cannot call
            "import os\n_ = os.getcwd",
            # Even in an import
            "import os\nfrom os import getcwd\n_ = os.getcwd",
            # Can reference wildcard callable that cannot be called
            "import glob\n_ = glob.glob",
            # Allowed to call random choice when restrictions are disabled
            "import random\n"
            "import temporalio.workflow\n"
            "with temporalio.workflow.unsafe.sandbox_unrestricted():\n"
            "    random.choice(['foo', 'bar'])",
            # Allowed to import bad module when restrictions are disabled
            "import temporalio.workflow\n"
            "with temporalio.workflow.unsafe.sandbox_unrestricted():\n"
            "    import tests.worker.workflow_sandbox.testmodules.module_calling_invalid",
            # General library allowed calls
            "import datetime\ndatetime.date(2001, 1, 1)",
            "import uuid\nuuid.uuid5(uuid.NAMESPACE_DNS, 'example.com')",
            "from pathlib import Path\n"
            "path = original = Path('root')\n"
            "path /= 'child'\n"
            "assert str(path) == str(Path('root') / 'child')\n"
            "assert str(original) == 'root'",
            # Other imports we want to allow
            "from concurrent.futures import ThreadPoolExecutor",
        ]
        for code in valid_code_to_check:
            await client.execute_workflow(
                RunCodeWorkflow.run,
                code,
                id=f"workflow-{uuid.uuid4()}",
                task_queue=worker.task_queue,
            )

    # Confirm it's easy to unrestrict stuff
    async with new_worker(
        client,
        RunCodeWorkflow,
        sandboxed_invalid_module_members=SandboxRestrictions.invalid_module_members_default.with_child_unrestricted(
            "datetime", "date", "today"
        ),
    ) as worker:
        await client.execute_workflow(
            RunCodeWorkflow.run,
            "import datetime\ndatetime.date.today()",
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )

    # Confirm it's easy to add restrictions
    async with new_worker(
        client,
        RunCodeWorkflow,
        sandboxed_invalid_module_members=SandboxRestrictions.invalid_module_members_default
        | SandboxMatcher(children={"datetime": SandboxMatcher(use={"date"})}),
    ) as worker:
        with pytest.raises(WorkflowFailureError) as err:
            await client.execute_workflow(
                RunCodeWorkflow.run,
                "import datetime\ndatetime.date(2001, 1, 1)",
                id=f"workflow-{uuid.uuid4()}",
                task_queue=worker.task_queue,
            )
        assert isinstance(err.value.cause, ApplicationError)
        assert err.value.cause.type == "RestrictedWorkflowAccessError"


@workflow.defn
class DateOperatorWorkflow:
    @workflow.run
    async def run(self) -> int:
        return (date(2010, 1, 20) - date(2010, 1, 1)).days


@pytest.mark.export_history(replay_factory=make_workflow_sandbox_operator_replayer)
async def test_workflow_sandbox_operator(client: Client):
    # Just confirm a simpler operator works
    async with new_worker(client, DateOperatorWorkflow) as worker:
        assert 19 == await client.execute_workflow(
            DateOperatorWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )


global_in_sandbox = workflow.unsafe.in_sandbox()


@workflow.defn
class InSandboxWorkflow:
    def __init__(self) -> None:
        assert global_in_sandbox
        assert workflow.unsafe.in_sandbox()

    @workflow.run
    async def run(self) -> None:
        assert global_in_sandbox
        assert workflow.unsafe.in_sandbox()


@pytest.mark.export_history(replay_factory=make_workflow_sandbox_assert_replayer)
async def test_workflow_sandbox_assert(client: Client):
    async with new_worker(client, InSandboxWorkflow) as worker:
        assert not global_in_sandbox
        assert not workflow.unsafe.in_sandbox()
        await client.execute_workflow(
            InSandboxWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )


@workflow.defn
class AccessStackWorkflow:
    @workflow.run
    async def run(self) -> str:
        return inspect.stack()[0].function


@pytest.mark.export_history(replay_factory=make_workflow_sandbox_access_stack_replayer)
async def test_workflow_sandbox_access_stack(client: Client):
    async with new_worker(client, AccessStackWorkflow) as worker:
        assert "run" == await client.execute_workflow(
            AccessStackWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )


class InstanceCheckEnum(IntEnum):
    FOO = 1
    BAR = 2


@dataclass
class InstanceCheckData:
    some_enum: InstanceCheckEnum


@activity.defn
async def instance_check_activity(param: InstanceCheckData) -> InstanceCheckData:
    assert isinstance(param, InstanceCheckData)
    assert param.some_enum is InstanceCheckEnum.BAR
    return param


@workflow.defn
class InstanceCheckWorkflow:
    @workflow.run
    async def run(self, param: InstanceCheckData) -> InstanceCheckData:
        assert isinstance(param, InstanceCheckData)
        assert param.some_enum is InstanceCheckEnum.BAR
        # Exec child if not a child, otherwise exec activity
        if workflow.info().parent is None:
            return await workflow.execute_child_workflow(
                InstanceCheckWorkflow.run, param
            )
        return await workflow.execute_activity(
            instance_check_activity,
            param,
            schedule_to_close_timeout=timedelta(minutes=1),
        )


@pytest.mark.export_history(
    replay_factory=make_workflow_sandbox_instance_check_replayer
)
async def test_workflow_sandbox_instance_check(client: Client):
    async with new_worker(
        client, InstanceCheckWorkflow, activities=[instance_check_activity]
    ) as worker:
        await client.execute_workflow(
            InstanceCheckWorkflow.run,
            InstanceCheckData(some_enum=InstanceCheckEnum.BAR),
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )


@workflow.defn
class UseProtoWorkflow:
    @workflow.run
    async def run(self, param: SomeMessage) -> SomeMessage:
        assert isinstance(param, SomeMessage)
        return param


@pytest.mark.export_history(replay_factory=make_workflow_sandbox_with_proto_replayer)
async def test_workflow_sandbox_with_proto(client: Client):
    async with new_worker(client, UseProtoWorkflow) as worker:
        param = SomeMessage()
        param.some_duration.FromTimedelta(timedelta(seconds=123))
        result = await client.execute_workflow(
            UseProtoWorkflow.run,
            param,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        assert result is not param and result == param


@workflow.defn
class KnownIssuesWorkflow:
    @workflow.run
    async def run(self) -> None:
        # Calling an internally defined method passing in self that is a
        # restricted proxy object will fail
        try:
            dict.items(os.__dict__)
            raise ApplicationError("Expected failure")
        except TypeError:
            pass

        # Using a subclass of a proxied class is unsupported
        try:
            MyZipFile("some/path")
            raise ApplicationError("Expected failure")
        except RuntimeError as err:
            assert "Restriction state not present" in str(err)


@pytest.mark.export_history(replay_factory=make_workflow_sandbox_known_issues_replayer)
async def test_workflow_sandbox_known_issues(client: Client):
    async with new_worker(client, KnownIssuesWorkflow) as worker:
        await client.execute_workflow(
            KnownIssuesWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )


@workflow.defn
class BadAsyncioWorkflow:
    @workflow.run
    async def run(self, call: str) -> None:
        # Two known bad asyncio task calls, as_completed and wait
        async def return_value(value: str) -> str:
            return value

        task = asyncio.create_task(return_value("val1"))
        try:
            if call == "as_completed":
                for coro in asyncio.as_completed([task]):
                    await coro
            else:
                await asyncio.wait([task])
        except RestrictedWorkflowAccessError as err:
            raise ApplicationError(
                str(err), type="RestrictedWorkflowAccessError"
            ) from err


@pytest.mark.export_history(replay_factory=make_workflow_sandbox_bad_asyncio_replayer)
@pytest.mark.parametrize(
    "call,alternative",
    [("as_completed", "workflow.as_completed()"), ("wait", "workflow.wait()")],
)
async def test_workflow_sandbox_bad_asyncio(
    client: Client, call: str, alternative: str
):
    async with new_worker(client, BadAsyncioWorkflow) as worker:
        with pytest.raises(WorkflowFailureError) as err:
            await client.execute_workflow(
                BadAsyncioWorkflow.run,
                call,
                id=f"workflow-{uuid.uuid4()}",
                task_queue=worker.task_queue,
            )
        assert isinstance(err.value.cause, ApplicationError)
        assert err.value.cause.type == "RestrictedWorkflowAccessError"
        assert (
            f"asyncio.{call}() is non-deterministic, use {alternative} instead"
            in err.value.cause.message
        )


@workflow.defn
class UnsupportedTaskGroupWorkflow:
    @workflow.run
    async def run(self) -> str:
        async with asyncio.TaskGroup() as group:
            task = group.create_task(asyncio.sleep(0, result="done"))
        return task.result()


@pytest.mark.export_history(
    replay_factory=make_workflow_sandbox_task_group_warning_replayer
)
async def test_workflow_sandbox_task_group_warning(client: Client):
    async with new_worker(client, UnsupportedTaskGroupWorkflow) as worker:
        with pytest.warns(
            UserWarning,
            match=r"asyncio\.TaskGroup\(\) has non-deterministic task cancellation order",
        ) as warnings:
            result = await client.execute_workflow(
                UnsupportedTaskGroupWorkflow.run,
                id=f"workflow-{uuid.uuid4()}",
                task_queue=worker.task_queue,
            )
        assert result == "done"
        assert len(warnings) == 1


def new_worker(
    client: Client,
    *workflows: type,
    activities: Sequence[Callable] = [],
    task_queue: str | None = None,
    sandboxed_passthrough_modules: set[str] = set(),
    sandboxed_invalid_module_members: SandboxMatcher | None = None,
) -> Worker:
    restrictions = SandboxRestrictions.default
    if sandboxed_passthrough_modules:
        restrictions = dataclasses.replace(
            restrictions, passthrough_modules=sandboxed_passthrough_modules
        )
    if sandboxed_invalid_module_members:
        restrictions = dataclasses.replace(
            restrictions, invalid_module_members=sandboxed_invalid_module_members
        )
    return Worker(
        client,
        task_queue=task_queue or str(uuid.uuid4()),
        workflows=workflows,
        activities=activities,
        workflow_runner=SandboxedWorkflowRunner(restrictions=restrictions),
    )


class _TestWorkflowInboundInterceptor(WorkflowInboundInterceptor):
    async def execute_workflow(self, input: ExecuteWorkflowInput) -> Any:
        # import in the interceptor to show it will be captured
        # applying this policy should squelch the "after initial workload" warning
        with workflow.unsafe.sandbox_import_notification_policy(
            workflow.SandboxImportNotificationPolicy.WARN_ON_UNINTENTIONAL_PASSTHROUGH
        ):
            import tests.worker.workflow_sandbox.testmodules.lazy_module_interceptor  #  type:ignore[reportUnusedImport] # noqa: F401

        return await super().execute_workflow(input)


class _TestInterceptor(Interceptor):
    def workflow_interceptor_class(
        self, input: WorkflowInterceptorClassInput
    ) -> type[_TestWorkflowInboundInterceptor]:
        return _TestWorkflowInboundInterceptor


@workflow.defn
class LazyImportWorkflow:
    @workflow.run
    async def run(self) -> None:
        try:
            import tests.worker.workflow_sandbox.testmodules.lazy_module  #  type:ignore[reportUnusedImport] # noqa: F401
        except UnintentionalPassthroughError as err:
            raise ApplicationError(
                str(err), type="UnintentionalPassthroughError"
            ) from err


@pytest.mark.export_history(
    replay_factory=make_workflow_sandbox_import_default_warnings_replayer
)
async def test_workflow_sandbox_import_default_warnings(client: Client):
    restrictions = dataclasses.replace(
        SandboxRestrictions.default,
        # passthrough this test module to avoid a ton of noisy warnings
        passthrough_modules=SandboxRestrictions.passthrough_modules_default
        | {"tests.worker.workflow_sandbox.test_runner"},
    )

    async with Worker(
        client,
        task_queue=str(uuid.uuid4()),
        workflows=[LazyImportWorkflow],
        workflow_runner=SandboxedWorkflowRunner(restrictions),
    ) as worker:
        with pytest.warns() as recorder:
            await client.execute_workflow(
                LazyImportWorkflow.run,
                id=f"workflow-{uuid.uuid4()}",
                task_queue=worker.task_queue,
            )

            _assert_expected_warnings(
                recorder,
                {
                    "Module tests.worker.workflow_sandbox.testmodules.lazy_module was imported after initial workflow load.",
                },
            )


async def test_workflow_sandbox_import_workflow_without_warning():
    restrictions = SandboxRestrictions.default.with_import_notification_policy(
        SandboxImportNotificationPolicy.WARN_ON_UNINTENTIONAL_PASSTHROUGH
    )
    with warnings.catch_warnings(record=True) as recorder:
        warnings.simplefilter("always")
        SandboxedWorkflowRunner(restrictions).prepare_workflow(
            workflow._Definition.must_from_class(GlobalStateWorkflow)
        )

    actual_warnings = {str(w.message) for w in recorder}
    assert (
        f"Module {GlobalStateWorkflow.__module__} was not intentionally passed through to the sandbox."
        not in actual_warnings
    )
    assert (
        f"Module {stateful_module.__package__} was not intentionally passed through to the sandbox."
        in actual_warnings
    )


@pytest.mark.parametrize(
    "main_restrictions",
    [
        SandboxRestrictions.default,
        SandboxRestrictions.default.with_passthrough_all_modules(),
        SandboxRestrictions.default.with_passthrough_modules("__temporal_main__"),
    ],
    ids=["default", "all_modules", "main_module"],
)
async def test_workflow_sandbox_validates_workflow_in_main_module(
    main_restrictions: SandboxRestrictions, monkeypatch: pytest.MonkeyPatch
):
    # Load the file as __main__, like running it as a script
    spec = importlib.util.spec_from_file_location(
        "__main__", Path(__file__).parent / "testmodules" / "main_module_workflow.py"
    )
    assert spec and spec.loader
    main_module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(main_module)
    monkeypatch.setitem(sys.modules, "__main__", main_module)

    SandboxedWorkflowRunner(main_restrictions).prepare_workflow(
        workflow._Definition.must_from_class(main_module.MainModuleWorkflow)
    )


@pytest.mark.export_history(
    replay_factory=make_workflow_sandbox_import_all_warnings_replayer
)
async def test_workflow_sandbox_import_all_warnings(client: Client):
    restrictions = dataclasses.replace(
        SandboxRestrictions.default,
        import_notification_policy=SandboxImportNotificationPolicy.WARN_ON_DYNAMIC_IMPORT
        | SandboxImportNotificationPolicy.WARN_ON_UNINTENTIONAL_PASSTHROUGH,
        # passthrough this test module to avoid a ton of noisy warnings
        passthrough_modules=SandboxRestrictions.passthrough_modules_default
        | {"tests.worker.workflow_sandbox.test_runner"},
    )

    async with Worker(
        client,
        task_queue=str(uuid.uuid4()),
        workflows=[LazyImportWorkflow],
        interceptors=[_TestInterceptor()],
        workflow_runner=SandboxedWorkflowRunner(restrictions),
    ) as worker:
        with pytest.warns() as recorder:
            await client.execute_workflow(
                LazyImportWorkflow.run,
                id=f"workflow-{uuid.uuid4()}",
                task_queue=worker.task_queue,
            )

            _assert_expected_warnings(
                recorder,
                {
                    "Module tests.worker.workflow_sandbox.testmodules.lazy_module_interceptor was not intentionally passed through to the sandbox.",
                    "Module tests.worker.workflow_sandbox.testmodules.lazy_module was imported after initial workflow load.",
                    "Module tests.worker.workflow_sandbox.testmodules.lazy_module was not intentionally passed through to the sandbox.",
                },
            )


@pytest.mark.export_history(replay_factory=make_workflow_sandbox_import_errors_replayer)
async def test_workflow_sandbox_import_errors(client: Client):
    restrictions = dataclasses.replace(
        SandboxRestrictions.default,
        import_notification_policy=SandboxImportNotificationPolicy.WARN_ON_DYNAMIC_IMPORT
        | SandboxImportNotificationPolicy.RAISE_ON_UNINTENTIONAL_PASSTHROUGH,
        # passthrough this test module to avoid a ton of noisy warnings
        passthrough_modules=SandboxRestrictions.passthrough_modules_default
        | {"tests.worker.workflow_sandbox.test_runner"},
    )

    async with Worker(
        client,
        task_queue=str(uuid.uuid4()),
        workflows=[LazyImportWorkflow],
        workflow_runner=SandboxedWorkflowRunner(restrictions),
    ) as worker:
        with pytest.raises(WorkflowFailureError) as err:
            await client.execute_workflow(
                LazyImportWorkflow.run,
                id=f"workflow-{uuid.uuid4()}",
                task_queue=worker.task_queue,
            )

        assert isinstance(err.value.cause, ApplicationError)
        assert err.value.cause.type == "UnintentionalPassthroughError"
        assert (
            "Module tests.worker.workflow_sandbox.testmodules.lazy_module was not intentionally passed through to the sandbox."
            == err.value.cause.message
        )


@workflow.defn
class SupressWarningsLazyImportWorkflow:
    @workflow.run
    async def run(self) -> None:
        with workflow.unsafe.sandbox_import_notification_policy(
            SandboxImportNotificationPolicy.SILENT
        ):
            try:
                import tests.worker.workflow_sandbox.testmodules.lazy_module  #  type:ignore[reportUnusedImport] # noqa: F401
            except UserWarning:
                raise ApplicationError("No warnings were expected")


@pytest.mark.export_history(
    replay_factory=make_workflow_sandbox_import_suppress_warnings_replayer
)
async def test_workflow_sandbox_import_suppress_warnings(client: Client):
    restrictions = dataclasses.replace(
        SandboxRestrictions.default,
        # passthrough this test module to avoid a ton of noisy warnings
        passthrough_modules=SandboxRestrictions.passthrough_modules_default
        | {"tests.worker.workflow_sandbox.test_runner"},
    )

    async with Worker(
        client,
        task_queue=str(uuid.uuid4()),
        workflows=[SupressWarningsLazyImportWorkflow],
        workflow_runner=SandboxedWorkflowRunner(restrictions),
    ) as worker:
        with warnings.catch_warnings(record=True) as recorder:
            warnings.simplefilter("always")
            await client.execute_workflow(
                SupressWarningsLazyImportWorkflow.run,
                id=f"workflow-{uuid.uuid4()}",
                task_queue=worker.task_queue,
            )
            assert len(recorder) == 0, "Expected no warnings to be issued"


@pytest.mark.export_history(
    replay_factory=make_workflow_sandbox_passthrough_from_import_of_sibling_module_replayer
)
async def test_workflow_sandbox_passthrough_from_import_of_sibling_module(
    client: Client,
):
    async with new_worker(client, FromImportPassthroughWorkflow) as worker:
        module_id = await client.execute_workflow(
            FromImportPassthroughWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
    assert module_id == id(stateful_module)


def _assert_expected_warnings(
    recorder: pytest.WarningsRecorder, expected_warnings: set[str]
):
    actual_warnings = {str(w.message) for w in recorder}
    assert expected_warnings <= actual_warnings
