from __future__ import annotations

import asyncio
import concurrent.futures
import multiprocessing
import multiprocessing.context
import os
import sys
import uuid
from collections.abc import Awaitable, Callable, Sequence
from contextlib import contextmanager
from datetime import timedelta
from typing import Any
from unittest.mock import Mock
from urllib.request import urlopen

import nexusrpc
import pytest

import temporalio.api.enums.v1
import temporalio.common
import temporalio.nexus
import temporalio.service
import temporalio.worker._worker
from temporalio import activity, workflow
from temporalio.api.workflowservice.v1 import (
    DescribeNamespaceRequest,
    DescribeWorkerDeploymentRequest,
    DescribeWorkerDeploymentResponse,
    SetWorkerDeploymentCurrentVersionRequest,
    SetWorkerDeploymentCurrentVersionResponse,
    SetWorkerDeploymentRampingVersionRequest,
    SetWorkerDeploymentRampingVersionResponse,
)
from temporalio.client import (
    Client,
    WorkflowHandle,
)
from temporalio.common import PinnedVersioningOverride, RawValue, VersioningBehavior
from temporalio.exceptions import ActivityError, ApplicationError
from temporalio.runtime import (
    PrometheusConfig,
    Runtime,
    TelemetryConfig,
)
from temporalio.service import RPCError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import (
    CustomSlotSupplier,
    FixedSizeSlotSupplier,
    NexusSlotInfo,
    PollerBehaviorAutoscaling,
    Replayer,
    ResourceBasedSlotConfig,
    ResourceBasedSlotSupplier,
    ResourceBasedTunerConfig,
    SlotMarkUsedContext,
    SlotPermit,
    SlotReleaseContext,
    SlotReserveContext,
    Worker,
    WorkerDeploymentConfig,
    WorkerDeploymentVersion,
    WorkerTuner,
    WorkflowSlotInfo,
)
from temporalio.worker.workflow_sandbox import SandboxedWorkflowRunner
from temporalio.workflow import DynamicWorkflowConfig, VersioningIntent
from tests.helpers import (
    assert_eventually,
    find_free_port,
    load_task_queue,
    new_worker,
)
from tests.helpers.fork import _ForkTestResult, _TestFork
from tests.helpers.nexus import make_nexus_endpoint_name


class ActivityProgressSteps:
    def __init__(self, *, hold_speculative_followup: bool = False) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.hold_speculative_followup = hold_speculative_followup
        self.speculative_followup_started = asyncio.Event()
        self.release_speculative_followup = asyncio.Event()
        self.speculative_starts: list[bool] = []

    @activity.defn
    async def step(self, index: int) -> int:
        speculative = activity.info().task_token.startswith(b"precommit_activity_")
        self.speculative_starts.append(speculative)
        if index == 0:
            self.started.set()
            await self.release.wait()
        elif index == 1 and speculative and self.hold_speculative_followup:
            self.speculative_followup_started.set()
            await self.release_speculative_followup.wait()
        elif index == 2 and self.hold_speculative_followup:
            await self.speculative_followup_started.wait()
        if index == -1:
            raise ApplicationError("follow-up failed", non_retryable=True)
        return index + 1


@workflow.defn
class ActivityProgressWorkflow:
    @workflow.run
    async def run(
        self,
        try_execute_locally: bool,
        mixed_completion: bool,
        start_on_lease: bool = False,
    ) -> int:
        if start_on_lease:
            await workflow.execute_activity_method(
                ActivityProgressSteps.step,
                4,
                start_to_close_timeout=timedelta(seconds=30),
                try_execute_locally=True,
            )
        index = 0
        for _ in range(3):
            step = workflow.start_activity_method(
                ActivityProgressSteps.step,
                index,
                start_to_close_timeout=timedelta(seconds=30),
                try_execute_locally=try_execute_locally
                and (index != 0 or not start_on_lease),
            )
            if index == 0 and mixed_completion:
                asyncio.create_task(workflow.sleep(60))
            index = await step
        return index

    @workflow.signal
    def advance_history(self) -> None:
        pass


async def _require_activity_progress(client: Client, env: WorkflowEnvironment) -> None:
    if env.supports_time_skipping_v1:
        pytest.skip("Test Server doesn't support workflow progress commits")
    namespace = await client.workflow_service.describe_namespace(
        DescribeNamespaceRequest(namespace=client.namespace)
    )
    if not namespace.namespace_info.capabilities.workflow_progress_commit:
        pytest.skip(
            "Requires a Server namespace with workflow progress commits enabled"
        )


async def _release_initial_activity(
    handle: WorkflowHandle[Any, int], steps: ActivityProgressSteps
) -> None:
    await steps.started.wait()

    async def initial_task_committed() -> None:
        assert any(
            event.event_type
            == temporalio.api.enums.v1.EventType.EVENT_TYPE_WORKFLOW_TASK_COMPLETED
            for event in (await handle.fetch_history()).events
        )

    await assert_eventually(initial_task_committed)
    steps.release.set()


@pytest.mark.parametrize(
    ("enabled", "try_execute_locally", "mixed_completion", "expected_tasks"),
    [
        pytest.param(False, False, False, 4, id="disabled"),
        pytest.param(True, False, False, 1, id="progress-only"),
        pytest.param(True, True, False, 1, id="combined"),
        pytest.param(True, False, True, 2, id="mixed-completion"),
    ],
)
async def test_activity_driven_workflow_progress(
    client: Client,
    env: WorkflowEnvironment,
    enabled: bool,
    try_execute_locally: bool,
    mixed_completion: bool,
    expected_tasks: int,
) -> None:
    await _require_activity_progress(client, env)

    steps = ActivityProgressSteps()
    async with new_worker(
        client,
        ActivityProgressWorkflow,
        activities=[steps.step],
        speculative_workflow_task_on_activity_completion=enabled,
    ) as worker:
        async with asyncio.timeout(25):
            handle = await client.start_workflow(
                ActivityProgressWorkflow.run,
                args=[try_execute_locally, mixed_completion],
                id=str(uuid.uuid4()),
                task_queue=worker.task_queue,
            )
            await _release_initial_activity(handle, steps)
            assert await handle.result() == 3
            history = await handle.fetch_history()

    assert steps.speculative_starts == [False, try_execute_locally, try_execute_locally]
    if try_execute_locally:
        first_result = next(
            event
            for event in history.events
            if event.event_type
            == temporalio.api.enums.v1.EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED
        )
        assert first_result.HasField("workflow_progress_metadata")

    event_types = [event.event_type for event in history.events]
    assert (
        temporalio.api.enums.v1.EventType.EVENT_TYPE_WORKFLOW_TASK_FAILED
        not in event_types
    )
    first_completion = event_types.index(
        temporalio.api.enums.v1.EventType.EVENT_TYPE_WORKFLOW_TASK_COMPLETED
    )
    first_schedule = event_types.index(
        temporalio.api.enums.v1.EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED
    )
    if mixed_completion:
        assert (
            first_schedule
            < event_types.index(
                temporalio.api.enums.v1.EventType.EVENT_TYPE_TIMER_STARTED
            )
            < first_completion
        )
    else:
        assert first_completion < first_schedule
    assert (
        event_types.count(
            temporalio.api.enums.v1.EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED
        )
        == 3
    )
    assert (
        event_types.count(
            temporalio.api.enums.v1.EventType.EVENT_TYPE_WORKFLOW_TASK_STARTED
        )
        == expected_tasks
    )
    await Replayer(workflows=[ActivityProgressWorkflow]).replay_workflow(history)


@pytest.mark.skipif(
    not os.environ.get("TEMPORAL_TEST_WORKFLOW_TASK_LEASES"),
    reason="Requires a Server configured to grant Workflow Task leases",
)
async def test_leased_workflow_task_followed_by_activity_progress(
    client: Client, env: WorkflowEnvironment
) -> None:
    await _require_activity_progress(client, env)
    steps = ActivityProgressSteps()
    async with new_worker(
        client,
        ActivityProgressWorkflow,
        activities=[steps.step],
        speculative_workflow_task_on_activity_completion=True,
        use_workflow_task_lease=True,
    ) as worker:
        async with asyncio.timeout(25):
            handle = await client.start_workflow(
                ActivityProgressWorkflow.run,
                args=[True, False, True],
                id=str(uuid.uuid4()),
                task_queue=worker.task_queue,
            )
            await _release_initial_activity(handle, steps)
            assert await handle.result() == 3
            history = await handle.fetch_history()

    assert steps.speculative_starts == [True, False, True, True]
    event_type = temporalio.api.enums.v1.EventType
    (checkpoint,) = [
        event
        for event in history.events
        if event.event_type == event_type.EVENT_TYPE_WORKFLOW_TASK_COMPLETED
    ]
    leased, anchor, *followups = [
        event
        for event in history.events
        if event.event_type == event_type.EVENT_TYPE_ACTIVITY_TASK_COMPLETED
    ]
    assert (
        leased.event_id
        < checkpoint.event_id
        < anchor.activity_task_completed_event_attributes.scheduled_event_id
        < anchor.event_id
    )
    assert all(
        event.HasField("workflow_progress_metadata") for event in [anchor, *followups]
    )
    await Replayer(workflows=[ActivityProgressWorkflow]).replay_workflow(history)


async def test_activity_driven_progress_falls_back_after_signal(
    client: Client, env: WorkflowEnvironment
) -> None:
    await _require_activity_progress(client, env)
    steps = ActivityProgressSteps(hold_speculative_followup=True)
    async with new_worker(
        client,
        ActivityProgressWorkflow,
        activities=[steps.step],
        speculative_workflow_task_on_activity_completion=True,
    ) as worker:
        try:
            async with asyncio.timeout(15):
                handle = await client.start_workflow(
                    ActivityProgressWorkflow.run,
                    args=[True, False],
                    id=str(uuid.uuid4()),
                    task_queue=worker.task_queue,
                    task_timeout=timedelta(seconds=3),
                )
                await _release_initial_activity(handle, steps)
                await steps.speculative_followup_started.wait()
                await handle.signal(ActivityProgressWorkflow.advance_history)
                assert await handle.result() == 3
                history = await handle.fetch_history()
        finally:
            steps.release_speculative_followup.set()

    first_result = next(
        event
        for event in history.events
        if event.event_type
        == temporalio.api.enums.v1.EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED
    )
    assert not first_result.HasField("workflow_progress_metadata")
    assert steps.speculative_starts[:3] == [False, True, False]
    await Replayer(workflows=[ActivityProgressWorkflow]).replay_workflow(history)


