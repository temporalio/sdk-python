"""Activity session tests.

Scope tests observe resolved placement on ``StartActivityInput.session_options``
with an interceptor that then clears it, so they need no session worker. The
rest run sessions end to end on the dev server, which has session workers
enabled in ``tests/conftest.py``.
"""

import asyncio
import contextlib
import uuid
from datetime import timedelta
from typing import Any

import pytest

from temporalio import activity, workflow
from temporalio.api.enums.v1 import EventType, PendingActivityState, TaskQueueType
from temporalio.client import Client, WorkflowHandle
from temporalio.common import (
    ActivitySessionOptions,
    RetryPolicy,
    UseWorkflowSession,
    VersioningBehavior,
    WorkerDeploymentVersion,
)
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import (
    Interceptor,
    Replayer,
    SingleSessionAdmission,
    StartActivityInput,
    Worker,
    WorkerDeploymentConfig,
    WorkerSessionConfig,
    WorkerTuner,
    WorkflowInboundInterceptor,
    WorkflowInterceptorClassInput,
    WorkflowOutboundInterceptor,
)
from tests.helpers import (
    assert_eventually,
    assert_task_queue_poller_eventually,
    assert_workflow_and_activities_on_worker,
    events_of_type,
    new_worker,
)

IN_SESSION = ActivitySessionOptions(placement=UseWorkflowSession())

# Resolved session options per workflow ID and activity label
resolved_session_options: dict[str, dict[str, ActivitySessionOptions | None]] = {}


@activity.defn
async def session_test_activity(label: str) -> str:
    return label


class RecordSessionInterceptor(Interceptor):
    def workflow_interceptor_class(
        self, input: WorkflowInterceptorClassInput
    ) -> type[WorkflowInboundInterceptor] | None:
        return RecordSessionInboundInterceptor


class RecordSessionInboundInterceptor(WorkflowInboundInterceptor):
    def init(self, outbound: WorkflowOutboundInterceptor) -> None:
        super().init(RecordSessionOutboundInterceptor(outbound))


class RecordSessionOutboundInterceptor(WorkflowOutboundInterceptor):
    def start_activity(self, input: StartActivityInput) -> workflow.ActivityHandle:
        resolved_session_options.setdefault(workflow.info().workflow_id, {})[
            input.args[0]
        ] = input.session_options
        input.session_options = None
        return super().start_activity(input)


async def run_labeled(label: str, task_queue: str | None = None) -> None:
    await workflow.execute_activity(
        session_test_activity,
        label,
        task_queue=task_queue,
        start_to_close_timeout=timedelta(seconds=30),
    )


@workflow.defn
class SessionScopeWorkflow:
    def __init__(self) -> None:
        self._release_task = asyncio.Event()
        self._handlers_done = 0

    @workflow.run
    async def run(self, other_task_queue: str) -> None:
        with workflow.activity_session(IN_SESSION):
            await run_labeled("in_scope")
            await run_labeled(
                "in_scope_explicit_same_queue", workflow.info().task_queue
            )
            await run_labeled("in_scope_other_queue", other_task_queue)
            # A distinct but equal instance, so the test can tell which scope won
            with workflow.activity_session(
                ActivitySessionOptions(placement=UseWorkflowSession())
            ):
                await run_labeled("nested_scope")
            await run_labeled("after_nested_scope")
            task = asyncio.create_task(self._run_after_release())
        await run_labeled("after_scope")
        self._release_task.set()
        await task
        await workflow.wait_condition(lambda: self._handlers_done == 4)

    async def _run_after_release(self) -> None:
        await self._release_task.wait()
        await run_labeled("task_created_in_scope")

    @workflow.signal
    async def unscoped_signal(self) -> None:
        await run_labeled("unscoped_signal")
        self._handlers_done += 1

    @workflow.signal
    async def scoped_signal(self) -> None:
        with workflow.activity_session(IN_SESSION):
            await run_labeled("scoped_signal")
        self._handlers_done += 1

    @workflow.update
    async def unscoped_update(self) -> None:
        await run_labeled("unscoped_update")
        self._handlers_done += 1

    @workflow.update
    async def scoped_update(self) -> None:
        with workflow.activity_session(IN_SESSION):
            await run_labeled("scoped_update")
        self._handlers_done += 1