@workflow.defn
class ActivityProgressBoundaryWorkflow:
    @workflow.run
    async def run(self, scenario: str) -> int:
        timeout = timedelta(seconds=30)
        await workflow.execute_activity_method(
            ActivityProgressSteps.step, 0, start_to_close_timeout=timeout
        )
        fail_followup = scenario == "failed-activity"
        first = workflow.start_activity_method(
            ActivityProgressSteps.step,
            -1 if fail_followup else 1,
            start_to_close_timeout=timeout,
            try_execute_locally=True,
        )
        if fail_followup:
            try:
                return await first
            except ActivityError:
                return -1
        if scenario == "fallback-on-shutdown":
            result = await first
            workflow.upsert_memo({"phase": "followup"})
            return result
        if scenario == "mixed-batch":
            workflow.upsert_memo({"phase": "followup"})
        second = workflow.start_activity_method(
            ActivityProgressSteps.step,
            2,
            start_to_close_timeout=timeout,
            try_execute_locally=True,
        )
        if scenario == "close-with-pending":
            return await second
        return (await first) + (await second)


@pytest.mark.parametrize(
    ("scenario", "result", "speculative_starts", "progress_committed"),
    [
        ("mixed-batch", 5, [False, False, False], False),
        ("failed-activity", -1, [False, True], True),
        ("close-with-pending", 3, [False, True, True], True),
    ],
    ids=["mixed-batch", "failed-activity", "close-with-pending"],
)
async def test_activity_driven_progress_respects_speculation_boundaries(
    client: Client,
    env: WorkflowEnvironment,
    scenario: str,
    result: int,
    speculative_starts: list[bool],
    progress_committed: bool,
) -> None:
    await _require_activity_progress(client, env)
    steps = ActivityProgressSteps(
        hold_speculative_followup=scenario == "close-with-pending"
    )
    async with new_worker(
        client,
        ActivityProgressBoundaryWorkflow,
        activities=[steps.step],
        speculative_workflow_task_on_activity_completion=True,
    ) as worker:
        try:
            async with asyncio.timeout(15):
                handle = await client.start_workflow(
                    ActivityProgressBoundaryWorkflow.run,
                    scenario,
                    id=str(uuid.uuid4()),
                    task_queue=worker.task_queue,
                )
                await _release_initial_activity(handle, steps)
                assert await handle.result() == result
                history = await handle.fetch_history()
        finally:
            steps.release_speculative_followup.set()

    assert steps.speculative_starts == speculative_starts
    first_result = next(
        event
        for event in history.events
        if event.event_type
        == temporalio.api.enums.v1.EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED
    )
    assert first_result.HasField("workflow_progress_metadata") == progress_committed
    await Replayer(workflows=[ActivityProgressBoundaryWorkflow]).replay_workflow(
        history
    )


async def test_activity_driven_progress_reports_fallback_during_shutdown(
    client: Client, env: WorkflowEnvironment
) -> None:
    await _require_activity_progress(client, env)
    steps = ActivityProgressSteps(hold_speculative_followup=True)
    async with asyncio.timeout(15):
        async with new_worker(
            client,
            ActivityProgressBoundaryWorkflow,
            activities=[steps.step],
            speculative_workflow_task_on_activity_completion=True,
            graceful_shutdown_timeout=timedelta(seconds=5),
        ) as worker:
            handle = await client.start_workflow(
                ActivityProgressBoundaryWorkflow.run,
                "fallback-on-shutdown",
                id=str(uuid.uuid4()),
                task_queue=worker.task_queue,
            )
            await _release_initial_activity(handle, steps)
            await steps.speculative_followup_started.wait()
            worker._bridge_worker.initiate_shutdown()
            steps.release_speculative_followup.set()

        async with new_worker(
            client,
            ActivityProgressBoundaryWorkflow,
            activities=[steps.step],
            task_queue=worker.task_queue,
        ):
            assert await handle.result() == 2


def test_load_default_worker_binary_id():
    # Just run it twice and confirm it didn't change
    val1 = temporalio.worker._worker.load_default_build_id(memoize=False)
    val2 = temporalio.worker._worker.load_default_build_id(memoize=False)
    assert val1 == val2


@pytest.mark.skipif(
    sys.version_info < (3, 14),
    reason="InterpreterPoolExecutor requires Python 3.14 or newer",
)
@pytest.mark.parametrize("subclass", [False, True])
def test_activity_executor_rejects_interpreter_pool(subclass: bool):
    if sys.version_info >= (3, 14):

        class CustomInterpreterPoolExecutor(concurrent.futures.InterpreterPoolExecutor):  # pyright: ignore[reportUnreachable]
            pass

        executor_class = concurrent.futures.InterpreterPoolExecutor
        if subclass:
            executor_class = CustomInterpreterPoolExecutor

        client = Mock(spec=Client)
        client.config.return_value = {"plugins": []}
        with executor_class(max_workers=1) as executor:
            with pytest.raises(
                ValueError,
                match="InterpreterPoolExecutor is not supported as an activity_executor",
            ):
                Worker(
                    client,
                    task_queue="test-interpreter-pool",
                    activities=[never_run_activity],
                    activity_executor=executor,
                )


@activity.defn
async def never_run_activity() -> None:
    raise NotImplementedError


@workflow.defn
class NeverRunWorkflow:
    @workflow.run
    async def run(self) -> None:
        raise NotImplementedError


@workflow.defn
class TestClientUpdateWorkflow:
    @workflow.run
    async def run(self) -> None:
        await workflow.execute_activity(
            "capture_client_activity",
            start_to_close_timeout=timedelta(seconds=10),
        )


@nexusrpc.handler.service_handler
class NeverRunService:
    @nexusrpc.handler.sync_operation
    async def never_run_operation(
        self, _ctx: nexusrpc.handler.StartOperationContext, _input: None
    ) -> None:
        raise NotImplementedError

    @temporalio.nexus.workflow_run_operation
    async def never_run_workflow_run_operation(
        self, _ctx: temporalio.nexus.WorkflowRunOperationContext, _input: None
    ) -> temporalio.nexus.WorkflowHandle[None]:
        raise NotImplementedError


async def test_worker_fatal_error_run(client: Client):
    # Run worker with injected workflow poll error
    worker = await create_no_cache_worker(client)
    with pytest.raises(RuntimeError) as err:
        with WorkerFailureInjector(worker) as inj:
            inj.workflow.poll_fail_queue.put_nowait(RuntimeError("OH NO"))
            await worker.run()
    assert str(err.value) == "Workflow worker failed"
    assert err.value.__cause__ and str(err.value.__cause__) == "OH NO"

    # Run worker with injected activity poll error
    worker = await create_no_cache_worker(client)
    with pytest.raises(RuntimeError) as err:
        with WorkerFailureInjector(worker) as inj:
            inj.activity.poll_fail_queue.put_nowait(RuntimeError("OH NO"))
            await worker.run()
    assert str(err.value) == "Activity worker failed"
    assert err.value.__cause__ and str(err.value.__cause__) == "OH NO"

    # Run worker with them both injected (was causing warning for not retrieving
    # the second error)
    worker = await create_no_cache_worker(client)
    with pytest.raises(RuntimeError) as err:
        with WorkerFailureInjector(worker) as inj:
            inj.workflow.poll_fail_queue.put_nowait(RuntimeError("OH NO"))
            inj.activity.poll_fail_queue.put_nowait(RuntimeError("OH NO"))
            await worker.run()
    assert str(err.value).endswith("worker failed")
    assert err.value.__cause__ and str(err.value.__cause__) == "OH NO"


async def test_worker_fatal_error_with(client: Client):
    # Start the worker, wait a short bit, fail it, wait for long time (will be
    # cancelled)
    worker = await create_no_cache_worker(client)
    with pytest.raises(RuntimeError) as err:
        with WorkerFailureInjector(worker) as inj:
            async with worker:
                await asyncio.sleep(0.1)
                inj.workflow.poll_fail_queue.put_nowait(RuntimeError("OH NO"))
                await asyncio.sleep(1000)
    assert str(err.value) == "Workflow worker failed"
    assert err.value.__cause__ and str(err.value.__cause__) == "OH NO"

    # Raise inside the async with and confirm it works
    worker = await create_no_cache_worker(client)
    with pytest.raises(RuntimeError) as err:
        with WorkerFailureInjector(worker) as inj:
            async with worker:
                raise RuntimeError("IN WITH")
    assert str(err.value) == "IN WITH"

    # Demonstrate that inner re-thrown failure swallows worker failure
    worker = await create_no_cache_worker(client)
    with pytest.raises(RuntimeError) as err:
        with WorkerFailureInjector(worker) as inj:
            async with worker:
                inj.workflow.poll_fail_queue.put_nowait(RuntimeError("OH NO"))
                try:
                    await asyncio.sleep(1000)
                except BaseException as inner_err:
                    raise RuntimeError("Caught cancel") from inner_err
    assert str(err.value) == "Caught cancel"
    assert err.value.__cause__ and type(err.value.__cause__) is asyncio.CancelledError


async def test_worker_fatal_error_callback(client: Client):
    callback_err: BaseException | None = None

    async def on_fatal_error(exc: BaseException) -> None:
        nonlocal callback_err
        callback_err = exc

    worker = await create_no_cache_worker(client, on_fatal_error)
    with pytest.raises(RuntimeError) as err:
        with WorkerFailureInjector(worker) as inj:
            async with worker:
                await asyncio.sleep(0.1)
                inj.workflow.poll_fail_queue.put_nowait(RuntimeError("OH NO"))
                await asyncio.sleep(1000)
    assert err.value is callback_err


async def test_worker_cancel_run(client: Client):
    worker = await create_no_cache_worker(client)
    assert not worker.is_running and not worker.is_shutdown
    run_task = asyncio.create_task(worker.run())
    await asyncio.sleep(0.3)
    assert worker.is_running and not worker.is_shutdown
    run_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run_task
    assert not worker.is_running and worker.is_shutdown


@activity.defn
async def say_hello(name: str) -> str:
    return f"Hello, {name}!"


@workflow.defn
class WaitOnSignalWorkflow:
    def __init__(self) -> None:
        self._last_signal = "<none>"

    @workflow.run
    async def run(self) -> None:
        await workflow.wait_condition(lambda: self._last_signal == "finish")
        await workflow.execute_activity(
            say_hello,
            "hi",
            versioning_intent=VersioningIntent.DEFAULT,
            start_to_close_timeout=timedelta(seconds=5),
        )

    @workflow.signal
    def my_signal(self, value: str) -> None:
        self._last_signal = value
        workflow.logger.info(f"Signal: {value}")


async def test_worker_run_while_running_raises_already_started(client: Client):
    async with new_worker(
        client, WaitOnSignalWorkflow, activities=[say_hello]
    ) as worker:

        async def complete_workflow() -> None:
            handle = await client.start_workflow(
                WaitOnSignalWorkflow.run,
                id=f"wf-{uuid.uuid4()}",
                task_queue=worker.task_queue,
            )
            await handle.signal(WaitOnSignalWorkflow.my_signal, "finish")
            await handle.result()

        # is_running includes validation, so complete work before testing this state.
        await complete_workflow()
        with pytest.raises(RuntimeError, match="^Already started$"):
            await worker.run()
        await complete_workflow()
        assert worker.is_running


async def test_worker_run_after_shutdown_raises_already_started(client: Client):
    worker = await create_no_cache_worker(client)
    async with worker:

        async def is_running() -> None:
            assert worker.is_running

        await assert_eventually(is_running)
    assert worker.is_shutdown
    with pytest.raises(RuntimeError, match="^Already started$"):
        await worker.run()


async def test_worker_run_before_validation_finishes_raises_already_started(
    client: Client, monkeypatch: pytest.MonkeyPatch
):
    worker = new_worker(client, WaitOnSignalWorkflow, activities=[say_hello])
    original_validate = worker._bridge_worker.validate
    validated = asyncio.Event()
    continue_run = asyncio.Event()

    async def validate() -> Any:
        result = await original_validate()
        validated.set()
        await continue_run.wait()
        return result

    # Hold validation's return so the calls overlap even with a fast server.
    monkeypatch.setattr(worker._bridge_worker, "validate", validate)
    first_run = asyncio.create_task(worker.run())
    try:
        await asyncio.wait_for(validated.wait(), 10)
        with pytest.raises(RuntimeError, match="^Already started$"):
            await worker.run()
        assert worker.is_running and not worker.is_shutdown
        continue_run.set()

        # The first run is unaffected and still completes a workflow
        handle = await client.start_workflow(
            WaitOnSignalWorkflow.run,
            id=f"wf-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        await handle.signal(WaitOnSignalWorkflow.my_signal, "finish")
        await handle.result()
    finally:
        continue_run.set()
        await worker.shutdown()
        await first_run


async def test_worker_run_inside_async_with_raises_already_started(client: Client):
    # `async with` already runs the worker in the background
    worker = await create_no_cache_worker(client)
    with pytest.raises(RuntimeError, match="^Already started$"):
        async with worker:
            await worker.run()


async def test_worker_validate_fail(client: Client, env: WorkflowEnvironment):
    if env.supports_time_skipping_v1:
        pytest.skip("Java test server does not appear to fail on invalid namespace")
    # Try to run a worker on an invalid namespace
    config = client.config()
    config["namespace"] = "does-not-exist"
    client = Client(**config)
    with pytest.raises(RuntimeError) as err:
        await Worker(
            client, task_queue=f"tq-{uuid.uuid4()}", workflows=[NeverRunWorkflow]
        ).run()
    assert str(err.value).startswith("Worker validation failed")


async def test_worker_validate_fail_does_not_hang_shutdown(
    client: Client, env: WorkflowEnvironment
):
    if env.supports_time_skipping_v1:
        pytest.skip("Java test server does not appear to fail on invalid namespace")
    config = client.config()
    config["namespace"] = "does-not-exist"
    client = Client(**config)

    # Calling shutdown() after run() raised should return right away
    worker = Worker(
        client, task_queue=f"tq-{uuid.uuid4()}", workflows=[NeverRunWorkflow]
    )
    with pytest.raises(RuntimeError, match="^Worker validation failed"):
        await worker.run()
    await asyncio.wait_for(worker.shutdown(), 10)
    assert worker.is_shutdown and not worker.is_running
    with pytest.raises(RuntimeError, match="^Already started$"):
        await worker.run()

    # async with should raise the validation error instead of hanging
    async def run_in_context() -> None:
        async with Worker(
            client, task_queue=f"tq-{uuid.uuid4()}", workflows=[NeverRunWorkflow]
        ):
            # The worker cancels this when it fails
            await asyncio.Future()

    with pytest.raises(RuntimeError, match="^Worker validation failed"):
        await asyncio.wait_for(run_in_context(), 10)


async def test_can_run_resource_based_worker(client: Client):
    tuner = WorkerTuner.create_resource_based(
        target_memory_usage=0.5,
        target_cpu_usage=0.5,
        workflow_config=ResourceBasedSlotConfig(5, 20, timedelta(seconds=0)),
        # Ensure we can assume defaults when specifying only some options
        activity_config=ResourceBasedSlotConfig(minimum_slots=1),
    )
    async with new_worker(
        client,
        WaitOnSignalWorkflow,
        activities=[say_hello],
        tuner=tuner,
    ) as w:
        wf1 = await client.start_workflow(
            WaitOnSignalWorkflow.run,
            id=f"resource-based-{uuid.uuid4()}",
            task_queue=w.task_queue,
        )
        await wf1.signal(WaitOnSignalWorkflow.my_signal, "finish")
        await wf1.result()


async def test_can_run_composite_tuner_worker(client: Client):
    resource_based_options = ResourceBasedTunerConfig(0.5, 0.5)
    tuner = WorkerTuner.create_composite(
        workflow_supplier=FixedSizeSlotSupplier(5),
        activity_supplier=ResourceBasedSlotSupplier(
            ResourceBasedSlotConfig(
                minimum_slots=1,
                maximum_slots=20,
                ramp_throttle=timedelta(milliseconds=60),
            ),
            resource_based_options,
        ),
        local_activity_supplier=ResourceBasedSlotSupplier(
            ResourceBasedSlotConfig(
                minimum_slots=1,
                maximum_slots=5,
                ramp_throttle=timedelta(milliseconds=60),
            ),
            resource_based_options,
        ),
        nexus_supplier=FixedSizeSlotSupplier(10),
    )
    async with new_worker(
        client,
        WaitOnSignalWorkflow,
        activities=[say_hello],
        tuner=tuner,
    ) as w:
        wf1 = await client.start_workflow(
            WaitOnSignalWorkflow.run,
            id=f"composite-tuner-{uuid.uuid4()}",
            task_queue=w.task_queue,
        )
        await wf1.signal(WaitOnSignalWorkflow.my_signal, "finish")
        await wf1.result()


async def test_cant_specify_max_concurrent_and_tuner(client: Client):
    tuner = WorkerTuner.create_resource_based(
        target_memory_usage=0.5,
        target_cpu_usage=0.5,
        workflow_config=ResourceBasedSlotConfig(5, 20, timedelta(seconds=0)),
    )
    with pytest.raises(ValueError) as err:
        async with new_worker(
            client,
            WaitOnSignalWorkflow,
            activities=[say_hello],
            tuner=tuner,
            max_concurrent_workflow_tasks=10,
        ):
            pass
    assert "Cannot specify " in str(err.value)
    assert "when also specifying tuner" in str(err.value)


async def test_warns_when_workers_too_low(client: Client):
    # The Worker constructor gives these warnings, so the test does not run the workers.
    tuner = WorkerTuner.create_resource_based(
        target_memory_usage=0.5,
        target_cpu_usage=0.5,
    )
    with concurrent.futures.ThreadPoolExecutor() as executor:
        with pytest.warns(
            UserWarning,
            match="Worker max_concurrent_activities is 500 but activity_executor's max_workers is only",
        ):
            new_worker(
                client,
                WaitOnSignalWorkflow,
                activities=[say_hello],
                tuner=tuner,
                activity_executor=executor,
            )
    with concurrent.futures.ThreadPoolExecutor() as executor:
        with pytest.warns(
            UserWarning,
            match="Worker max_concurrent_nexus_tasks is 500 but nexus_task_executor's max_workers is only",
        ):
            new_worker(
                client,
                WaitOnSignalWorkflow,
                nexus_service_handlers=[NeverRunService()],
                tuner=tuner,
                nexus_task_executor=executor,
            )


@nexusrpc.handler.service_handler
class SayHelloService:
    @nexusrpc.handler.sync_operation
    async def say_hello(
        self, _ctx: nexusrpc.handler.StartOperationContext, name: str
    ) -> str:
        return f"Hello, {name}!"


@workflow.defn
class CustomSlotSupplierWorkflow:
    def __init__(self) -> None:
        self._last_signal = "<none>"

    @workflow.run
    async def run(self) -> None:
        await workflow.wait_condition(lambda: self._last_signal == "finish")
        await workflow.execute_activity(
            say_hello,
            "hi",
            versioning_intent=VersioningIntent.DEFAULT,
            start_to_close_timeout=timedelta(seconds=5),
        )
        await workflow.execute_local_activity(
            say_hello,
            "hi",
            start_to_close_timeout=timedelta(seconds=5),
        )
        nexus_client = workflow.create_nexus_client(
            endpoint=make_nexus_endpoint_name(workflow.info().task_queue),
            service=SayHelloService,
        )
        await nexus_client.execute_operation(
            SayHelloService.say_hello,
            "hi",
        )

    @workflow.signal
    def my_signal(self, value: str) -> None:
        self._last_signal = value
        workflow.logger.info(f"Signal: {value}")


@pytest.mark.requires_local_server
async def test_custom_slot_supplier(client: Client, env: WorkflowEnvironment):
    if env.supports_time_skipping_v1:
        pytest.skip("Nexus tests don't work under Java test server")

    class MyPermit(SlotPermit):
        def __init__(self, pnum: int, slot_type: str):
            super().__init__()
            self.pnum = pnum
            self.slot_type = slot_type

    # Activity and local activity slot infos have the same shape, so the slot
    # type recorded on the permit at reservation is used to tell them apart.
    def slot_info_fields(permit: MyPermit, info: Any) -> tuple[Any, ...]:
        if isinstance(info, WorkflowSlotInfo):
            return (permit.slot_type, info.workflow_type, info.is_sticky)
        if isinstance(info, NexusSlotInfo):
            return (permit.slot_type, info.service, info.operation)
        return (permit.slot_type, info.activity_type)

    class MySlotSupplier(CustomSlotSupplier):
        reserves = 0
        releases = 0
        highest_seen_reserve_on_release = 0
        used = 0
        seen_sticky_kinds = set()
        seen_slot_kinds = set()
        used_slot_infos = set()
        released_slot_infos = set()
        seen_release_info_empty = False
        seen_release_info_nonempty = False

        async def reserve_slot(self, ctx: SlotReserveContext) -> SlotPermit:
            self.reserve_asserts(ctx)
            # Verify an async call doesn't bungle things
            await asyncio.sleep(0.01)
            self.reserves += 1
            return MyPermit(self.reserves, ctx.slot_type)

        def try_reserve_slot(self, ctx: SlotReserveContext) -> SlotPermit | None:
            self.reserve_asserts(ctx)
            return None

        def mark_slot_used(self, ctx: SlotMarkUsedContext) -> None:
            assert ctx.permit is not None
            assert isinstance(ctx.permit, MyPermit)
            assert ctx.permit.pnum is not None
            assert ctx.slot_info is not None
            self.used_slot_infos.add(slot_info_fields(ctx.permit, ctx.slot_info))
            self.used += 1

        def release_slot(self, ctx: SlotReleaseContext) -> None:
            assert ctx.permit is not None
            assert isinstance(ctx.permit, MyPermit)
            assert ctx.permit.pnum is not None
            self.highest_seen_reserve_on_release = max(
                ctx.permit.pnum, self.highest_seen_reserve_on_release
            )
            # Info may be empty, and we should see both empty and not
            if ctx.slot_info is None:
                self.seen_release_info_empty = True
            else:
                self.seen_release_info_nonempty = True
                self.released_slot_infos.add(
                    slot_info_fields(ctx.permit, ctx.slot_info)
                )
            self.releases += 1

        def reserve_asserts(self, ctx: SlotReserveContext) -> None:
            assert ctx.task_queue is not None
            assert ctx.worker_identity is not None
            assert ctx.worker_build_id is not None
            self.seen_sticky_kinds.add(ctx.is_sticky)
            self.seen_slot_kinds.add(ctx.slot_type)

    ss = MySlotSupplier()

    tuner = WorkerTuner.create_composite(
        workflow_supplier=ss,
        activity_supplier=ss,
        local_activity_supplier=ss,
        nexus_supplier=ss,
    )
    async with new_worker(
        client,
        CustomSlotSupplierWorkflow,
        activities=[say_hello],
        nexus_service_handlers=[SayHelloService()],
        tuner=tuner,
        identity="myworker",
    ) as w:
        endpoint_name = make_nexus_endpoint_name(w.task_queue)
        await env.create_nexus_endpoint(endpoint_name, w.task_queue)
        wf1 = await client.start_workflow(
            CustomSlotSupplierWorkflow.run,
            id=f"custom-slot-supplier-{uuid.uuid4()}",
            task_queue=w.task_queue,
        )
        await wf1.signal(CustomSlotSupplierWorkflow.my_signal, "finish")
        await wf1.result()

    # We can't use reserve number directly because there is a technically possible race
    # where the python reserve function appears to complete, but Rust doesn't see that.
    # This isn't solvable without redoing a chunk of pyo3-asyncio. So we only check
    # that the permits passed to release line up.
    assert ss.highest_seen_reserve_on_release >= ss.releases
    assert ss.used == 6
    assert ss.seen_sticky_kinds == {True, False}
    assert ss.seen_slot_kinds == {"workflow", "activity", "local-activity", "nexus"}
    # Callback exceptions are logged and swallowed by the worker, so the slot
    # info fields are checked here rather than inside the supplier.
    assert ss.used_slot_infos == {
        ("workflow", "CustomSlotSupplierWorkflow", False),
        ("workflow", "CustomSlotSupplierWorkflow", True),
        ("activity", "say_hello"),
        ("local-activity", "say_hello"),
        ("nexus", "SayHelloService", "say_hello"),
    }
    assert ss.released_slot_infos == ss.used_slot_infos
    assert ss.seen_release_info_empty
    assert ss.seen_release_info_nonempty


@workflow.defn
class SimpleWorkflow:
    @workflow.run
    async def run(self) -> str:
        return "hi"


async def test_throwing_slot_supplier(client: Client):
    """Ensures a (mostly) broken slot supplier doesn't hose everything up"""

    class ThrowingSlotSupplier(CustomSlotSupplier):
        marked_used = False

        async def reserve_slot(self, ctx: SlotReserveContext) -> SlotPermit:
            # Hand out workflow tasks until one is used
            if ctx.slot_type == "workflow" and not self.marked_used:
                return SlotPermit()
            raise ValueError("I always throw")

        def try_reserve_slot(self, ctx: SlotReserveContext) -> SlotPermit | None:
            raise ValueError("I always throw")

        def mark_slot_used(self, ctx: SlotMarkUsedContext) -> None:
            raise ValueError("I always throw")

        def release_slot(self, ctx: SlotReleaseContext) -> None:
            raise ValueError("I always throw")

    ss = ThrowingSlotSupplier()

    tuner = WorkerTuner.create_composite(
        workflow_supplier=ss,
        activity_supplier=ss,
        local_activity_supplier=ss,
        nexus_supplier=ss,
    )
    async with new_worker(
        client,
        SimpleWorkflow,
        activities=[say_hello],
        tuner=tuner,
    ) as w:
        wf1 = await client.start_workflow(
            SimpleWorkflow.run,
            id=f"throwing-slot-supplier-{uuid.uuid4()}",
            task_queue=w.task_queue,
        )
        await wf1.result()


async def test_blocking_slot_supplier(client: Client):
    class BlockingSlotSupplier(CustomSlotSupplier):
        marked_used = False

        async def reserve_slot(self, ctx: SlotReserveContext) -> SlotPermit:
            await asyncio.get_event_loop().create_future()
            raise ValueError("Should be unreachable")

        def try_reserve_slot(self, ctx: SlotReserveContext) -> SlotPermit | None:
            return None

        def mark_slot_used(self, ctx: SlotMarkUsedContext) -> None:
            return None

        def release_slot(self, ctx: SlotReleaseContext) -> None:
            return None

    ss = BlockingSlotSupplier()

    tuner = WorkerTuner.create_composite(
        workflow_supplier=ss,
        activity_supplier=ss,
        local_activity_supplier=ss,
        nexus_supplier=ss,
    )
    async with new_worker(
        client,
        SimpleWorkflow,
        activities=[say_hello],
        tuner=tuner,
    ) as _w:
        await asyncio.sleep(1)


@activity.defn
async def heartbeating_activity(beats: int) -> None:
    for i in range(beats):
        activity.heartbeat(i)
        await asyncio.sleep(0)


@workflow.defn
class HeartbeatingFanOutWorkflow:
    @workflow.run
    async def run(self, total: int, beats: int, window: int) -> None:
        in_flight = asyncio.Semaphore(window)

        async def run_one() -> None:
            async with in_flight:
                await workflow.execute_activity(
                    heartbeating_activity,
                    beats,
                    start_to_close_timeout=timedelta(minutes=1),
                    heartbeat_timeout=timedelta(seconds=30),
                )

        await asyncio.gather(*(run_one() for _ in range(total)))


async def test_custom_slot_supplier_with_heartbeating_activities(client: Client):
    """Regression test for the GIL <-> core-mutex deadlock (#1642).

    Any custom slot supplier plus heartbeating activities used to wedge the
    worker permanently: the heartbeat FFI held the GIL while blocking on
    core's outstanding-activity lock, while an activity task start invoked
    mark_slot_used (which acquires the GIL) under that same lock. The
    supplier below is deliberately trivial - the deadlock was in the calling
    convention, not in what the callbacks do.

    NOTE: on regression this test HANGS rather than fails - the deadlock
    freezes the event loop, so no in-process timeout (including the
    wait_for below) can fire, and only a CI-level job timeout kills it.
    """

    class CappedSlotSupplier(CustomSlotSupplier):
        def __init__(self, max_slots: int) -> None:
            self.max_slots = max_slots
            self.used = 0

        async def reserve_slot(self, ctx: SlotReserveContext) -> SlotPermit:
            while True:
                permit = self.try_reserve_slot(ctx)
                if permit is not None:
                    return permit
                await asyncio.sleep(0.005)

        def try_reserve_slot(self, ctx: SlotReserveContext) -> SlotPermit | None:
            # Called with the GIL held, so no extra lock is needed
            if self.used >= self.max_slots:
                return None
            self.used += 1
            return SlotPermit()

        def mark_slot_used(self, ctx: SlotMarkUsedContext) -> None:
            return None

        def release_slot(self, ctx: SlotReleaseContext) -> None:
            self.used = max(0, self.used - 1)

    fixed = FixedSizeSlotSupplier(100)
    tuner = WorkerTuner.create_composite(
        workflow_supplier=fixed,
        # A small cap keeps activity starts (and thus mark_slot_used calls)
        # churning against the heartbeat FFI
        activity_supplier=CappedSlotSupplier(8),
        local_activity_supplier=fixed,
        nexus_supplier=fixed,
    )
    async with new_worker(
        client,
        HeartbeatingFanOutWorkflow,
        activities=[heartbeating_activity],
        tuner=tuner,
    ) as w:
        wf1 = await client.start_workflow(
            HeartbeatingFanOutWorkflow.run,
            args=[600, 50, 150],
            id=f"heartbeating-slot-supplier-{uuid.uuid4()}",
            task_queue=w.task_queue,
        )
        await asyncio.wait_for(wf1.result(), timeout=120)


@workflow.defn(
    name="DeploymentVersioningWorkflow",
    versioning_behavior=VersioningBehavior.AUTO_UPGRADE,
)
class DeploymentVersioningWorkflowV1AutoUpgrade:
    def __init__(self) -> None:
        self.finish = False

    @workflow.run
    async def run(self):
        await workflow.wait_condition(lambda: self.finish)
        return "version-v1"

    @workflow.signal
    def do_finish(self):
        self.finish = True

    @workflow.query
    def state(self):
        return "v1"


@workflow.defn(
    name="DeploymentVersioningWorkflow", versioning_behavior=VersioningBehavior.PINNED
)
class DeploymentVersioningWorkflowV2Pinned:
    def __init__(self) -> None:
        self.finish = False

    @workflow.run
    async def run(self):
        await workflow.wait_condition(lambda: self.finish)
        depver = workflow.info().get_current_deployment_version()
        assert depver
        assert depver.build_id == "2.0"
        # Just ensuring the rust object was converted properly and this method still works
        workflow.logger.debug(f"Dep string: {depver.to_canonical_string()}")
        return "version-v2"

    @workflow.signal
    def do_finish(self):
        self.finish = True

    @workflow.query
    def state(self):
        return "v2"


@workflow.defn(
    name="DeploymentVersioningWorkflow",
    versioning_behavior=VersioningBehavior.AUTO_UPGRADE,
)
class DeploymentVersioningWorkflowV3AutoUpgrade:
    def __init__(self) -> None:
        self.finish = False

    @workflow.run
    async def run(self):
        await workflow.wait_condition(lambda: self.finish)
        return "version-v3"

    @workflow.signal
    def do_finish(self):
        self.finish = True

    @workflow.query
    def state(self):
        return "v3"


async def test_worker_with_worker_deployment_config(
    client: Client, env: WorkflowEnvironment
):
    if env.supports_time_skipping_v1:
        pytest.skip("Test Server doesn't support worker deployments")

    deployment_name = f"deployment-{uuid.uuid4()}"
    workflow_id_prefix = f"basic-versioning-{uuid.uuid4()}"
    worker_v1 = WorkerDeploymentVersion(deployment_name=deployment_name, build_id="1.0")
    worker_v2 = WorkerDeploymentVersion(deployment_name=deployment_name, build_id="2.0")
    worker_v3 = WorkerDeploymentVersion(deployment_name=deployment_name, build_id="3.0")
    async with (
        new_worker(
            client,
            DeploymentVersioningWorkflowV1AutoUpgrade,
            deployment_config=WorkerDeploymentConfig(
                version=worker_v1,
                use_worker_versioning=True,
            ),
        ) as w1,
        new_worker(
            client,
            DeploymentVersioningWorkflowV2Pinned,
            deployment_config=WorkerDeploymentConfig(
                version=worker_v2,
                use_worker_versioning=True,
            ),
            task_queue=w1.task_queue,
        ),
        new_worker(
            client,
            DeploymentVersioningWorkflowV3AutoUpgrade,
            deployment_config=WorkerDeploymentConfig(
                version=worker_v3,
                use_worker_versioning=True,
            ),
            task_queue=w1.task_queue,
        ),
    ):
        describe_resp = await wait_until_worker_deployment_visible(
            client,
            worker_v1,
        )
        await set_current_deployment_version(
            client, describe_resp.conflict_token, worker_v1
        )
        await wait_for_worker_deployment_routing_config_propagation(
            client, deployment_name, worker_v1.build_id
        )

        # Start workflow 1 which will use the 1.0 worker on auto-upgrade
        wf1 = await client.start_workflow(
            DeploymentVersioningWorkflowV1AutoUpgrade.run,
            id=f"{workflow_id_prefix}-v1",
            task_queue=w1.task_queue,
        )
        assert "v1" == await wf1.query("state")

        describe_resp2 = await wait_until_worker_deployment_visible(client, worker_v2)
        await set_current_deployment_version(
            client, describe_resp2.conflict_token, worker_v2
        )
        await wait_for_worker_deployment_routing_config_propagation(
            client, deployment_name, worker_v2.build_id
        )

        wf2 = await client.start_workflow(
            DeploymentVersioningWorkflowV2Pinned.run,
            id=f"{workflow_id_prefix}-v2",
            task_queue=w1.task_queue,
        )
        assert "v2" == await wf2.query("state")

        describe_resp3 = await wait_until_worker_deployment_visible(client, worker_v3)
        await set_current_deployment_version(
            client, describe_resp3.conflict_token, worker_v3
        )
        await wait_for_worker_deployment_routing_config_propagation(
            client, deployment_name, worker_v3.build_id
        )

        wf3 = await client.start_workflow(
            DeploymentVersioningWorkflowV3AutoUpgrade.run,
            id=f"{workflow_id_prefix}-v3",
            task_queue=w1.task_queue,
        )
        assert "v3" == await wf3.query("state")

        # Signal all workflows to finish
        await wf1.signal(DeploymentVersioningWorkflowV1AutoUpgrade.do_finish)
        await wf2.signal(DeploymentVersioningWorkflowV2Pinned.do_finish)
        await wf3.signal(DeploymentVersioningWorkflowV3AutoUpgrade.do_finish)

        res1 = await wf1.result()
        res2 = await wf2.result()
        res3 = await wf3.result()

        assert res1 == "version-v3"
        assert res2 == "version-v2"
        assert res3 == "version-v3"


async def test_worker_deployment_ramp(client: Client, env: WorkflowEnvironment):
    if env.supports_time_skipping_v1:
        pytest.skip("Test Server doesn't support worker deployments")

    deployment_name = f"deployment-ramping-{uuid.uuid4()}"
    v1 = WorkerDeploymentVersion(deployment_name=deployment_name, build_id="1.0")
    v2 = WorkerDeploymentVersion(deployment_name=deployment_name, build_id="2.0")
    async with (
        new_worker(
            client,
            DeploymentVersioningWorkflowV1AutoUpgrade,
            deployment_config=WorkerDeploymentConfig(
                version=v1, use_worker_versioning=True
            ),
        ) as w1,
        new_worker(
            client,
            DeploymentVersioningWorkflowV2Pinned,
            deployment_config=WorkerDeploymentConfig(
                version=v2, use_worker_versioning=True
            ),
            task_queue=w1.task_queue,
        ),
    ):
        await wait_until_worker_deployment_visible(client, v1)
        describe_resp = await wait_until_worker_deployment_visible(client, v2)

        # Set current version to v1 and ramp v2 to 100%
        conflict_token = (
            await set_current_deployment_version(
                client, describe_resp.conflict_token, v1
            )
        ).conflict_token
        await wait_for_worker_deployment_routing_config_propagation(
            client, deployment_name, v1.build_id
        )
        conflict_token = (
            await set_ramping_version(client, conflict_token, v2, 100)
        ).conflict_token
        await wait_for_worker_deployment_routing_config_propagation(
            client, deployment_name, v1.build_id, v2.build_id, 100
        )

        # Run workflows and verify they run on v2
        for i in range(3):
            wf = await client.start_workflow(
                DeploymentVersioningWorkflowV2Pinned.run,
                id=f"versioning-ramp-100-{i}-{uuid.uuid4()}",
                task_queue=w1.task_queue,
            )
            await wf.signal(DeploymentVersioningWorkflowV2Pinned.do_finish)
            res = await wf.result()
            assert res == "version-v2"

        # Set ramp to 0, expecting workflows to run on v1
        conflict_token = (
            await set_ramping_version(client, conflict_token, v2, 0)
        ).conflict_token
        await wait_for_worker_deployment_routing_config_propagation(
            client, deployment_name, v1.build_id, v2.build_id, 0
        )
        for i in range(3):
            wfa = await client.start_workflow(
                DeploymentVersioningWorkflowV1AutoUpgrade.run,
                id=f"versioning-ramp-0-{i}-{uuid.uuid4()}",
                task_queue=w1.task_queue,
            )
            await wfa.signal(DeploymentVersioningWorkflowV1AutoUpgrade.do_finish)
            res = await wfa.result()
            assert res == "version-v1"

        # Set ramp to 50 and eventually verify workflows run on both versions
        await set_ramping_version(client, conflict_token, v2, 50)
        await wait_for_worker_deployment_routing_config_propagation(
            client, deployment_name, v1.build_id, v2.build_id, 50
        )
        seen_results = set()

        async def run_and_record():
            wf = await client.start_workflow(
                DeploymentVersioningWorkflowV1AutoUpgrade.run,
                id=f"versioning-ramp-50-{uuid.uuid4()}",
                task_queue=w1.task_queue,
            )
            await wf.signal(DeploymentVersioningWorkflowV1AutoUpgrade.do_finish)
            return await wf.result()

        async def check_results():
            res = await run_and_record()
            seen_results.add(res)
            assert "version-v1" in seen_results and "version-v2" in seen_results

        await assert_eventually(check_results)


@workflow.defn(dynamic=True, versioning_behavior=VersioningBehavior.PINNED)
class DynamicWorkflowVersioningOnDefn:
    @workflow.run
    async def run(self, _args: Sequence[RawValue]) -> str:
        return "dynamic"


@workflow.defn(dynamic=True, versioning_behavior=VersioningBehavior.PINNED)
class DynamicWorkflowVersioningOnConfigMethod:
    @workflow.dynamic_config
    def dynamic_config(self) -> DynamicWorkflowConfig:
        return DynamicWorkflowConfig(
            versioning_behavior=VersioningBehavior.AUTO_UPGRADE
        )

    @workflow.run
    async def run(self, _args: Sequence[RawValue]) -> str:
        return "dynamic"


async def _test_worker_deployment_dynamic_workflow(
    client: Client,
    env: WorkflowEnvironment,
    workflow_class: type[Any],
    expected_versioning_behavior: temporalio.api.enums.v1.VersioningBehavior.ValueType,
):
    if env.supports_time_skipping_v1:
        pytest.skip("Test Server doesn't support worker deployments")

    deployment_name = f"deployment-dynamic-{uuid.uuid4()}"
    worker_v1 = WorkerDeploymentVersion(deployment_name=deployment_name, build_id="1.0")

    async with new_worker(
        client,
        workflow_class,
        deployment_config=WorkerDeploymentConfig(
            version=worker_v1,
            use_worker_versioning=True,
        ),
    ) as w:
        describe_resp = await wait_until_worker_deployment_visible(
            client,
            worker_v1,
        )
        await set_current_deployment_version(
            client, describe_resp.conflict_token, worker_v1
        )
        await wait_for_worker_deployment_routing_config_propagation(
            client, deployment_name, worker_v1.build_id
        )

        wf = await client.start_workflow(
            "cooldynamicworkflow",
            id=f"dynamic-workflow-versioning-{uuid.uuid4()}",
            task_queue=w.task_queue,
        )
        result = await wf.result()
        assert result == "dynamic"

        history = await wf.fetch_history()
        assert any(
            event.HasField("workflow_task_completed_event_attributes")
            and event.workflow_task_completed_event_attributes.versioning_behavior
            == expected_versioning_behavior
            for event in history.events
        )


async def test_worker_deployment_dynamic_workflow_with_pinned_versioning(
    client: Client, env: WorkflowEnvironment
):
    await _test_worker_deployment_dynamic_workflow(
        client,
        env,
        DynamicWorkflowVersioningOnDefn,
        temporalio.api.enums.v1.VersioningBehavior.VERSIONING_BEHAVIOR_PINNED,
    )


async def test_worker_deployment_dynamic_workflow_with_auto_upgrade_versioning(
    client: Client, env: WorkflowEnvironment
):
    await _test_worker_deployment_dynamic_workflow(
        client,
        env,
        DynamicWorkflowVersioningOnConfigMethod,
        temporalio.api.enums.v1.VersioningBehavior.VERSIONING_BEHAVIOR_AUTO_UPGRADE,
    )


@workflow.defn
class NoVersioningAnnotationWorkflow:
    @workflow.run
    async def run(self) -> str:
        return "whee"


@workflow.defn(dynamic=True)
class NoVersioningAnnotationDynamicWorkflow:
    @workflow.run
    async def run(self, _args: Sequence[RawValue]) -> str:
        return "whee"


async def test_workflows_must_have_versioning_behavior_when_feature_turned_on(
    client: Client,
):
    with pytest.raises(ValueError) as exc_info:
        Worker(
            client,
            task_queue=f"task-queue-{uuid.uuid4()}",
            workflows=[NoVersioningAnnotationWorkflow],
            deployment_config=WorkerDeploymentConfig(
                version=WorkerDeploymentVersion(
                    deployment_name="whatever", build_id="1.0"
                ),
                use_worker_versioning=True,
            ),
        )

    assert "must specify a versioning behavior" in str(exc_info.value)

    with pytest.raises(ValueError) as exc_info:
        Worker(
            client,
            task_queue=f"task-queue-{uuid.uuid4()}",
            workflows=[NoVersioningAnnotationDynamicWorkflow],
            deployment_config=WorkerDeploymentConfig(
                version=WorkerDeploymentVersion(
                    deployment_name="whatever", build_id="1.0"
                ),
                use_worker_versioning=True,
            ),
        )

    assert "must specify a versioning behavior" in str(exc_info.value)


async def test_workflows_can_use_default_versioning_behavior(
    client: Client, env: WorkflowEnvironment
):
    if env.supports_time_skipping_v1:
        pytest.skip("Test Server doesn't support worker versioning")

    deployment_name = f"deployment-default-versioning-{uuid.uuid4()}"
    worker_v1 = WorkerDeploymentVersion(deployment_name=deployment_name, build_id="1.0")

    async with new_worker(
        client,
        NoVersioningAnnotationWorkflow,
        deployment_config=WorkerDeploymentConfig(
            version=worker_v1,
            use_worker_versioning=True,
            default_versioning_behavior=VersioningBehavior.PINNED,
        ),
    ) as w:
        describe_resp = await wait_until_worker_deployment_visible(
            client,
            worker_v1,
        )
        await set_current_deployment_version(
            client, describe_resp.conflict_token, worker_v1
        )
        await wait_for_worker_deployment_routing_config_propagation(
            client, deployment_name, worker_v1.build_id
        )

        wf = await client.start_workflow(
            NoVersioningAnnotationWorkflow.run,
            id=f"default-versioning-behavior-{uuid.uuid4()}",
            task_queue=w.task_queue,
        )
        await wf.result()

        history = await wf.fetch_history()
        assert any(
            event.HasField("workflow_task_completed_event_attributes")
            and event.workflow_task_completed_event_attributes.versioning_behavior
            == temporalio.api.enums.v1.VersioningBehavior.VERSIONING_BEHAVIOR_PINNED
            for event in history.events
        )


async def test_worker_deployment_config_without_versioning(
    client: Client, env: WorkflowEnvironment
):
    if env.supports_time_skipping_v1:
        pytest.skip("Test Server doesn't support worker deployments")

    build_id = "my-custom-build-id-1.0"
    deployment_name = f"deployment-no-versioning-{uuid.uuid4()}"

    async with new_worker(
        client,
        NoVersioningAnnotationWorkflow,
        deployment_config=WorkerDeploymentConfig(
            version=WorkerDeploymentVersion(
                deployment_name=deployment_name, build_id=build_id
            ),
            use_worker_versioning=False,
        ),
    ) as worker:
        handle = await client.start_workflow(
            NoVersioningAnnotationWorkflow.run,
            id=f"no-versioning-build-id-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        result = await handle.result()
        assert result == "whee"

        history = await handle.fetch_history()
        assert any(
            event.workflow_task_completed_event_attributes
            and event.workflow_task_completed_event_attributes.worker_version
            and event.workflow_task_completed_event_attributes.worker_version.build_id
            == build_id
            for event in history.events
        ), "Expected build ID to appear in workflow history"


async def test_deployment_config_rejects_versioning_behavior_without_versioning(
    client: Client,
):
    with pytest.raises(
        ValueError, match="default_versioning_behavior must be UNSPECIFIED"
    ):
        Worker(
            client,
            task_queue=f"task-queue-{uuid.uuid4()}",
            workflows=[NoVersioningAnnotationWorkflow],
            deployment_config=WorkerDeploymentConfig(
                version=WorkerDeploymentVersion(
                    deployment_name="whatever", build_id="1.0"
                ),
                use_worker_versioning=False,
                default_versioning_behavior=VersioningBehavior.AUTO_UPGRADE,
            ),
        )


async def test_workflows_can_use_versioning_override(
    client: Client, env: WorkflowEnvironment
):
    if env.supports_time_skipping_v1:
        pytest.skip("Test Server doesn't support worker versioning")

    deployment_name = f"deployment-versioning-override-{uuid.uuid4()}"
    worker_v1 = WorkerDeploymentVersion(deployment_name=deployment_name, build_id="1.0")

    async with new_worker(
        client,
        DeploymentVersioningWorkflowV1AutoUpgrade,
        deployment_config=WorkerDeploymentConfig(
            version=worker_v1,
            use_worker_versioning=True,
        ),
    ) as w:
        describe_resp = await wait_until_worker_deployment_visible(
            client,
            worker_v1,
        )
        await set_current_deployment_version(
            client, describe_resp.conflict_token, worker_v1
        )
        await wait_for_worker_deployment_routing_config_propagation(
            client, deployment_name, worker_v1.build_id
        )

        handle = await client.start_workflow(
            DeploymentVersioningWorkflowV1AutoUpgrade.run,
            id=f"override-versioning-behavior-{uuid.uuid4()}",
            task_queue=w.task_queue,
            versioning_override=PinnedVersioningOverride(worker_v1),
        )

        await handle.signal(DeploymentVersioningWorkflowV1AutoUpgrade.do_finish)
        await handle.result()

        history = await handle.fetch_history()
        assert any(
            event.HasField("workflow_execution_started_event_attributes")
            and (
                event.workflow_execution_started_event_attributes.versioning_override.behavior
                == temporalio.api.enums.v1.VersioningBehavior.VERSIONING_BEHAVIOR_PINNED
                or event.workflow_execution_started_event_attributes.versioning_override.HasField(
                    "pinned"
                )
            )
            for event in history.events
        )


@workflow.defn(versioning_behavior=VersioningBehavior.PINNED)
class ChildVersioningOverrideParent:
    def __init__(self) -> None:
        self.start_child = False

    @workflow.run
    async def run(
        self,
        child_id: str,
        override_kind: str,
        target_version: WorkerDeploymentVersion,
        use_execute: bool,
    ) -> tuple[str, str]:
        await workflow.wait_condition(lambda: self.start_child)
        override: temporalio.common.VersioningOverride
        if override_kind == "pinned":
            override = PinnedVersioningOverride(target_version)
        elif override_kind == "auto_upgrade":
            override = temporalio.common.AutoUpgradeVersioningOverride()
        else:
            override = temporalio.common.OneTimeVersioningOverride(target_version)
        if use_execute:
            result = await workflow.execute_child_workflow(
                ChildVersioningOverrideWorkflow.run,
                id=child_id,
                versioning_override=override,
            )
        else:
            child = await workflow.start_child_workflow(
                ChildVersioningOverrideWorkflow.run,
                id=child_id,
                versioning_override=override,
            )
            result = await child
        version = workflow.info().get_current_deployment_version()
        assert version
        return version.build_id, result

    @workflow.signal
    def launch_child(self) -> None:
        self.start_child = True


@workflow.defn
class ChildVersioningOverrideWorkflow:
    def __init__(self) -> None:
        self.finish = False

    @workflow.run
    async def run(self) -> str:
        version = workflow.info().get_current_deployment_version()
        assert version
        # Memo records the first task without issuing a query that could trigger routing.
        workflow.upsert_memo({"initial_build_id": version.build_id})
        await workflow.wait_condition(lambda: self.finish)
        version = workflow.info().get_current_deployment_version()
        assert version
        return version.build_id

    @workflow.signal
    def do_finish(self) -> None:
        self.finish = True


@pytest.mark.parametrize("use_execute", [False, True], ids=["start", "execute"])
@pytest.mark.parametrize(
    "override_kind, child_behavior, expected_final_build_id",
    [
        ("pinned", VersioningBehavior.AUTO_UPGRADE, "2.0"),
        ("auto_upgrade", VersioningBehavior.PINNED, "2.0"),
        ("one_time", VersioningBehavior.AUTO_UPGRADE, "1.0"),
        ("one_time", VersioningBehavior.PINNED, "2.0"),
    ],
    ids=["pinned", "auto-upgrade", "one-time-auto-upgrade", "one-time-pinned"],
)
async def test_child_workflows_can_use_versioning_override(
    client: Client,
    env: WorkflowEnvironment,
    use_execute: bool,
    override_kind: str,
    child_behavior: VersioningBehavior,
    expected_final_build_id: str,
):
    if env.supports_time_skipping:
        pytest.skip("Test Server doesn't support worker deployments")

    deployment_name = f"child-versioning-override-{uuid.uuid4()}"
    v1 = WorkerDeploymentVersion(deployment_name=deployment_name, build_id="1.0")
    v2 = WorkerDeploymentVersion(deployment_name=deployment_name, build_id="2.0")
    async with (
        new_worker(
            client,
            ChildVersioningOverrideParent,
            ChildVersioningOverrideWorkflow,
            deployment_config=WorkerDeploymentConfig(
                version=v1,
                use_worker_versioning=True,
                default_versioning_behavior=child_behavior,
            ),
        ) as w1,
        new_worker(
            client,
            ChildVersioningOverrideParent,
            ChildVersioningOverrideWorkflow,
            task_queue=w1.task_queue,
            deployment_config=WorkerDeploymentConfig(
                version=v2,
                use_worker_versioning=True,
                default_versioning_behavior=child_behavior,
            ),
        ),
    ):
        await wait_until_worker_deployment_visible(client, v1)
        describe_resp = await wait_until_worker_deployment_visible(client, v2)
        current_version = v2 if override_kind == "auto_upgrade" else v1
        await set_current_deployment_version(
            client, describe_resp.conflict_token, current_version
        )
        await wait_for_worker_deployment_routing_config_propagation(
            client, deployment_name, current_version.build_id
        )

        child_id = f"child-versioning-override-{uuid.uuid4()}"
        parent = await client.start_workflow(
            ChildVersioningOverrideParent.run,
            args=[child_id, override_kind, v2, use_execute],
            id=f"parent-{child_id}",
            task_queue=w1.task_queue,
            versioning_override=PinnedVersioningOverride(v1),
        )
        await wait_for_workflow_running_on_version(parent, v1.build_id)
        await parent.signal(ChildVersioningOverrideParent.launch_child)
        child = client.get_workflow_handle(child_id)

        async def check_initial_version() -> None:
            try:
                desc = await child.describe()
            except RPCError as err:
                if err.status != temporalio.service.RPCStatusCode.NOT_FOUND:
                    raise
                assert False, "Child has not started yet"
            assert await desc.memo_value("initial_build_id", None) == v2.build_id

        await assert_eventually(check_initial_version)
        await child.signal(ChildVersioningOverrideWorkflow.do_finish)
        assert await parent.result() == (v1.build_id, expected_final_build_id)
        assert await child.result() == expected_final_build_id


async def test_can_run_autoscaling_polling_worker(
    client: Client, env: WorkflowEnvironment
):
    # Create new runtime with Prom server
    prom_addr = f"127.0.0.1:{find_free_port()}"
    runtime = Runtime(
        telemetry=TelemetryConfig(
            metrics=PrometheusConfig(bind_address=prom_addr),
        )
    )
    client = await env.connect_client(
        runtime=runtime,
    )

    async with new_worker(
        client,
        WaitOnSignalWorkflow,
        activities=[say_hello],
        workflow_task_poller_behavior=PollerBehaviorAutoscaling(initial=2),
        activity_task_poller_behavior=PollerBehaviorAutoscaling(initial=2),
    ) as w:
        # Give pollers a beat to start
        await asyncio.sleep(0.3)

        with urlopen(url=f"http://{prom_addr}/metrics") as f:
            prom_str: str = f.read().decode("utf-8")
        prom_lines = prom_str.splitlines()
        matches = [line for line in prom_lines if "temporal_num_pollers" in line]
        activity_pollers = [l for l in matches if "activity_task" in l]
        assert len(activity_pollers) == 1
        assert activity_pollers[0].endswith("2")
        workflow_pollers = [
            l for l in matches if "workflow_task" in l and w.task_queue in l
        ]
        assert len(workflow_pollers) == 2
        # There's sticky & non-sticky pollers, and they may have a count of 1 or 2 depending on
        # initialization timing.
        assert workflow_pollers[0].endswith("2") or workflow_pollers[0].endswith("1")
        assert workflow_pollers[1].endswith("2") or workflow_pollers[1].endswith("1")

        async def do_workflow():
            wf = await client.start_workflow(
                WaitOnSignalWorkflow.run,
                id=f"resource-based-{uuid.uuid4()}",
                task_queue=w.task_queue,
            )
            await wf.signal(WaitOnSignalWorkflow.my_signal, "finish")
            await wf.result()

        await asyncio.gather(*[do_workflow() for _ in range(20)])


async def wait_until_worker_deployment_visible(
    client: Client, version: WorkerDeploymentVersion
) -> DescribeWorkerDeploymentResponse:
    async def mk_call() -> DescribeWorkerDeploymentResponse:
        try:
            res = await client.workflow_service.describe_worker_deployment(
                DescribeWorkerDeploymentRequest(
                    namespace=client.namespace,
                    deployment_name=version.deployment_name,
                ),
                retry=True,
            )
        except RPCError:
            # Expected
            assert False
        assert any(
            vs.version == version.to_canonical_string()
            for vs in res.worker_deployment_info.version_summaries
        )
        return res

    return await assert_eventually(mk_call)


async def set_current_deployment_version(
    client: Client, conflict_token: bytes, version: WorkerDeploymentVersion
) -> SetWorkerDeploymentCurrentVersionResponse:
    return await client.workflow_service.set_worker_deployment_current_version(
        SetWorkerDeploymentCurrentVersionRequest(
            namespace=client.namespace,
            deployment_name=version.deployment_name,
            version=version.to_canonical_string(),
            conflict_token=conflict_token,
        ),
        retry=True,
    )


async def set_ramping_version(
    client: Client,
    conflict_token: bytes,
    version: WorkerDeploymentVersion,
    percentage: float,
) -> SetWorkerDeploymentRampingVersionResponse:
    response = await client.workflow_service.set_worker_deployment_ramping_version(
        SetWorkerDeploymentRampingVersionRequest(
            namespace=client.namespace,
            deployment_name=version.deployment_name,
            version=version.to_canonical_string(),
            conflict_token=conflict_token,
            percentage=percentage,
        ),
        retry=True,
    )
    return response


async def wait_for_worker_deployment_routing_config_propagation(
    client: Client,
    deployment_name: str,
    expected_current_build_id: str,
    expected_ramping_build_id: str = "",
    expected_ramping_percentage: float | None = None,
) -> None:
    """Wait for routing config to be propagated to all task queues."""

    async def check() -> None:
        resp = await client.workflow_service.describe_worker_deployment(
            DescribeWorkerDeploymentRequest(
                namespace=client.namespace,
                deployment_name=deployment_name,
            ),
            retry=True,
        )
        routing_config = resp.worker_deployment_info.routing_config
        assert (
            routing_config.current_deployment_version.build_id
            == expected_current_build_id
        )
        assert (
            routing_config.ramping_deployment_version.build_id
            == expected_ramping_build_id
        )
        if expected_ramping_percentage is not None:
            assert (
                routing_config.ramping_version_percentage == expected_ramping_percentage
            )
        # The set calls can return before the task queues get the new routing. A server that
        # doesn't report this state leaves it unspecified.
        assert (
            resp.worker_deployment_info.routing_config_update_state
            != temporalio.api.enums.v1.RoutingConfigUpdateState.ROUTING_CONFIG_UPDATE_STATE_IN_PROGRESS
        )

    await assert_eventually(check)


async def create_no_cache_worker(
    client: Client,
    on_fatal_error: Callable[[BaseException], Awaitable[None]] | None = None,
) -> Worker:
    # The tests that use this worker stop it right after it starts.
    task_queue = f"task-queue-{uuid.uuid4()}"
    await load_task_queue(client, task_queue)
    return Worker(
        client,
        task_queue=task_queue,
        activities=[never_run_activity],
        workflows=[NeverRunWorkflow],
        nexus_service_handlers=[NeverRunService()],
        on_fatal_error=on_fatal_error,
        # A sticky queue gets a random name that the test cannot load before the worker
        # polls it. The server can then keep a late sticky poll open for about a minute.
        # These workers never run a workflow, so they do not need a cache.
        max_cached_workflows=0,
    )


class WorkerFailureInjector:
    def __init__(self, worker: Worker) -> None:
        self.workflow = PollFailureInjector(worker, "poll_workflow_activation")
        self.activity = PollFailureInjector(worker, "poll_activity_task")

    def __enter__(self) -> WorkerFailureInjector:
        return self

    def __exit__(self, *args: Any, **kwargs: Any) -> None:
        self.workflow.shutdown()
        self.activity.shutdown()


class PollFailureInjector:
    def __init__(self, worker: Worker, attr: str) -> None:
        self.worker = worker
        self.attr = attr
        self.poll_fail_queue: asyncio.Queue[Exception] = asyncio.Queue()
        self.orig_poll_call = getattr(worker._bridge_worker, attr)
        setattr(worker._bridge_worker, attr, self.patched_poll_call)
        self.next_poll_task: asyncio.Task | None = None
        self.next_exception_task: asyncio.Task | None = None

    async def patched_poll_call(self) -> Any:
        if not self.next_poll_task:
            self.next_poll_task = asyncio.create_task(self.orig_poll_call())
        if not self.next_exception_task:
            self.next_exception_task = asyncio.create_task(self.poll_fail_queue.get())

        await asyncio.wait(
            [self.next_poll_task, self.next_exception_task],
            return_when=asyncio.FIRST_COMPLETED,
        )

        # If activation came, return that and leave queue for next poll
        if self.next_poll_task.done():
            ret = self.next_poll_task.result()
            self.next_poll_task = None
            return ret

        # Raise the error
        exc = self.next_exception_task.result()
        self.next_exception_task = None
        raise exc

    def shutdown(self) -> None:
        if self.next_poll_task:
            self.next_poll_task.cancel()
        if self.next_exception_task:
            self.next_exception_task.cancel()
        setattr(self.worker._bridge_worker, self.attr, self.orig_poll_call)


class TestForkCreateWorker(_TestFork):
    async def coro(self):
        self._worker = Worker(  # type:ignore[reportUninitializedInstanceVariable]
            self._client,
            task_queue=f"task-queue-{uuid.uuid4()}",
            activities=[never_run_activity],
            workflows=[],
            nexus_service_handlers=[],
        )

    def test_fork_create_worker(
        self, client: Client, mp_fork_ctx: multiprocessing.context.BaseContext | None
    ):
        self._expected = _ForkTestResult.assertion_error(
            "Cannot create worker across forks"
        )
        self._client = client  # type:ignore[reportUninitializedInstanceVariable]
        self.run(mp_fork_ctx)


class TestForkUseWorker(_TestFork):
    async def coro(self):
        await self._pre_fork_worker.run()

    def test_fork_use_worker(
        self, client: Client, mp_fork_ctx: multiprocessing.context.BaseContext | None
    ):
        self._expected = _ForkTestResult.assertion_error(
            "Cannot use worker across forks"
        )
        self._pre_fork_worker = Worker(  # type:ignore[reportUninitializedInstanceVariable]
            client,
            task_queue=f"task-queue-{uuid.uuid4()}",
            activities=[never_run_activity],
            workflows=[],
            nexus_service_handlers=[],
        )
        self.run(mp_fork_ctx)


async def test_activity_client_updates_when_worker_client_changes(
    client: Client, env: WorkflowEnvironment
):
    """Test that activities get the updated client when worker.client is changed."""
    # Create a second client (simulating a new client after cert rotation)
    # Must use the same runtime
    client2 = await env.connect_client(
        data_converter=client.data_converter,
    )

    captured_clients: list[Client] = []

    @activity.defn
    async def capture_client_activity() -> None:
        captured_clients.append(activity.client())

    # Create worker with activities
    worker = Worker(
        client,
        task_queue=f"task-queue-{uuid.uuid4()}",
        activities=[capture_client_activity],
        workflows=[TestClientUpdateWorkflow],
    )

    async with worker:
        # Execute activity with original client
        await client.execute_workflow(
            TestClientUpdateWorkflow.run,
            id=f"wf-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )

        # Update worker's client
        worker.client = client2

        # Execute activity again - should get the new client
        await client2.execute_workflow(
            TestClientUpdateWorkflow.run,
            id=f"wf-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )

    # Should have captured both clients
    assert len(captured_clients) == 2
    assert captured_clients[0] is client
    assert captured_clients[1] is client2  # This will fail before the fix


@workflow.defn(
    name="ContinueAsNewWithVersionUpgrade",
    versioning_behavior=VersioningBehavior.PINNED,
)
class ContinueAsNewWithVersionUpgradeV1:
    @workflow.run
    async def run(self, attempt: int) -> str:
        if attempt > 0:
            return "v1.0"

        # Loop waiting for CAN suggestion with version changed
        while True:
            # Trigger a WFT when timer expires, thereby refreshing the continue-as-new-suggested flag
            await asyncio.sleep(0.01)
            info = workflow.info()
            if info.is_target_worker_deployment_version_changed():
                workflow.continue_as_new(
                    arg=attempt + 1,
                    initial_versioning_behavior=workflow.ContinueAsNewVersioningBehavior.AUTO_UPGRADE,
                )


@workflow.defn(
    name="ContinueAsNewWithVersionUpgrade",
    versioning_behavior=VersioningBehavior.PINNED,
)
class ContinueAsNewWithVersionUpgradeV2:
    @workflow.run
    async def run(self, attempt: int) -> str:  # type:ignore[reportUnusedParameter]
        return "v2.0"


@workflow.defn(
    name="ContinueAsNewWithRampingVersion",
    versioning_behavior=VersioningBehavior.PINNED,
)
class ContinueAsNewWithRampingVersionV1:
    def __init__(self) -> None:
        self._should_continue_as_new = False

    @workflow.run
    async def run(self, attempt: int) -> str:
        if attempt > 0:
            return "v1.0"

        await workflow.wait_condition(lambda: self._should_continue_as_new)
        workflow.continue_as_new(
            arg=attempt + 1,
            initial_versioning_behavior=workflow.ContinueAsNewVersioningBehavior.USE_RAMPING_VERSION,
        )

    @workflow.signal
    def do_continue_as_new(self) -> None:
        self._should_continue_as_new = True


@workflow.defn(
    name="ContinueAsNewWithRampingVersion",
    versioning_behavior=VersioningBehavior.PINNED,
)
class ContinueAsNewWithRampingVersionV2:
    @workflow.run
    async def run(self, attempt: int) -> str:  # type:ignore[reportUnusedParameter]
        return "v2.0"


async def wait_for_workflow_running_on_version(
    handle: WorkflowHandle[Any, Any], expected_build_id: str
) -> None:
    """Wait until workflow is RUNNING with expected build ID."""

    async def check() -> bool:
        desc = await handle.describe()
        if (
            desc.status
            != temporalio.api.enums.v1.WorkflowExecutionStatus.WORKFLOW_EXECUTION_STATUS_RUNNING
        ):
            return False
        versioning_info = desc.raw_description.workflow_execution_info.versioning_info
        if not versioning_info.HasField("deployment_version"):
            return False
        return versioning_info.deployment_version.build_id == expected_build_id

    await assert_eventually(check)


async def test_continue_as_new_with_version_upgrade(
    client: Client, env: WorkflowEnvironment
):
    if env.supports_time_skipping_v1:
        pytest.skip("Test Server doesn't support worker deployments")

    deployment_name = f"deployment-can-upgrade-{uuid.uuid4()}"
    v1 = WorkerDeploymentVersion(deployment_name=deployment_name, build_id="1.0")
    v2 = WorkerDeploymentVersion(deployment_name=deployment_name, build_id="2.0")

    async with (
        new_worker(
            client,
            ContinueAsNewWithVersionUpgradeV1,
            deployment_config=WorkerDeploymentConfig(
                version=v1,
                use_worker_versioning=True,
            ),
        ) as w1,
        new_worker(
            client,
            ContinueAsNewWithVersionUpgradeV2,
            deployment_config=WorkerDeploymentConfig(
                version=v2,
                use_worker_versioning=True,
            ),
            task_queue=w1.task_queue,
        ),
    ):
        # Wait for the deployment to be ready
        describe_resp = await wait_until_worker_deployment_visible(client, v1)

        # Set version 1.0 as current
        resp2 = await set_current_deployment_version(
            client, describe_resp.conflict_token, v1
        )

        # Wait for v1.0-as-Current routing config to be propagated
        await wait_for_worker_deployment_routing_config_propagation(
            client, deployment_name, v1.build_id
        )

        # Start workflow with v1 as current
        handle = await client.start_workflow(
            "ContinueAsNewWithVersionUpgrade",
            0,
            id=f"test-can-version-upgrade-{uuid.uuid4()}",
            task_queue=w1.task_queue,
        )

        # Wait for workflow to complete one WFT on v1.0
        await wait_for_workflow_running_on_version(handle, v1.build_id)

        # Wait for version 2.0 to be ready
        await wait_until_worker_deployment_visible(client, v2)

        # Set version 2.0 as current
        await set_current_deployment_version(client, resp2.conflict_token, v2)

        # Wait for v2.0-as-Current routing config to be propagated
        await wait_for_worker_deployment_routing_config_propagation(
            client, deployment_name, v2.build_id
        )

        # Expect workflow to return "v2.0", indicating that it continued-as-new and completed on v2
        result = await handle.result()
        assert result == "v2.0"


async def test_continue_as_new_with_ramping_version(
    client: Client, env: WorkflowEnvironment
):
    if env.supports_time_skipping_v1:
        pytest.skip("Test Server doesn't support worker deployments")

    deployment_name = f"deployment-can-ramping-{uuid.uuid4()}"
    v1 = WorkerDeploymentVersion(deployment_name=deployment_name, build_id="1.0")
    v2 = WorkerDeploymentVersion(deployment_name=deployment_name, build_id="2.0")

    async with (
        new_worker(
            client,
            ContinueAsNewWithRampingVersionV1,
            deployment_config=WorkerDeploymentConfig(
                version=v1,
                use_worker_versioning=True,
            ),
        ) as w1,
        new_worker(
            client,
            ContinueAsNewWithRampingVersionV2,
            deployment_config=WorkerDeploymentConfig(
                version=v2,
                use_worker_versioning=True,
            ),
            task_queue=w1.task_queue,
        ),
    ):
        describe_resp = await wait_until_worker_deployment_visible(client, v1)

        resp2 = await set_current_deployment_version(
            client, describe_resp.conflict_token, v1
        )
        await wait_for_worker_deployment_routing_config_propagation(
            client, deployment_name, v1.build_id
        )

        handle = await client.start_workflow(
            "ContinueAsNewWithRampingVersion",
            0,
            id=f"test-can-ramping-version-{uuid.uuid4()}",
            task_queue=w1.task_queue,
        )
        await wait_for_workflow_running_on_version(handle, v1.build_id)

        await wait_until_worker_deployment_visible(client, v2)
        await set_ramping_version(client, resp2.conflict_token, v2, 0)
        await wait_for_worker_deployment_routing_config_propagation(
            client, deployment_name, v1.build_id, v2.build_id
        )

        await handle.signal(ContinueAsNewWithRampingVersionV1.do_continue_as_new)

        result = await handle.result()
        assert result == "v2.0"


def test_worker_config_matches_init_params():
    """WorkerConfig TypedDict keys must match Worker.__init__ kwargs."""
    import inspect

    from temporalio.worker import Worker, WorkerConfig

    init_params = set(inspect.signature(Worker.__init__).parameters.keys()) - {"self"}
    config_keys = set(WorkerConfig.__annotations__.keys())
    assert config_keys == init_params, (
        f"WorkerConfig is out of sync with Worker.__init__. "
        f"Missing from config: {init_params - config_keys}. "
        f"Extra in config: {config_keys - init_params}."
    )


async def test_worker_max_eager_activity_reservations_per_workflow_task_config(
    client: Client,
):
    worker = Worker(
        client,
        workflows=[SimpleWorkflow],
        task_queue=f"task-queue-{uuid.uuid4()}",
        max_eager_activity_reservations_per_workflow_task=7,
    )
    assert worker.config().get("max_eager_activity_reservations_per_workflow_task") == 7


@pytest.mark.parametrize("value", [0, -1])
async def test_worker_rejects_non_positive_max_eager_activity_reservations(
    client: Client, value: int
):
    with pytest.raises(
        ValueError,
        match=(
            "max_eager_activity_reservations_per_workflow_task must be positive; "
            "use disable_eager_activity_execution=True to disable eager activity execution"
        ),
    ):
        Worker(
            client,
            workflows=[SimpleWorkflow],
            task_queue=f"task-queue-{uuid.uuid4()}",
            max_eager_activity_reservations_per_workflow_task=value,
        )


async def test_worker_debug_mode(client: Client):
    worker = Worker(
        client,
        workflows=[SimpleWorkflow],
        task_queue=f"task-queue-{uuid.uuid4()}",
    )
    assert worker._workflow_worker
    assert worker._workflow_worker._deadlock_timeout_seconds == 2
    assert isinstance(worker._workflow_worker._workflow_runner, SandboxedWorkflowRunner)
    assert (
        "_pydevd_bundle"
        not in worker._workflow_worker._workflow_runner.restrictions.passthrough_modules
    )

    worker = Worker(
        client,
        workflows=[SimpleWorkflow],
        task_queue=f"task-queue-{uuid.uuid4()}",
        debug_mode=True,
    )
    assert worker._workflow_worker
    assert worker._workflow_worker._deadlock_timeout_seconds is None
    assert isinstance(worker._workflow_worker._workflow_runner, SandboxedWorkflowRunner)
    assert (
        "_pydevd_bundle"
        in worker._workflow_worker._workflow_runner.restrictions.passthrough_modules
    )

    @contextmanager
    def debug_envvar():
        os.environ["TEMPORAL_DEBUG"] = "true"
        try:
            yield
        finally:
            os.environ.pop("TEMPORAL_DEBUG")

    with debug_envvar():
        worker = Worker(
            client,
            workflows=[SimpleWorkflow],
            task_queue=f"task-queue-{uuid.uuid4()}",
        )
        assert worker._workflow_worker
        assert worker._workflow_worker._deadlock_timeout_seconds is None
        assert isinstance(
            worker._workflow_worker._workflow_runner,
            SandboxedWorkflowRunner,
        )
        assert (
            "_pydevd_bundle"
            in worker._workflow_worker._workflow_runner.restrictions.passthrough_modules
        )