async def test_activity_session_scope_resolution(client: Client) -> None:
    other_task_queue = f"other-{uuid.uuid4()}"
    async with (
        new_worker(
            client,
            SessionScopeWorkflow,
            activities=[session_test_activity],
            interceptors=[RecordSessionInterceptor()],
        ) as worker,
        new_worker(
            client,
            activities=[session_test_activity],
            task_queue=other_task_queue,
        ),
    ):
        handle = await client.start_workflow(
            SessionScopeWorkflow.run,
            other_task_queue,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        await handle.signal(SessionScopeWorkflow.unscoped_signal)
        await handle.signal(SessionScopeWorkflow.scoped_signal)
        await handle.execute_update(SessionScopeWorkflow.unscoped_update)
        await handle.execute_update(SessionScopeWorkflow.scoped_update)
        await handle.result()

    resolved = resolved_session_options.pop(handle.id)
    assert resolved == {
        "in_scope": IN_SESSION,
        "in_scope_explicit_same_queue": IN_SESSION,
        "in_scope_other_queue": None,
        "nested_scope": IN_SESSION,
        "after_nested_scope": IN_SESSION,
        "after_scope": None,
        "task_created_in_scope": IN_SESSION,
        "unscoped_signal": None,
        "scoped_signal": IN_SESSION,
        "unscoped_update": None,
        "scoped_update": IN_SESSION,
    }
    # The innermost scope wins, and the outer scope is restored after it
    assert resolved["nested_scope"] is not resolved["in_scope"]
    assert resolved["after_nested_scope"] is resolved["in_scope"]


@workflow.defn
class SingleScopedActivityWorkflow:
    @workflow.run
    async def run(self) -> None:
        with workflow.activity_session(IN_SESSION):
            await run_labeled("in_scope")


async def test_session_worker_requires_workflow_cache(client: Client) -> None:
    with pytest.raises(Exception, match="nonzero workflow cache"):
        new_worker(
            client,
            SingleScopedActivityWorkflow,
            activities=[session_test_activity],
            max_cached_workflows=0,
            session_config=WorkerSessionConfig(),
        )


async def test_single_session_requires_stable_identity(client: Client) -> None:
    with pytest.raises(Exception, match="stable_identity must be non-empty"):
        new_worker(
            client,
            SingleScopedActivityWorkflow,
            activities=[session_test_activity],
            session_config=WorkerSessionConfig(
                admission=SingleSessionAdmission(stable_identity="")
            ),
            tuner=WorkerTuner.create_fixed(activity_slots=1),
        )


@pytest.mark.parametrize("single_session", [False, True])
async def test_single_session_worker_skips_eager_start(
    client: Client, single_session: bool
) -> None:
    # Eager start bypasses polling, so a single-session worker would skip binding
    session_config = WorkerSessionConfig(
        admission=(
            SingleSessionAdmission(stable_identity=f"session-{uuid.uuid4()}")
            if single_session
            else None
        )
    )
    async with new_worker(
        client,
        SingleScopedActivityWorkflow,
        activities=[session_test_activity],
        session_config=session_config,
        tuner=WorkerTuner.create_fixed(activity_slots=2),
    ) as worker:
        handle = await client.start_workflow(
            SingleScopedActivityWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
            request_eager_start=True,
        )
        assert handle.__temporal_eagerly_started is not single_session
        await handle.terminate()


@pytest.fixture
async def other_client(client: Client, env: WorkflowEnvironment) -> Client:
    if env.supports_time_skipping_v1:
        pytest.skip("Java test server doesn't support sessions")
    # Reconnect rather than share the client-wide worker registry.
    config: dict[str, Any] = {
        **vars(client.service_client.config),
        **client.config(),
    }
    config.pop("service_client")
    config.update(identity=f"other-worker-{uuid.uuid4()}", lazy=False)
    return await Client.connect(**config)


@workflow.defn
class SessionRetryWorkflow:
    @workflow.run
    async def run(self) -> None:
        with workflow.activity_session(IN_SESSION):
            activities = [
                workflow.start_activity(
                    "retry_session_activity",
                    activity_id=f"retry-{index}",
                    start_to_close_timeout=timedelta(seconds=20),
                    retry_policy=RetryPolicy(
                        initial_interval=timedelta(milliseconds=100),
                        maximum_attempts=2,
                    ),
                )
                for index in range(10)
            ]
        await asyncio.gather(*activities)


@pytest.mark.requires_local_server
async def test_session_activity_and_retry_stay_on_workflow_worker(
    client: Client, other_client: Client
) -> None:
    # History only records the final attempt's start, so record every attempt
    attempts: list[tuple[str, int, str]] = []

    @activity.defn
    async def retry_session_activity() -> None:
        info = activity.info()
        attempts.append((info.activity_id, info.attempt, activity.client().identity))
        if info.attempt == 1:
            raise ApplicationError("retry once")

    async with (
        new_worker(
            client,
            SessionRetryWorkflow,
            activities=[retry_session_activity],
            session_config=WorkerSessionConfig(),
            disable_eager_activity_execution=True,
            max_concurrent_activities=2,
            sticky_queue_schedule_to_start_timeout=timedelta(minutes=1),
        ) as session_worker,
        new_worker(
            other_client,
            activities=[retry_session_activity],
            task_queue=session_worker.task_queue,
        ),
    ):
        await assert_task_queue_poller_eventually(
            client,
            session_worker.task_queue,
            other_client.identity,
            task_queue_type=TaskQueueType.TASK_QUEUE_TYPE_ACTIVITY,
        )
        handle = await client.start_workflow(
            SessionRetryWorkflow.run,
            id=str(uuid.uuid4()),
            task_queue=session_worker.task_queue,
            execution_timeout=timedelta(seconds=30),
        )
        await handle.result()
        history = await handle.fetch_history()

        assert_workflow_and_activities_on_worker(
            history,
            client.identity,
            activity_ids={f"retry-{index}" for index in range(10)},
            activity_attempt=2,
        )
        assert sorted(attempts) == sorted(
            (f"retry-{index}", attempt, client.identity)
            for index in range(10)
            for attempt in (1, 2)
        )
        assert all(
            event.activity_task_scheduled_event_attributes.session_options.HasField(
                "workflow_session"
            )
            for event in events_of_type(
                history, EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED
            )
        )


@workflow.defn
class SessionBacklogWorkflow:
    @workflow.run
    async def run(self) -> None:
        with workflow.activity_session(IN_SESSION):
            activities = [
                workflow.start_activity(
                    "blocking_session_activity",
                    activity_id=f"held-{index}",
                    start_to_close_timeout=timedelta(seconds=30),
                    retry_policy=RetryPolicy(maximum_attempts=1),
                )
                for index in range(4)
            ]
        await asyncio.gather(*activities)


@pytest.mark.requires_local_server
async def test_session_activity_backlog_waits_for_worker_capacity(
    client: Client, other_client: Client
) -> None:
    activity_started = asyncio.Event()
    release_activity = asyncio.Event()

    @activity.defn
    async def blocking_session_activity() -> None:
        activity_started.set()
        await release_activity.wait()

    async with (
        new_worker(
            client,
            SessionBacklogWorkflow,
            activities=[blocking_session_activity],
            session_config=WorkerSessionConfig(),
            disable_eager_activity_execution=True,
            max_concurrent_activities=2,
            sticky_queue_schedule_to_start_timeout=timedelta(minutes=1),
        ) as session_worker,
        new_worker(
            other_client,
            activities=[blocking_session_activity],
            task_queue=session_worker.task_queue,
        ),
    ):
        await assert_task_queue_poller_eventually(
            client,
            session_worker.task_queue,
            other_client.identity,
            task_queue_type=TaskQueueType.TASK_QUEUE_TYPE_ACTIVITY,
        )
        handle = await client.start_workflow(
            SessionBacklogWorkflow.run,
            id=str(uuid.uuid4()),
            task_queue=session_worker.task_queue,
            execution_timeout=timedelta(seconds=30),
        )
        try:
            await asyncio.wait_for(activity_started.wait(), 10)

            async def assert_backlog() -> None:
                pending = (await handle.describe()).raw_description.pending_activities
                assert len(pending) == 4
                started = sum(
                    item.state == PendingActivityState.PENDING_ACTIVITY_STATE_STARTED
                    for item in pending
                )
                # A normal poll may reserve a slot, so full execution-slot
                # utilization is not required. Both workers share the blocking
                # activity, so a leak to the other worker would exceed two.
                assert 1 <= started <= 2

            await assert_eventually(assert_backlog)
            release_activity.set()
            await handle.result()
        finally:
            release_activity.set()

        history = await handle.fetch_history()
        assert_workflow_and_activities_on_worker(
            history,
            client.identity,
            activity_ids={f"held-{index}" for index in range(4)},
        )


@activity.defn(name="replay_activity")
async def replay_activity(label: str) -> str:
    return label


@workflow.defn
class SessionReplayWorkflow:
    def __init__(self) -> None:
        self._proceed = False

    @workflow.run
    async def run(self, session_activities: bool) -> None:
        scope = (
            workflow.activity_session(IN_SESSION)
            if session_activities
            else contextlib.nullcontext()
        )
        with scope:
            await workflow.execute_activity(
                replay_activity, "first", start_to_close_timeout=timedelta(seconds=10)
            )
            # Lets the test replace the worker between activities
            await workflow.wait_condition(lambda: self._proceed)
            await workflow.execute_activity(
                replay_activity, "second", start_to_close_timeout=timedelta(seconds=10)
            )

    @workflow.signal
    def proceed(self) -> None:
        self._proceed = True


@pytest.mark.requires_local_server
@pytest.mark.parametrize(
    "session_activities,single_session,replace_worker",
    [
        (False, False, False),
        (True, False, False),
        (True, True, False),
        (True, True, True),
    ],
    ids=[
        "plain-on-shared-worker",
        "session-on-shared-worker",
        "session-on-single-session-worker",
        "session-on-replaced-single-session-worker",
    ],
)
async def test_session_workflow_histories_replay(
    client: Client,
    env: WorkflowEnvironment,
    session_activities: bool,
    single_session: bool,
    replace_worker: bool,
) -> None:
    if env.supports_time_skipping_v1:
        pytest.skip("Java test server doesn't support sessions")
    session_config = WorkerSessionConfig(
        admission=(
            SingleSessionAdmission(stable_identity=f"replay-{uuid.uuid4()}")
            if single_session
            else None
        )
    )
    task_queue = str(uuid.uuid4())

    def session_worker() -> Worker:
        return new_worker(
            client,
            SessionReplayWorkflow,
            activities=[replay_activity],
            task_queue=task_queue,
            session_config=session_config,
            disable_eager_activity_execution=True,
        )

    handle: WorkflowHandle[Any, Any]
    async with session_worker():
        handle = await client.start_workflow(
            SessionReplayWorkflow.run,
            session_activities,
            id=str(uuid.uuid4()),
            task_queue=task_queue,
            execution_timeout=timedelta(seconds=30),
        )

        async def first_activity_completed() -> None:
            assert events_of_type(
                await handle.fetch_history(),
                EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED,
            )

        await assert_eventually(first_activity_completed)
        if not replace_worker:
            await handle.signal(SessionReplayWorkflow.proceed)
            await handle.result()
    if replace_worker:
        # A new worker with the same stable identity takes over the binding
        async with session_worker():
            await handle.signal(SessionReplayWorkflow.proceed)
            await handle.result()
    history = await handle.fetch_history()

    scheduled = events_of_type(history, EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED)
    assert len(scheduled) == 2
    assert all(
        event.activity_task_scheduled_event_attributes.session_options.HasField(
            "workflow_session"
        )
        == session_activities
        for event in scheduled
    )

    # The server enforces session placement, so session workflows replay on any
    # worker
    await Replayer(workflows=[SessionReplayWorkflow]).replay_workflow(history)


@workflow.defn
class ActivityPlacementWorkflow:
    @workflow.run
    async def run(self, scoped: bool, task_queue: str | None) -> None:
        scope = (
            workflow.activity_session(IN_SESSION)
            if scoped
            else contextlib.nullcontext()
        )
        with scope:
            await run_labeled("placed", task_queue)


@pytest.mark.requires_local_server
@pytest.mark.parametrize("single_session", [False, True], ids=["shared", "single"])
@pytest.mark.parametrize(
    "scoped,other_queue",
    [(True, False), (False, False), (True, True)],
    ids=["scoped", "unscoped", "scoped-other-queue"],
)
async def test_session_worker_activity_placement(
    client: Client,
    other_client: Client,
    single_session: bool,
    scoped: bool,
    other_queue: bool,
) -> None:
    # Only scoped activities on the workflow's task queue join the session. The
    # rest use ordinary routing, which a single-session worker doesn't poll, so
    # another worker on the queue (or another queue's fleet) runs them.
    other_task_queue = f"other-{uuid.uuid4()}"
    session_config = WorkerSessionConfig(
        admission=(
            SingleSessionAdmission(stable_identity=f"placement-{uuid.uuid4()}")
            if single_session
            else None
        )
    )
    async with (
        new_worker(
            client,
            ActivityPlacementWorkflow,
            activities=[session_test_activity],
            session_config=session_config,
            disable_eager_activity_execution=True,
        ) as session_worker,
        new_worker(
            other_client,
            activities=[session_test_activity],
            task_queue=session_worker.task_queue,
        ),
        new_worker(
            other_client,
            activities=[session_test_activity],
            task_queue=other_task_queue,
        ),
    ):
        handle = await client.start_workflow(
            ActivityPlacementWorkflow.run,
            args=[scoped, other_task_queue if other_queue else None],
            id=str(uuid.uuid4()),
            task_queue=session_worker.task_queue,
            execution_timeout=timedelta(seconds=30),
        )
        await handle.result()
        history = await handle.fetch_history()

    [scheduled] = events_of_type(history, EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED)
    [started] = events_of_type(history, EventType.EVENT_TYPE_ACTIVITY_TASK_STARTED)
    attributes = scheduled.activity_task_scheduled_event_attributes
    in_session = scoped and not other_queue
    assert attributes.session_options.HasField("workflow_session") == in_session
    assert attributes.task_queue.name == (
        other_task_queue if other_queue else session_worker.task_queue
    )
    if in_session:
        expected = {client.identity}
    elif single_session or other_queue:
        expected = {other_client.identity}
    else:
        expected = {client.identity, other_client.identity}
    assert started.activity_task_started_event_attributes.identity in expected


@pytest.mark.parametrize(
    "default_behavior,error",
    [
        (VersioningBehavior.PINNED, None),
        (
            VersioningBehavior.AUTO_UPGRADE,
            "Single-session workers cannot default to auto-upgrade versioning",
        ),
    ],
    ids=["pinned", "auto-upgrade"],
)
async def test_single_session_worker_default_versioning_behavior(
    client: Client, default_behavior: VersioningBehavior, error: str | None
) -> None:
    # Current Server limitation: a workflow bound to a single-session worker can't
    # move to a new version
    def create() -> Worker:
        return new_worker(
            client,
            SingleScopedActivityWorkflow,
            activities=[session_test_activity],
            session_config=WorkerSessionConfig(
                admission=SingleSessionAdmission(
                    stable_identity=f"versioning-{uuid.uuid4()}"
                )
            ),
            deployment_config=WorkerDeploymentConfig(
                version=WorkerDeploymentVersion(
                    deployment_name=f"deployment-{uuid.uuid4()}", build_id="1.0"
                ),
                use_worker_versioning=True,
                default_versioning_behavior=default_behavior,
            ),
        )

    if error is None:
        create()
    else:
        with pytest.raises(Exception, match=error):
            create()
