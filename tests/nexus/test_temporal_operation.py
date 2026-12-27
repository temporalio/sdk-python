import asyncio
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, cast

import nexusrpc
import pytest
from nexusrpc import HandlerErrorType, Operation, service
from nexusrpc.handler import (
    CancelOperationContext,
    OperationTaskCancellation,
    StartOperationContext,
    operation_handler,
    service_handler,
    sync_operation,
)
from typing_extensions import override

import temporalio.exceptions
import temporalio.service
import temporalio.worker
from temporalio import activity, nexus, workflow
from temporalio.api.activity.v1 import ActivityExecutionInfo
from temporalio.api.common.v1 import Link
from temporalio.api.workflowservice.v1 import (
    SignalWorkflowExecutionRequest,
    SignalWorkflowExecutionResponse,
)
from temporalio.client import (
    ActivityExecutionStatus,
    Client,
    NexusOperationFailureError,
    WorkflowExecutionStatus,
    WorkflowFailureError,
    WorkflowUpdateStage,
)
from temporalio.common import (
    NexusOperationExecutionStatus,
    RetryPolicy,
    WorkflowIDConflictPolicy,
)
from temporalio.nexus._token import OperationToken, OperationTokenType
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker
from temporalio.worker._nexus import _NexusTaskCancellation
from tests.helpers import EventType, assert_event_subsequence, assert_eventually
from tests.helpers.nexus import (
    assert_links_match,
    expected_nexus_operation_link,
    make_nexus_endpoint_name,
)


# Cloud CI's namespace credentials cannot manage Nexus endpoints.
# See https://github.com/temporalio/sdk-python/issues/1704.
def make_echo_workflow_history_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[EchoWorkflow, EchoWorkflowCaller],
    )


def make_updatable_workflow_history_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[UpdatableWorkflow, UpdateWorkflowCaller],
    )


def make_bad_update_stage_caller_history_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[BadUpdateStageCaller, UpdatableWorkflow],
    )


def make_blocking_workflow_history_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[BlockingWorkflow, QueryWorkflowCaller],
    )


def make_blocking_workflow_4_history_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[BlockingWorkflow, CancelBlockingWorkflowCaller],
    )


def make_double_start_workflow_caller_history_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[DoubleStartWorkflowCaller, EchoWorkflow],
    )


def make_concurrent_start_workflow_caller_history_replayer() -> (
    temporalio.worker.Replayer
):
    return temporalio.worker.Replayer(
        workflows=[ConcurrentStartWorkflowCaller, EchoWorkflow],
    )


def make_blocking_workflow_7_history_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[BlockingWorkflow, EchoWorkflow, FailedStartRollbackWorkflowCaller],
    )


def make_echo_workflow_8_history_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[EchoWorkflow],
    )


def make_signal_count_workflow_history_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[SignalCountWorkflow],
    )


def make_sync_result_caller_history_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[SyncResultCaller],
    )


def make_direct_result_caller_history_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[DirectResultCaller],
    )


def make_temporal_operation_overload_test_caller_workflow_history_replayer() -> (
    temporalio.worker.Replayer
):
    return temporalio.worker.Replayer(
        workflows=[
            TemporalOperationOverloadTestCallerWorkflow,
            TemporalOperationOverloadTestWorkflow,
            TemporalOperationOverloadTestWorkflowNoParam,
        ],
    )


pytestmark = pytest.mark.requires_local_server


@dataclass
class Input:
    value: str
    task_queue: str
    update_value: str = ""
    update_id: str = ""
    expect_sync_response: bool = False


@dataclass
class DirectResult:
    value: str


def test_temporal_operation_result_validates_single_result_kind() -> None:
    assert nexus.TemporalOperationResult.sync(None).value is None
    assert nexus.TemporalOperationResult.async_token("token").token == "token"

    with pytest.raises(ValueError, match="exactly one of value or token"):
        nexus.TemporalOperationResult()

    with pytest.raises(ValueError, match="exactly one of value or token"):
        nexus.TemporalOperationResult(value="value", token="token")


def test_temporal_operation_result_validates_token() -> None:
    with pytest.raises(ValueError, match="non-empty string"):
        nexus.TemporalOperationResult.async_token("")

    with pytest.raises(ValueError, match="non-empty string"):
        nexus.TemporalOperationResult(token="")

    with pytest.raises(ValueError, match="non-empty string"):
        nexus.TemporalOperationResult(token=123)  # type: ignore


@pytest.mark.parametrize(
    ("request_id", "expected"), [("opaque/id-1", "opaque/id-1"), ("", None)]
)
def test_info_projects_start_request_id(request_id: str, expected: str | None):
    ctx = StartOperationContext(
        service="service",
        operation="operation",
        headers={"traceparent": "trace"},
        request_id=request_id,
        task_cancellation=_NexusTaskCancellation(),
    )
    info = nexus.Info._from_operation_context(
        ctx, endpoint="endpoint", namespace="namespace", task_queue="queue"
    )
    assert info.request_id == expected
    assert ctx.request_id == request_id


@workflow.defn
class EchoWorkflow:
    @workflow.run
    async def run(self, input: Input) -> str:
        return input.value


@activity.defn
async def echo_activity(input: Input) -> str:
    return input.value


@activity.defn
async def raise_error_activity() -> None:
    raise temporalio.exceptions.ApplicationError(
        "test-activity-error-message",
        type="test-activity-error-type",
        non_retryable=True,
    )


@activity.defn
async def wait_for_cancel_activity() -> None:
    # Heartbeat in a loop so the activity receives cancellation. Letting the
    # resulting CancelledError bubble out transitions the activity to CANCELED.
    while True:
        await asyncio.sleep(0.3)
        activity.heartbeat()


@service
class TestService:
    echo: Operation[Input, str]
    blocking: Operation[None, None]
    double_start: Operation[Input, None]
    concurrent_start: Operation[Input, str]
    retry_after_failed_start: Operation[Input, str]
    sync_result: Operation[Input, str]
    direct_result: Operation[Input, list[DirectResult] | None]
    custom_cancel: Operation[str, None]
    update_op: Operation[Input, str]
    bad_update_stage_op: Operation[Input, str]
    query_op: Operation[str, bool]
    echo_activity: Operation[Input, str]
    error_activity: Operation[Input, None]
    blocking_activity: Operation[str, None]
    custom_cancel_activity: Operation[str, None]
    double_start_activity: Operation[Input, None]
    mixed_start: Operation[Input, None]
    double_signal: Operation[str, None]
    concurrent_signal: Operation[str, None]
    unlimited_signals: Operation[str, None]
    signal_after_failed_signal: Operation[str, None]
    signal_handler_retry: Operation[str, None]


@service_handler(service=TestService)
class TestServiceHandler:
    # tell Pytest this is not a test class
    __test__ = False

    def __init__(self) -> None:
        self.started_custom_cancel_workflow = asyncio.Event()
        self.custom_workflow_start_infos: list[nexus.Info] = []
        self.custom_workflow_cancel_infos: list[nexus.Info] = []
        self.started_custom_cancel_activity = asyncio.Event()
        self.custom_cancel_activity_called = asyncio.Event()
        self.bad_update_stage_error: ValueError | None = None
        self.signal_handler_retry_request_ids: list[str | None] = []
        self.concurrent_signal_results: list[BaseException | None] = []

    @nexus.temporal_operation
    async def echo(
        self,
        client: nexus.TemporalNexusClient,
        input: Input,
    ) -> nexus.TemporalOperationResult[str]:
        return await client.start_workflow(
            EchoWorkflow.run, input, id=f"echo-{input.value}"
        )

    @nexus.temporal_operation
    async def blocking(
        self,
        client: nexus.TemporalNexusClient,
        _input: None,
    ) -> nexus.TemporalOperationResult[None]:
        return await client.start_workflow(
            BlockingWorkflow.run, id=f"blocking-{uuid.uuid4()}"
        )

    @nexus.temporal_operation
    async def double_start(
        self,
        client: nexus.TemporalNexusClient,
        input: Input,
    ) -> nexus.TemporalOperationResult[None]:
        await client.start_workflow(
            EchoWorkflow.run, input, id=f"double-start-{uuid.uuid4()}"
        )
        await client.start_workflow(
            EchoWorkflow.run, input, id=f"double-start-{uuid.uuid4()}"
        )
        return nexus.TemporalOperationResult.sync(None)

    @nexus.temporal_operation
    async def concurrent_start(
        self,
        client: nexus.TemporalNexusClient,
        input: Input,
    ) -> nexus.TemporalOperationResult[str]:
        results = await asyncio.gather(
            client.start_workflow(
                EchoWorkflow.run,
                input,
                id=f"concurrent-start-1-{uuid.uuid4()}",
            ),
            client.start_workflow(
                EchoWorkflow.run,
                input,
                id=f"concurrent-start-2-{uuid.uuid4()}",
            ),
            return_exceptions=True,
        )

        async_results: list[nexus.TemporalOperationResult[str]] = []
        handler_errors: list[nexusrpc.HandlerError] = []
        for result in results:
            if isinstance(result, nexus.TemporalOperationResult):
                async_results.append(result)
            elif isinstance(result, nexusrpc.HandlerError):
                handler_errors.append(result)
            elif isinstance(result, BaseException):
                raise result
            else:
                raise RuntimeError(f"Unexpected concurrent start result: {result}")

        if (
            len(async_results) == 1
            and len(handler_errors) == 1
            and handler_errors[0].type == HandlerErrorType.BAD_REQUEST
        ):
            return async_results[0]

        raise RuntimeError(
            "Expected one async workflow start and one BAD_REQUEST HandlerError, "
            f"got {len(async_results)} starts and {len(handler_errors)} handler errors"
        )

    @nexus.temporal_operation
    async def retry_after_failed_start(
        self,
        client: nexus.TemporalNexusClient,
        input: Input,
    ) -> nexus.TemporalOperationResult[str]:
        try:
            await client.start_workflow(
                BlockingWorkflow.run,
                id=input.value,
                id_conflict_policy=WorkflowIDConflictPolicy.FAIL,
            )
        except temporalio.exceptions.WorkflowAlreadyStartedError:
            return await client.start_workflow(
                EchoWorkflow.run,
                input,
                id=f"retry-after-failed-start-{uuid.uuid4()}",
            )

        raise RuntimeError("Expected first workflow start to fail")

    @nexus.temporal_operation
    async def sync_result(
        self,
        _client: nexus.TemporalNexusClient,
        input: Input,
    ) -> nexus.TemporalOperationResult[str]:
        return nexus.TemporalOperationResult.sync(input.value)

    @nexus.temporal_operation(name="direct_result")
    async def direct_result(
        self, _client: nexus.TemporalNexusClient, input: Input
    ) -> list[DirectResult] | None:
        if input.value:
            return [DirectResult(value=input.value)]
        return None

    @operation_handler
    def custom_cancel(self) -> nexus.TemporalOperationHandler[str, None]:
        service_handler = self

        class CustomCancelNexusOpHandler(nexus.TemporalOperationHandler[str, None]):
            @override
            async def start_operation(
                self,
                client: nexus.TemporalNexusClient,
                input: str,
            ) -> nexus.TemporalOperationResult[None]:
                info = nexus.info()
                result = await client.start_workflow(BlockingWorkflow.run, id=input)
                service_handler.custom_workflow_start_infos.extend((info, nexus.info()))
                service_handler.started_custom_cancel_workflow.set()
                return result

            @override
            async def cancel_workflow_run(
                self,
                options: nexus.CancelWorkflowRunOptions,
            ):
                service_handler.custom_workflow_cancel_infos.append(nexus.info())
                # get a handle to the workflow
                handle = nexus.client().get_workflow_handle(options.workflow_id)

                # cancel the workflow
                await handle.cancel()

        return CustomCancelNexusOpHandler()

    @nexus.temporal_operation
    async def update_op(
        self,
        client: nexus.TemporalNexusClient,
        input: Input,
    ) -> nexus.TemporalOperationResult[str]:
        # input.value carries the target workflow_id, input.update_value has actual update
        return await client.start_workflow_update(
            input.value,
            UpdatableWorkflow.do_update,
            input.update_value,
            wait_for_stage=WorkflowUpdateStage.ACCEPTED,
            update_id=input.update_id,
        )

    @nexus.temporal_operation
    async def bad_update_stage_op(
        self,
        client: nexus.TemporalNexusClient,
        input: Input,
    ) -> nexus.TemporalOperationResult[str]:
        try:
            return await client.start_workflow_update(
                input.value,
                UpdatableWorkflow.do_update,
                input.update_value,
                # cast to bypass type checker
                wait_for_stage=cast(Any, WorkflowUpdateStage.COMPLETED),
                update_id=input.update_id,
            )
        except ValueError as err:
            self.bad_update_stage_error = err
            return nexus.TemporalOperationResult.sync(str(err))

    @nexus.temporal_operation
    async def query_op(
        self,
        client: nexus.TemporalNexusClient,
        input: str,
    ) -> nexus.TemporalOperationResult[bool]:
        handle = client.client.get_workflow_handle(input)
        result = await handle.query(BlockingWorkflow.query_done)
        return nexus.TemporalOperationResult.sync(result)

    @nexus.temporal_operation
    async def echo_activity(
        self,
        client: nexus.TemporalNexusClient,
        input: Input,
    ) -> nexus.TemporalOperationResult[str]:
        return await client.start_activity(
            echo_activity,
            input,
            id=f"echo_activity-{uuid.uuid4()}",
            start_to_close_timeout=timedelta(seconds=5),
        )

    @nexus.temporal_operation
    async def error_activity(
        self,
        client: nexus.TemporalNexusClient,
        _input: Input,
    ) -> nexus.TemporalOperationResult[None]:
        # The activity raises immediately. With a single permitted attempt it
        # fails the backing activity, which in turn fails the Nexus operation.
        return await client.start_activity(
            raise_error_activity,
            id=f"error_activity-{uuid.uuid4()}",
            start_to_close_timeout=timedelta(seconds=5),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )

    @nexus.temporal_operation
    async def blocking_activity(
        self,
        client: nexus.TemporalNexusClient,
        input: str,
    ) -> nexus.TemporalOperationResult[None]:
        return await client.start_activity(
            wait_for_cancel_activity,
            id=input,
            start_to_close_timeout=timedelta(seconds=30),
            heartbeat_timeout=timedelta(seconds=1),
        )

    @nexus.temporal_operation
    async def double_start_activity(
        self,
        client: nexus.TemporalNexusClient,
        _input: Input,
    ) -> nexus.TemporalOperationResult[None]:
        # Keep the first activity running so its callback cannot race the
        # handler error raised by the second start.
        await client.start_activity(
            wait_for_cancel_activity,
            id=f"double-start-activity-{uuid.uuid4()}",
            start_to_close_timeout=timedelta(seconds=30),
            heartbeat_timeout=timedelta(seconds=1),
        )
        await client.start_activity(
            wait_for_cancel_activity,
            id=f"double-start-activity-{uuid.uuid4()}",
            start_to_close_timeout=timedelta(seconds=30),
            heartbeat_timeout=timedelta(seconds=1),
        )
        return nexus.TemporalOperationResult.sync(None)

    @nexus.temporal_operation
    async def mixed_start(
        self,
        client: nexus.TemporalNexusClient,
        input: Input,
    ) -> nexus.TemporalOperationResult[None]:
        # Starting a workflow reserves the single async start, so the subsequent
        # start_activity must hit the same guard and raise a BAD_REQUEST error.
        await client.start_workflow(
            EchoWorkflow.run, input, id=f"mixed-start-{uuid.uuid4()}"
        )
        await client.start_activity(
            echo_activity,
            input,
            id=f"mixed-start-{uuid.uuid4()}",
            start_to_close_timeout=timedelta(seconds=5),
        )
        return nexus.TemporalOperationResult.sync(None)

    @nexus.temporal_operation
    async def double_signal(
        self,
        client: nexus.TemporalNexusClient,
        input: str,
    ) -> nexus.TemporalOperationResult[None]:
        await client.client.start_workflow(
            SignalCountWorkflow.run,
            id=input,
            task_queue=nexus.info().task_queue,
            start_signal="my_signal",
        )
        # Rejected even though it targets a different workflow.
        await client.client.get_workflow_handle(f"{input}-other").signal(
            SignalCountWorkflow.my_signal
        )
        raise RuntimeError("Expected second signal to be rejected")

    @nexus.temporal_operation
    async def concurrent_signal(
        self,
        client: nexus.TemporalNexusClient,
        input: str,
    ) -> nexus.TemporalOperationResult[None]:
        handle = client.client.get_workflow_handle(input)
        self.concurrent_signal_results = list(
            await asyncio.gather(
                handle.signal(SignalCountWorkflow.my_signal),
                handle.signal(SignalCountWorkflow.my_signal),
                return_exceptions=True,
            )
        )
        return nexus.TemporalOperationResult.sync(None)

    @sync_operation
    async def unlimited_signals(self, _ctx: StartOperationContext, input: str) -> None:
        handle = nexus.client().get_workflow_handle(input)
        for _ in range(3):
            await handle.signal(SignalCountWorkflow.my_signal)

    @nexus.temporal_operation
    async def signal_after_failed_signal(
        self,
        client: nexus.TemporalNexusClient,
        input: str,
    ) -> nexus.TemporalOperationResult[None]:
        handle = client.client.get_workflow_handle(input)
        try:
            await handle.signal(SignalCountWorkflow.my_signal)
        except temporalio.service.RPCError:
            await handle.signal(SignalCountWorkflow.my_signal)
            return nexus.TemporalOperationResult.sync(None)
        raise RuntimeError("Expected first signal to fail")

    @nexus.temporal_operation
    async def signal_handler_retry(
        self,
        client: nexus.TemporalNexusClient,
        input: str,
    ) -> nexus.TemporalOperationResult[None]:
        await client.client.start_workflow(
            SignalCountWorkflow.run,
            id=input,
            task_queue=nexus.info().task_queue,
            start_signal="my_signal",
        )
        self.signal_handler_retry_request_ids.append(nexus.info().request_id)
        if len(self.signal_handler_retry_request_ids) == 1:
            raise nexusrpc.HandlerError(
                "force handler redelivery after signaling",
                type=HandlerErrorType.INTERNAL,
                retryable_override=True,
            )
        return nexus.TemporalOperationResult.sync(None)

    @operation_handler
    def custom_cancel_activity(self) -> nexus.TemporalOperationHandler[str, None]:
        started = self.started_custom_cancel_activity
        cancel_called = self.custom_cancel_activity_called

        class CustomCancelActivityNexusOpHandler(
            nexus.TemporalOperationHandler[str, None]
        ):
            @override
            async def start_operation(
                self,
                client: nexus.TemporalNexusClient,
                input: str,
            ) -> nexus.TemporalOperationResult[None]:
                result = await client.start_activity(
                    wait_for_cancel_activity,
                    id=input,
                    start_to_close_timeout=timedelta(seconds=30),
                    heartbeat_timeout=timedelta(seconds=1),
                )
                started.set()
                return result

            @override
            async def cancel_activity(
                self,
                options: nexus.CancelActivityOptions,
            ):
                # record that the custom override ran
                cancel_called.set()

                # get a handle to the activity and cancel it
                handle = nexus.client().get_activity_handle(options.activity_id)
                await handle.cancel()

        return CustomCancelActivityNexusOpHandler()


@workflow.defn
class EchoWorkflowCaller:
    @workflow.run
    async def run(self, input: Input) -> str:
        client = workflow.create_nexus_client(
            service=TestService, endpoint=make_nexus_endpoint_name(input.task_queue)
        )
        return await client.execute_operation(TestService.echo, input)


@pytest.mark.export_history(replay_factory=make_echo_workflow_history_replayer)
async def test_temporal_operation_start_workflow(
    client: Client, env: WorkflowEnvironment
):
    task_queue = str(uuid.uuid4())
    endpoint_name = make_nexus_endpoint_name(task_queue)
    await env.create_nexus_endpoint(endpoint_name, task_queue)
    async with Worker(
        env.client,
        task_queue=task_queue,
        nexus_service_handlers=[TestServiceHandler()],
        workflows=[EchoWorkflow, EchoWorkflowCaller],
    ):
        wf_handle = await client.start_workflow(
            EchoWorkflowCaller.run,
            Input(value="test", task_queue=task_queue),
            task_queue=task_queue,
            id=str(uuid.uuid4()),
        )
        result = await wf_handle.result()
        assert result == "test"

        await assert_event_subsequence(
            wf_handle,
            [
                EventType.EVENT_TYPE_NEXUS_OPERATION_SCHEDULED,
                EventType.EVENT_TYPE_NEXUS_OPERATION_STARTED,
                EventType.EVENT_TYPE_NEXUS_OPERATION_COMPLETED,
            ],
        )


@pytest.mark.export_history(replay_factory=make_updatable_workflow_history_replayer)
async def test_temporal_operation_update_workflow(
    client: Client, env: WorkflowEnvironment
) -> None:
    if (
        env.supports_time_skipping_v1
    ):  # time skipping server uses different dynamic configs
        pytest.skip("Update workflow tests don't work with time-skipping server")
    task_queue = str(uuid.uuid4())
    endpoint_name = make_nexus_endpoint_name(task_queue)
    await env.create_nexus_endpoint(endpoint_name, task_queue)
    async with Worker(
        env.client,
        task_queue=task_queue,
        nexus_service_handlers=[TestServiceHandler()],
        workflows=[UpdatableWorkflow, UpdateWorkflowCaller],
    ):
        update_workflow_id = f"updatable-workflow-{uuid.uuid4()}"
        target_handle = await client.start_workflow(
            UpdatableWorkflow.run, id=update_workflow_id, task_queue=task_queue
        )

        async def check_simple_update_and_links():
            """Run an update, check state changes from pending to created, verify forward and back links are correct"""
            wf_handle = await client.start_workflow(
                UpdateWorkflowCaller.run,
                Input(
                    value=update_workflow_id,
                    task_queue=task_queue,
                    update_value="Created",
                ),
                task_queue=task_queue,
                id=f"update-workflow-caller-created-{uuid.uuid4()}",
            )
            result = await wf_handle.result()
            assert result == "Updated workflow status from Pending to Created"
            # assert expected events are in expected sequence in caller history
            await assert_event_subsequence(
                wf_handle,
                [
                    EventType.EVENT_TYPE_NEXUS_OPERATION_SCHEDULED,
                    EventType.EVENT_TYPE_NEXUS_OPERATION_STARTED,
                    EventType.EVENT_TYPE_NEXUS_OPERATION_COMPLETED,
                ],
            )
            # now, check the links
            caller_history = await wf_handle.fetch_history()
            handler_history = await target_handle.fetch_history()
            scheduled_event = next(
                e
                for e in caller_history.events
                if e.event_type == EventType.EVENT_TYPE_NEXUS_OPERATION_SCHEDULED
            )
            caller_request_id = (
                scheduled_event.nexus_operation_scheduled_event_attributes.request_id
            )
            assert target_handle.result_run_id is not None
            # from caller ns to target ns
            expected_forward_link = Link(
                workflow_event=Link.WorkflowEvent(
                    namespace=client.namespace,
                    workflow_id=update_workflow_id,
                    run_id=target_handle.result_run_id,
                    request_id_ref=Link.WorkflowEvent.RequestIdReference(
                        request_id=caller_request_id,
                        event_type=EventType.EVENT_TYPE_WORKFLOW_EXECUTION_UPDATE_ACCEPTED,
                    ),
                )
            )
            assert wf_handle.result_run_id is not None
            # from target ns back to caller ns
            expected_backward_link = Link(
                workflow_event=Link.WorkflowEvent(
                    namespace=client.namespace,
                    workflow_id=wf_handle.id,
                    run_id=wf_handle.result_run_id,
                    event_ref=Link.WorkflowEvent.EventReference(
                        event_id=scheduled_event.event_id,
                        event_type=EventType.EVENT_TYPE_NEXUS_OPERATION_SCHEDULED,
                    ),
                )
            )
            caller_links = [
                link
                for e in caller_history.events
                if e.event_type == EventType.EVENT_TYPE_NEXUS_OPERATION_STARTED
                for link in e.links
            ]
            handler_links = [
                link
                for e in handler_history.events
                if e.event_type
                == EventType.EVENT_TYPE_WORKFLOW_EXECUTION_UPDATE_ACCEPTED
                for link in e.links
            ]
            assert expected_forward_link in caller_links
            assert expected_backward_link in handler_links

        async def check_sequential_updates_consistent():
            """Run updates back-to-back, verify update isnt re-processed"""
            stable_update_id = "sequential-update"
            wf_handle = await client.start_workflow(
                UpdateWorkflowCaller.run,
                Input(
                    value=update_workflow_id,
                    task_queue=task_queue,
                    update_value="Processed",
                    update_id=stable_update_id,
                ),
                task_queue=task_queue,
                id="sequential-update-workflow-caller-processed-0",
            )
            result = await wf_handle.result()
            assert result == "Updated workflow status from Created to Processed"

            # same update_id -> wont be processed again, receives a sync result
            wf_handle = await client.start_workflow(
                UpdateWorkflowCaller.run,
                Input(
                    value=update_workflow_id,
                    task_queue=task_queue,
                    update_value="Processed",
                    update_id=stable_update_id,
                    expect_sync_response=True,
                ),
                task_queue=task_queue,
                id="sequential-update-workflow-caller-processed-1",
            )
            result = await wf_handle.result()
            assert result == "Updated workflow status from Created to Processed"

        async def check_parallel_updates_idempotent_and_finish():
            """Run multiple updates in parallel, verify they are idempotent and finish with same result"""
            stable_id = "parallel-updates-id"
            num_parallel = 3
            gate = asyncio.Event()

            async def run_update(i: int) -> str:
                await gate.wait()
                wf_handle = await client.start_workflow(
                    UpdateWorkflowCaller.run,
                    Input(
                        value=update_workflow_id,
                        task_queue=task_queue,
                        update_value="Completed",
                        update_id=stable_id,
                    ),
                    task_queue=task_queue,
                    id=f"parallel-update-workflow-caller-completed-{i}",
                )
                return await wf_handle.result()

            tasks = [asyncio.create_task(run_update(i)) for i in range(num_parallel)]
            gate.set()
            results = await asyncio.gather(*tasks)

            for result in results:
                assert result == "Updated workflow status from Processed to Completed"

        async def check_updates_on_completed_workflows_fail():
            """The handler workflow already finished at this point, further updaes should just fail"""
            # The last update's result does not mean the target has closed yet.
            # An update that lands before the closure stays pending instead of
            # failing.
            await target_handle.result()
            wf_handle = await client.start_workflow(
                UpdateWorkflowCaller.run,
                Input(
                    value=update_workflow_id,
                    task_queue=task_queue,
                    update_value="dummy, will fail anyway",
                ),
                task_queue=task_queue,
                id=f"{uuid.uuid4()}",
            )
            with pytest.raises(WorkflowFailureError):
                await wf_handle.result()

        await check_simple_update_and_links()
        await check_sequential_updates_consistent()
        await check_parallel_updates_idempotent_and_finish()
        await check_updates_on_completed_workflows_fail()


@pytest.mark.export_history(replay_factory=make_updatable_workflow_history_replayer)
async def test_temporal_operation_update_workflow_delayed(
    client: Client, env: WorkflowEnvironment
) -> None:
    if (
        env.supports_time_skipping_v1
    ):  # time skipping server uses different dynamic configs
        pytest.skip("Update workflow tests don't work with time-skipping server")
    task_queue = str(uuid.uuid4())
    endpoint_name = make_nexus_endpoint_name(task_queue)
    await env.create_nexus_endpoint(endpoint_name, task_queue)

    update_workflow_id = f"another-updatable-workflow-{uuid.uuid4()}"

    # start both caller and handler without starting worker
    wf_handle = await client.start_workflow(
        UpdateWorkflowCaller.run,
        Input(
            value=update_workflow_id,
            task_queue=task_queue,
            update_value="Completed",
        ),
        task_queue=task_queue,
        id=f"update-workflow-caller-created-{uuid.uuid4()}",
    )
    target_handle = await client.start_workflow(
        UpdatableWorkflow.run, id=update_workflow_id, task_queue=task_queue
    )

    # now, start the worker, it should process both the handler
    # and the caller and finish the enqueued update
    async with Worker(
        env.client,
        task_queue=task_queue,
        nexus_service_handlers=[TestServiceHandler()],
        workflows=[UpdatableWorkflow, UpdateWorkflowCaller],
    ):
        result = await wf_handle.result()
        assert result == "Updated workflow status from Pending to Completed"

        await assert_event_subsequence(
            wf_handle,
            [
                EventType.EVENT_TYPE_NEXUS_OPERATION_SCHEDULED,
                EventType.EVENT_TYPE_NEXUS_OPERATION_STARTED,
                EventType.EVENT_TYPE_NEXUS_OPERATION_COMPLETED,
            ],
        )

        caller_history = await wf_handle.fetch_history()
        handler_history = await target_handle.fetch_history()
        scheduled_event = next(
            e
            for e in caller_history.events
            if e.event_type == EventType.EVENT_TYPE_NEXUS_OPERATION_SCHEDULED
        )
        caller_request_id = (
            scheduled_event.nexus_operation_scheduled_event_attributes.request_id
        )
        assert target_handle.result_run_id is not None
        expected_forward_link = Link(
            workflow_event=Link.WorkflowEvent(
                namespace=client.namespace,
                workflow_id=update_workflow_id,
                run_id=target_handle.result_run_id,
                request_id_ref=Link.WorkflowEvent.RequestIdReference(
                    request_id=caller_request_id,
                    event_type=EventType.EVENT_TYPE_WORKFLOW_EXECUTION_UPDATE_ACCEPTED,
                ),
            )
        )
        assert wf_handle.result_run_id is not None
        expected_backward_link = Link(
            workflow_event=Link.WorkflowEvent(
                namespace=client.namespace,
                workflow_id=wf_handle.id,
                run_id=wf_handle.result_run_id,
                event_ref=Link.WorkflowEvent.EventReference(
                    event_id=scheduled_event.event_id,
                    event_type=EventType.EVENT_TYPE_NEXUS_OPERATION_SCHEDULED,
                ),
            )
        )
        caller_links = [
            link
            for e in caller_history.events
            if e.event_type == EventType.EVENT_TYPE_NEXUS_OPERATION_STARTED
            for link in e.links
        ]
        handler_links = [
            link
            for e in handler_history.events
            if e.event_type == EventType.EVENT_TYPE_WORKFLOW_EXECUTION_UPDATE_ACCEPTED
            for link in e.links
        ]
        assert expected_forward_link in caller_links
        assert expected_backward_link in handler_links


@pytest.mark.export_history(
    replay_factory=make_bad_update_stage_caller_history_replayer
)
async def test_start_workflow_update_rejects_non_accepted_wait_for_stage(
    client: Client, env: WorkflowEnvironment
) -> None:
    if env.supports_time_skipping_v1:
        pytest.skip("Update workflow tests don't work with time-skipping server")
    task_queue = str(uuid.uuid4())
    endpoint_name = make_nexus_endpoint_name(task_queue)
    await env.create_nexus_endpoint(endpoint_name, task_queue)
    service_handler = TestServiceHandler()
    async with Worker(
        env.client,
        task_queue=task_queue,
        nexus_service_handlers=[service_handler],
        workflows=[UpdatableWorkflow, BadUpdateStageCaller],
    ):
        update_workflow_id = f"updatable-workflow-{uuid.uuid4()}"
        await client.start_workflow(
            UpdatableWorkflow.run, id=update_workflow_id, task_queue=task_queue
        )
        result = await client.execute_workflow(
            BadUpdateStageCaller.run,
            Input(
                value=update_workflow_id,
                task_queue=task_queue,
                update_value="Created",
            ),
            task_queue=task_queue,
            id=f"bad-update-stage-caller-{uuid.uuid4()}",
        )

    assert isinstance(service_handler.bad_update_stage_error, ValueError)
    assert result == str(service_handler.bad_update_stage_error)
    assert result == "Only ACCEPTED wait stage is supported"


async def test_temporal_operation_cancel_rejects_unknown_tokens():
    class FakeNexusTaskCancellation(OperationTaskCancellation):
        def is_cancelled(self) -> bool:
            return False

        def cancellation_reason(self) -> str | None:
            return None

        def wait_until_cancelled_sync(self, timeout: float | None = None) -> bool:
            return False

        async def wait_until_cancelled(self) -> None:
            return None

        def cancel(self, _reason: str) -> bool:
            return False

    cancel_ctx = CancelOperationContext(
        service="TestService",
        operation="echo",
        headers={},
        task_cancellation=FakeNexusTaskCancellation(),
    )

    service_handler = TestServiceHandler()

    # Use a factory style operation form the handler to allow calling cancel directly
    op_handler = service_handler.custom_cancel()

    # Invalid token type
    token = OperationToken(type=30, namespace="default")  # type: ignore
    with pytest.raises(nexusrpc.HandlerError) as err:
        await op_handler.cancel(cancel_ctx, token.encode())
    assert err.value.type == HandlerErrorType.INTERNAL
    assert not err.value.retryable
    underlying = err.value.__cause__
    assert isinstance(underlying, TypeError)
    assert "unknown token type, got 30" in str(underlying)

    # Workflow ID missing from workflow type
    token = OperationToken(type=OperationTokenType.WORKFLOW, namespace="default")
    with pytest.raises(nexusrpc.HandlerError) as err:
        await op_handler.cancel(cancel_ctx, token.encode())
    assert err.value.type == HandlerErrorType.INTERNAL
    assert not err.value.retryable
    underlying = err.value.__cause__
    assert isinstance(underlying, TypeError)
    assert "expected non-empty workflow id for token type `WORKFLOW`" in str(underlying)

    # Activity ID missing from activity type
    token = OperationToken(type=OperationTokenType.ACTIVITY, namespace="default")
    with pytest.raises(nexusrpc.HandlerError) as err:
        await op_handler.cancel(cancel_ctx, token.encode())
    assert err.value.type == HandlerErrorType.INTERNAL
    assert not err.value.retryable
    underlying = err.value.__cause__
    assert isinstance(underlying, TypeError)
    assert "expected non-empty activity id for token type `ACTIVITY`" in str(underlying)

    activity_op_handler = service_handler.custom_cancel_activity()
    for run_id in (None, ""):
        token = OperationToken(
            type=OperationTokenType.ACTIVITY,
            namespace="default",
            activity_id="activity-id",
            run_id=run_id,
        )
        with pytest.raises(nexusrpc.HandlerError) as err:
            await activity_op_handler.cancel(cancel_ctx, token.encode())
        assert err.value.type == HandlerErrorType.INTERNAL
        assert not err.value.retryable
        assert not service_handler.custom_cancel_activity_called.is_set()


@workflow.defn
class BlockingWorkflow:
    def __init__(self) -> None:
        self.done: bool = False

    @workflow.run
    async def run(self) -> None:
        await workflow.wait_condition(lambda: self.done)

    @workflow.update
    async def unblock(self):
        self.done = True

    @workflow.query
    def query_done(self) -> bool:
        return self.done


@workflow.defn
class QueryWorkflowCaller:
    @workflow.run
    async def run(self, input: Input) -> bool:
        client = workflow.create_nexus_client(
            service=TestService, endpoint=make_nexus_endpoint_name(input.task_queue)
        )
        return await client.execute_operation(TestService.query_op, input.value)


@pytest.mark.export_history(replay_factory=make_blocking_workflow_history_replayer)
async def test_temporal_operation_query_workflow(
    client: Client, env: WorkflowEnvironment
) -> None:
    task_queue = str(uuid.uuid4())
    endpoint_name = make_nexus_endpoint_name(task_queue)
    await env.create_nexus_endpoint(endpoint_name, task_queue)
    target_workflow_id = f"query-target-{uuid.uuid4()}"

    async with Worker(
        env.client,
        task_queue=task_queue,
        nexus_service_handlers=[TestServiceHandler()],
        workflows=[BlockingWorkflow, QueryWorkflowCaller],
    ):
        target_handle = await client.start_workflow(
            BlockingWorkflow.run,
            id=target_workflow_id,
            task_queue=task_queue,
        )
        caller_handle = await client.start_workflow(
            QueryWorkflowCaller.run,
            Input(value=target_workflow_id, task_queue=task_queue),
            id=f"query-caller-{uuid.uuid4()}",
            task_queue=task_queue,
        )

        try:
            assert not await caller_handle.result()

            caller_history = await caller_handle.fetch_history()
            completed_event = next(
                event
                for event in caller_history.events
                if event.event_type == EventType.EVENT_TYPE_NEXUS_OPERATION_COMPLETED
            )

            target_history = await target_handle.fetch_history()
            assert not any(event.links for event in target_history.events)

            # The Java time-skipping test server does not return Nexus operation links.
            if not env.supports_time_skipping_v1:
                assert target_handle.result_run_id is not None
                assert Link(
                    workflow=Link.Workflow(
                        namespace=client.namespace,
                        workflow_id=target_workflow_id,
                        run_id=target_handle.result_run_id,
                        reason="Query processed",
                    )
                ) in list(completed_event.links)
        finally:
            await target_handle.cancel()


@workflow.defn
class CancelBlockingWorkflowCaller:
    op_started = False

    @workflow.run
    async def run(self, input: Input) -> None:
        client = workflow.create_nexus_client(
            service=TestService, endpoint=make_nexus_endpoint_name(input.task_queue)
        )
        op_handle = await client.start_operation(TestService.blocking, None)
        self.op_started = True
        return await op_handle

    @workflow.update
    async def wait_operation_started(self):
        await workflow.wait_condition(lambda: self.op_started)


@pytest.mark.export_history(replay_factory=make_blocking_workflow_4_history_replayer)
async def test_temporal_operation_cancel_workflow(
    client: Client, env: WorkflowEnvironment
):
    task_queue = str(uuid.uuid4())
    endpoint_name = make_nexus_endpoint_name(task_queue)
    await env.create_nexus_endpoint(endpoint_name, task_queue)
    async with Worker(
        env.client,
        task_queue=task_queue,
        nexus_service_handlers=[TestServiceHandler()],
        workflows=[BlockingWorkflow, CancelBlockingWorkflowCaller],
    ):
        wf_handle = await client.start_workflow(
            CancelBlockingWorkflowCaller.run,
            Input(value="test", task_queue=task_queue),
            task_queue=task_queue,
            id=f"blocking-{uuid.uuid4()}",
        )

        await wf_handle.execute_update(
            CancelBlockingWorkflowCaller.wait_operation_started
        )

        await wf_handle.cancel()

        await assert_event_subsequence(
            wf_handle,
            [
                EventType.EVENT_TYPE_NEXUS_OPERATION_CANCEL_REQUESTED,
                EventType.EVENT_TYPE_NEXUS_OPERATION_CANCEL_REQUEST_COMPLETED,
                EventType.EVENT_TYPE_NEXUS_OPERATION_CANCELED,
            ],
        )


@pytest.mark.export_history(replay_factory=make_blocking_workflow_4_history_replayer)
async def test_customized_temporal_operation_cancel_workflow(
    client: Client, env: WorkflowEnvironment
):
    if env.supports_time_skipping_v1:
        pytest.skip(
            "Standalone Nexus Operation tests don't work with time-skipping server"
        )

    task_queue = str(uuid.uuid4())
    endpoint_name = make_nexus_endpoint_name(task_queue)
    await env.create_nexus_endpoint(endpoint_name, task_queue)

    service_handler = TestServiceHandler()
    async with Worker(
        env.client,
        task_queue=task_queue,
        nexus_service_handlers=[service_handler],
        workflows=[BlockingWorkflow, CancelBlockingWorkflowCaller],
    ):
        nexus_client = client.create_nexus_client(TestService, endpoint_name)

        wf_id = f"custom-cancel-{uuid.uuid4()}"
        op_handle = await nexus_client.start_operation(
            TestService.custom_cancel, wf_id, id=str(uuid.uuid4())
        )

        await service_handler.started_custom_cancel_workflow.wait()

        await op_handle.cancel()

        async def check_cancelled():
            wf_handle = client.get_workflow_handle(wf_id)
            wf_desc = await wf_handle.describe()
            assert wf_desc.status is WorkflowExecutionStatus.CANCELED
            op_desc = await op_handle.describe()
            assert op_desc.status is NexusOperationExecutionStatus.CANCELED

        await assert_eventually(check_cancelled)

        start_info, refreshed_info = service_handler.custom_workflow_start_infos
        [cancel_info] = service_handler.custom_workflow_cancel_infos
        assert start_info is not refreshed_info
        assert (
            start_info.request_id and refreshed_info.request_id == start_info.request_id
        )
        assert cancel_info.request_id is None
        for invocation_info in (start_info, refreshed_info, cancel_info):
            assert invocation_info.endpoint == endpoint_name
            assert invocation_info.namespace == env.client.namespace
            assert invocation_info.task_queue == task_queue
            assert invocation_info.service == "TestService"
            assert invocation_info.operation == "custom_cancel"
            assert not hasattr(invocation_info, "headers")


@workflow.defn
class DoubleStartWorkflowCaller:
    @workflow.run
    async def run(self, input: Input) -> None:
        client = workflow.create_nexus_client(
            service=TestService, endpoint=make_nexus_endpoint_name(input.task_queue)
        )
        op_handle = await client.start_operation(TestService.double_start, input)
        return await op_handle


@workflow.defn
class ConcurrentStartWorkflowCaller:
    @workflow.run
    async def run(self, input: Input) -> str:
        client = workflow.create_nexus_client(
            service=TestService, endpoint=make_nexus_endpoint_name(input.task_queue)
        )
        return await client.execute_operation(TestService.concurrent_start, input)


@workflow.defn
class FailedStartRollbackWorkflowCaller:
    @workflow.run
    async def run(self, input: Input) -> str:
        client = workflow.create_nexus_client(
            service=TestService, endpoint=make_nexus_endpoint_name(input.task_queue)
        )
        return await client.execute_operation(
            TestService.retry_after_failed_start,
            input,
        )


@pytest.mark.export_history(
    replay_factory=make_double_start_workflow_caller_history_replayer
)
async def test_temporal_operation_double_start_raises_handler_err(
    client: Client, env: WorkflowEnvironment
):
    task_queue = str(uuid.uuid4())
    endpoint_name = make_nexus_endpoint_name(task_queue)
    await env.create_nexus_endpoint(endpoint_name, task_queue)
    async with Worker(
        env.client,
        task_queue=task_queue,
        nexus_service_handlers=[TestServiceHandler()],
        workflows=[EchoWorkflow, DoubleStartWorkflowCaller],
    ):
        with pytest.raises(WorkflowFailureError) as err:
            await client.execute_workflow(
                DoubleStartWorkflowCaller.run,
                Input(value="test", task_queue=task_queue),
                task_queue=task_queue,
                id=f"double-start-{uuid.uuid4()}",
            )

        assert isinstance(err.value.cause, temporalio.exceptions.NexusOperationError)
        assert isinstance(err.value.cause.cause, nexusrpc.HandlerError)
        assert err.value.cause.cause.type == HandlerErrorType.BAD_REQUEST
        assert (
            "Only one async operation can be started per operation handler invocation"
            in err.value.cause.cause.message
        )


@pytest.mark.export_history(
    replay_factory=make_concurrent_start_workflow_caller_history_replayer
)
async def test_temporal_operation_concurrent_start_raises_handler_err(
    client: Client, env: WorkflowEnvironment
):
    task_queue = str(uuid.uuid4())
    endpoint_name = make_nexus_endpoint_name(task_queue)
    await env.create_nexus_endpoint(endpoint_name, task_queue)
    async with Worker(
        env.client,
        task_queue=task_queue,
        nexus_service_handlers=[TestServiceHandler()],
        workflows=[EchoWorkflow, ConcurrentStartWorkflowCaller],
    ):
        result = await client.execute_workflow(
            ConcurrentStartWorkflowCaller.run,
            Input(value="test", task_queue=task_queue),
            task_queue=task_queue,
            id=f"concurrent-start-{uuid.uuid4()}",
        )

        assert result == "test"


@pytest.mark.export_history(replay_factory=make_blocking_workflow_7_history_replayer)
async def test_temporal_operation_failed_start_allows_retry(
    client: Client, env: WorkflowEnvironment
):
    task_queue = str(uuid.uuid4())
    endpoint_name = make_nexus_endpoint_name(task_queue)
    conflict_id = f"failed-start-rollback-{uuid.uuid4()}"
    await env.create_nexus_endpoint(endpoint_name, task_queue)
    async with Worker(
        env.client,
        task_queue=task_queue,
        nexus_service_handlers=[TestServiceHandler()],
        workflows=[
            BlockingWorkflow,
            EchoWorkflow,
            FailedStartRollbackWorkflowCaller,
        ],
    ):
        conflict_handle = await client.start_workflow(
            BlockingWorkflow.run,
            id=conflict_id,
            task_queue=task_queue,
        )

        try:
            result = await client.execute_workflow(
                FailedStartRollbackWorkflowCaller.run,
                Input(value=conflict_id, task_queue=task_queue),
                task_queue=task_queue,
                id=f"failed-start-rollback-caller-{uuid.uuid4()}",
            )
            assert result == conflict_id
        finally:
            await conflict_handle.cancel()


@pytest.mark.export_history(replay_factory=make_echo_workflow_8_history_replayer)
async def test_temporal_operation_mixed_start_raises_handler_err(
    client: Client, env: WorkflowEnvironment
):
    if env.supports_time_skipping_v1:
        pytest.skip(
            "Standalone Nexus Operation tests don't work with time-skipping server"
        )

    task_queue = str(uuid.uuid4())
    endpoint_name = make_nexus_endpoint_name(task_queue)
    await env.create_nexus_endpoint(endpoint_name, task_queue)
    async with Worker(
        env.client,
        task_queue=task_queue,
        nexus_service_handlers=[TestServiceHandler()],
        workflows=[EchoWorkflow],
        activities=[echo_activity],
    ):
        nexus_client = client.create_nexus_client(TestService, endpoint_name)

        with pytest.raises(NexusOperationFailureError) as err:
            await nexus_client.execute_operation(
                TestService.mixed_start,
                Input(value="test", task_queue=task_queue),
                id=str(uuid.uuid4()),
            )

        assert isinstance(err.value.cause, nexusrpc.HandlerError)
        assert err.value.cause.type == HandlerErrorType.BAD_REQUEST
        assert (
            "Only one async operation can be started per operation handler invocation"
            in err.value.cause.message
        )


@workflow.defn
class SignalCountWorkflow:
    def __init__(self) -> None:
        self.count = 0
        self.done = False

    @workflow.run
    async def run(self) -> int:
        await workflow.wait_condition(lambda: self.done)
        return self.count

    @workflow.signal
    def my_signal(self) -> None:
        self.count += 1

    @workflow.signal
    def finish(self) -> None:
        self.done = True


@pytest.mark.export_history(replay_factory=make_signal_count_workflow_history_replayer)
async def test_temporal_operation_double_signal_raises_handler_err(
    client: Client, env: WorkflowEnvironment
):
    if env.supports_time_skipping_v1:
        pytest.skip(
            "Standalone Nexus Operation tests don't work with time-skipping server"
        )

    task_queue = str(uuid.uuid4())
    endpoint_name = make_nexus_endpoint_name(task_queue)
    await env.create_nexus_endpoint(endpoint_name, task_queue)
    target_id = f"double-signal-{uuid.uuid4()}"
    async with Worker(
        env.client,
        task_queue=task_queue,
        nexus_service_handlers=[TestServiceHandler()],
        workflows=[SignalCountWorkflow],
    ):
        nexus_client = client.create_nexus_client(TestService, endpoint_name)
        with pytest.raises(NexusOperationFailureError) as err:
            await nexus_client.execute_operation(
                TestService.double_signal, target_id, id=str(uuid.uuid4())
            )

        assert isinstance(err.value.cause, nexusrpc.HandlerError)
        assert err.value.cause.type == HandlerErrorType.BAD_REQUEST
        assert (
            "Only one signal can be sent per Temporal operation handler invocation"
            in err.value.cause.message
        )


@pytest.mark.export_history(replay_factory=make_signal_count_workflow_history_replayer)
async def test_temporal_operation_concurrent_signal_raises_handler_err(
    client: Client, env: WorkflowEnvironment
):
    if env.supports_time_skipping_v1:
        pytest.skip(
            "Standalone Nexus Operation tests don't work with time-skipping server"
        )

    task_queue = str(uuid.uuid4())
    endpoint_name = make_nexus_endpoint_name(task_queue)
    await env.create_nexus_endpoint(endpoint_name, task_queue)
    handler = TestServiceHandler()
    async with Worker(
        env.client,
        task_queue=task_queue,
        nexus_service_handlers=[handler],
        workflows=[SignalCountWorkflow],
    ):
        handle = await client.start_workflow(
            SignalCountWorkflow.run,
            id=f"concurrent-signal-{uuid.uuid4()}",
            task_queue=task_queue,
        )
        nexus_client = client.create_nexus_client(TestService, endpoint_name)
        await nexus_client.execute_operation(
            TestService.concurrent_signal, handle.id, id=str(uuid.uuid4())
        )

        [err] = [r for r in handler.concurrent_signal_results if r is not None]
        assert isinstance(err, nexusrpc.HandlerError)
        assert err.type == HandlerErrorType.BAD_REQUEST

        await handle.signal(SignalCountWorkflow.finish)
        assert await handle.result() == 1


@pytest.mark.export_history(replay_factory=make_signal_count_workflow_history_replayer)
async def test_sync_operation_signals_not_limited(
    client: Client, env: WorkflowEnvironment
):
    if env.supports_time_skipping_v1:
        pytest.skip(
            "Standalone Nexus Operation tests don't work with time-skipping server"
        )

    task_queue = str(uuid.uuid4())
    endpoint_name = make_nexus_endpoint_name(task_queue)
    await env.create_nexus_endpoint(endpoint_name, task_queue)
    async with Worker(
        env.client,
        task_queue=task_queue,
        nexus_service_handlers=[TestServiceHandler()],
        workflows=[SignalCountWorkflow],
    ):
        handle = await client.start_workflow(
            SignalCountWorkflow.run,
            id=f"unlimited-signals-{uuid.uuid4()}",
            task_queue=task_queue,
        )
        nexus_client = client.create_nexus_client(TestService, endpoint_name)
        await nexus_client.execute_operation(
            TestService.unlimited_signals, handle.id, id=str(uuid.uuid4())
        )

        await handle.signal(SignalCountWorkflow.finish)
        assert await handle.result() == 3


@pytest.mark.export_history(replay_factory=make_signal_count_workflow_history_replayer)
async def test_temporal_operation_failed_signal_allows_retry(
    client: Client, env: WorkflowEnvironment, monkeypatch: pytest.MonkeyPatch
):
    if env.supports_time_skipping_v1:
        pytest.skip(
            "Standalone Nexus Operation tests don't work with time-skipping server"
        )

    task_queue = str(uuid.uuid4())
    endpoint_name = make_nexus_endpoint_name(task_queue)
    await env.create_nexus_endpoint(endpoint_name, task_queue)

    workflow_service = env.client.workflow_service
    signal_workflow_execution = workflow_service.signal_workflow_execution
    lost = False

    async def lose_first_signal_response(
        req: SignalWorkflowExecutionRequest, *args: Any, **kwargs: Any
    ) -> SignalWorkflowExecutionResponse:
        nonlocal lost
        resp = await signal_workflow_execution(req, *args, **kwargs)
        if not lost:
            lost = True
            raise temporalio.service.RPCError(
                "lost response", temporalio.service.RPCStatusCode.DEADLINE_EXCEEDED, b""
            )
        return resp

    monkeypatch.setattr(
        workflow_service, "signal_workflow_execution", lose_first_signal_response
    )
    async with Worker(
        env.client,
        task_queue=task_queue,
        nexus_service_handlers=[TestServiceHandler()],
        workflows=[SignalCountWorkflow],
    ):
        handle = await client.start_workflow(
            SignalCountWorkflow.run,
            id=f"failed-signal-{uuid.uuid4()}",
            task_queue=task_queue,
        )
        nexus_client = client.create_nexus_client(TestService, endpoint_name)
        # The first signal was applied but reported as failed. The failure frees
        # the limit, and the resend reuses the request ID so it is deduplicated.
        await nexus_client.execute_operation(
            TestService.signal_after_failed_signal,
            handle.id,
            id=str(uuid.uuid4()),
        )

        await handle.signal(SignalCountWorkflow.finish)
        assert await handle.result() == 1


@pytest.mark.export_history(replay_factory=make_signal_count_workflow_history_replayer)
async def test_temporal_operation_signal_deduped_across_handler_retry(
    client: Client, env: WorkflowEnvironment
):
    if env.supports_time_skipping_v1:
        pytest.skip(
            "Standalone Nexus Operation tests don't work with time-skipping server"
        )

    task_queue = str(uuid.uuid4())
    endpoint_name = make_nexus_endpoint_name(task_queue)
    await env.create_nexus_endpoint(endpoint_name, task_queue)
    retry_target = f"signal-retry-{uuid.uuid4()}"
    independent_target = f"signal-independent-{uuid.uuid4()}"
    handler = TestServiceHandler()
    async with Worker(
        env.client,
        task_queue=task_queue,
        nexus_service_handlers=[handler],
        workflows=[SignalCountWorkflow],
    ):
        nexus_client = client.create_nexus_client(TestService, endpoint_name)
        for target_id in (retry_target, independent_target):
            await nexus_client.execute_operation(
                TestService.signal_handler_retry, target_id, id=str(uuid.uuid4())
            )
            handle = client.get_workflow_handle(target_id)
            await handle.signal(SignalCountWorkflow.finish)
            assert await handle.result() == 1

        first, retry, independent = handler.signal_handler_retry_request_ids
        assert first and retry == first
        assert independent and independent != first


@workflow.defn
class SyncResultCaller:
    @workflow.run
    async def run(self, input: Input) -> str:
        client = workflow.create_nexus_client(
            service=TestService, endpoint=make_nexus_endpoint_name(input.task_queue)
        )
        return await client.execute_operation(TestService.sync_result, input)


@pytest.mark.export_history(replay_factory=make_sync_result_caller_history_replayer)
async def test_temporal_operation_sync_result(client: Client, env: WorkflowEnvironment):
    task_queue = str(uuid.uuid4())
    endpoint_name = make_nexus_endpoint_name(task_queue)
    await env.create_nexus_endpoint(endpoint_name, task_queue)
    async with Worker(
        env.client,
        task_queue=task_queue,
        nexus_service_handlers=[TestServiceHandler()],
        workflows=[SyncResultCaller],
    ):
        wf_handle = await client.start_workflow(
            SyncResultCaller.run,
            Input(value="test", task_queue=task_queue),
            task_queue=task_queue,
            id=str(uuid.uuid4()),
        )
        result = await wf_handle.result()
        assert result == "test"

        # Sync results do not produce a NEXUS_OPERATION_STARTED event,
        await assert_event_subsequence(
            wf_handle,
            [
                EventType.EVENT_TYPE_NEXUS_OPERATION_SCHEDULED,
                EventType.EVENT_TYPE_NEXUS_OPERATION_COMPLETED,
            ],
        )


@workflow.defn
class DirectResultCaller:
    @workflow.run
    async def run(self, input: Input) -> list[DirectResult] | None:
        client = workflow.create_nexus_client(
            service=TestServiceHandler,
            endpoint=make_nexus_endpoint_name(input.task_queue),
        )
        result = await client.execute_operation(
            TestServiceHandler.direct_result,
            input,
            schedule_to_close_timeout=timedelta(seconds=5),
        )
        if result is not None:
            assert type(result[0]) is DirectResult
        return result


@pytest.mark.export_history(replay_factory=make_direct_result_caller_history_replayer)
@pytest.mark.parametrize(
    ("value", "expected"), [("test", [DirectResult("test")]), ("", None)]
)
async def test_temporal_operation_direct_result(
    client: Client,
    env: WorkflowEnvironment,
    value: str,
    expected: list[DirectResult] | None,
):
    task_queue = str(uuid.uuid4())
    await env.create_nexus_endpoint(make_nexus_endpoint_name(task_queue), task_queue)
    async with Worker(
        client,
        task_queue=task_queue,
        nexus_service_handlers=[TestServiceHandler()],
        workflows=[DirectResultCaller],
    ):
        handle = await client.start_workflow(
            DirectResultCaller.run,
            Input(value=value, task_queue=task_queue),
            task_queue=task_queue,
            id=str(uuid.uuid4()),
        )
        assert await handle.result() == expected
        nexus_events = [
            event.event_type
            for event in (await handle.fetch_history()).events
            if EventType.Name(event.event_type).startswith(
                "EVENT_TYPE_NEXUS_OPERATION_"
            )
        ]
        assert nexus_events == [
            EventType.EVENT_TYPE_NEXUS_OPERATION_SCHEDULED,
            EventType.EVENT_TYPE_NEXUS_OPERATION_COMPLETED,
        ]


async def test_temporal_operation_observes_invocation_timeout(
    client: Client, env: WorkflowEnvironment
) -> None:
    if env.supports_time_skipping_v1:
        pytest.skip("Standalone Nexus Operation tests don't work with time skipping")

    observed: asyncio.Future[OperationTaskCancellation] = (
        asyncio.get_running_loop().create_future()
    )

    @service_handler
    class TimeoutService:
        @nexus.temporal_operation
        async def wait_for_cancellation(
            self, _client: nexus.TemporalNexusClient, _input: None
        ) -> None:
            token = nexus.task_cancellation()
            assert not token.is_cancelled()
            assert token.cancellation_reason() is None
            assert not token.wait_until_cancelled_sync(timeout=0)

            waiter = asyncio.create_task(token.wait_until_cancelled())
            try:
                await asyncio.shield(waiter)
            except asyncio.CancelledError:
                assert token.is_cancelled()
                assert token.wait_until_cancelled_sync(timeout=0)
                assert nexus.task_cancellation().cancellation_reason() == "TIMED_OUT"
                await asyncio.wait_for(waiter, timeout=1)
                await asyncio.wait_for(token.wait_until_cancelled(), timeout=1)
                observed.set_result(token)
                raise

    task_queue = str(uuid.uuid4())
    endpoint_name = make_nexus_endpoint_name(task_queue)
    await env.create_nexus_endpoint(endpoint_name, task_queue)
    async with Worker(
        client, task_queue=task_queue, nexus_service_handlers=[TimeoutService()]
    ):
        nexus_client = client.create_nexus_client(TimeoutService, endpoint_name)
        with pytest.raises(NexusOperationFailureError) as exc_info:
            await nexus_client.execute_operation(
                TimeoutService.wait_for_cancellation,
                None,
                id=str(uuid.uuid4()),
                schedule_to_close_timeout=timedelta(seconds=3),
            )
        assert isinstance(exc_info.value.__cause__, temporalio.exceptions.TimeoutError)
        token = await asyncio.wait_for(observed, 5)
        assert token.cancellation_reason() == "TIMED_OUT"
        assert isinstance(token, OperationTaskCancellation)


async def test_temporal_operation_start_activity(
    client: Client, env: WorkflowEnvironment
):
    if env.supports_time_skipping_v1:
        pytest.skip(
            "Standalone Nexus Operation tests don't work with time-skipping server"
        )

    task_queue = str(uuid.uuid4())
    endpoint_name = make_nexus_endpoint_name(task_queue)
    await env.create_nexus_endpoint(endpoint_name, task_queue)
    async with Worker(
        env.client,
        task_queue=task_queue,
        nexus_service_handlers=[TestServiceHandler()],
        activities=[echo_activity],
    ):
        nexus_client = client.create_nexus_client(TestService, endpoint_name)

        result = await nexus_client.execute_operation(
            TestService.echo_activity,
            Input(value="test", task_queue=task_queue),
            id=str(uuid.uuid4()),
        )
        assert result == "test"


async def test_temporal_operation_backing_activity_does_not_duplicate_links(
    client: Client, env: WorkflowEnvironment
):
    if env.supports_time_skipping_v1:
        pytest.skip(
            "Standalone Nexus Operation tests don't work with time-skipping server"
        )

    task_queue = str(uuid.uuid4())
    endpoint_name = make_nexus_endpoint_name(task_queue)
    await env.create_nexus_endpoint(endpoint_name, task_queue)
    activity_id = f"link-activity-{uuid.uuid4()}"

    @service_handler
    class LinkActivityHandler:
        @nexus.temporal_operation
        async def echo_activity(
            self,
            client: nexus.TemporalNexusClient,
            input: Input,
        ) -> nexus.TemporalOperationResult[str]:
            return await client.start_activity(
                echo_activity,
                input,
                id=activity_id,
                start_to_close_timeout=timedelta(seconds=5),
            )

    async with Worker(
        env.client,
        task_queue=task_queue,
        nexus_service_handlers=[LinkActivityHandler()],
        activities=[echo_activity],
    ):
        nexus_client = client.create_nexus_client(LinkActivityHandler, endpoint_name)
        operation_handle = await nexus_client.start_operation(
            LinkActivityHandler.echo_activity,
            Input(value="test", task_queue=task_queue),
            id=str(uuid.uuid4()),
        )

        assert await operation_handle.result() == "test"
        activity_description = await client.get_activity_handle(activity_id).describe()
        assert isinstance(activity_description.raw_info, ActivityExecutionInfo)
        assert operation_handle.run_id is not None
        callback_links = [
            link
            for callback in activity_description.raw_callbacks
            for link in callback.info.callback.links
        ]
        assert_links_match(
            [*activity_description.raw_info.links, *callback_links],
            expected_nexus_operation_link(
                namespace=client.namespace,
                operation_id=operation_handle.operation_id,
                run_id=operation_handle.run_id,
            ),
        )


async def test_temporal_operation_start_activity_raises_error(
    client: Client, env: WorkflowEnvironment
):
    if env.supports_time_skipping_v1:
        pytest.skip(
            "Standalone Nexus Operation tests don't work with time-skipping server"
        )

    task_queue = str(uuid.uuid4())
    endpoint_name = make_nexus_endpoint_name(task_queue)
    await env.create_nexus_endpoint(endpoint_name, task_queue)
    async with Worker(
        env.client,
        task_queue=task_queue,
        nexus_service_handlers=[TestServiceHandler()],
        activities=[raise_error_activity],
    ):
        nexus_client = client.create_nexus_client(TestService, endpoint_name)

        with pytest.raises(NexusOperationFailureError) as err:
            await nexus_client.execute_operation(
                TestService.error_activity,
                Input(value="test", task_queue=task_queue),
                id=str(uuid.uuid4()),
            )

        application_err = err.value.__cause__
        assert isinstance(application_err, temporalio.exceptions.ApplicationError)
        assert application_err.type == "test-activity-error-type"
        assert "test-activity-error-message" in str(application_err)
        assert application_err.__cause__ is None


async def test_temporal_operation_cancel_activity(
    client: Client, env: WorkflowEnvironment
):
    if env.supports_time_skipping_v1:
        pytest.skip(
            "Standalone Nexus Operation tests don't work with time-skipping server"
        )

    task_queue = str(uuid.uuid4())
    endpoint_name = make_nexus_endpoint_name(task_queue)
    await env.create_nexus_endpoint(endpoint_name, task_queue)
    async with Worker(
        env.client,
        task_queue=task_queue,
        nexus_service_handlers=[TestServiceHandler()],
        activities=[wait_for_cancel_activity],
    ):
        nexus_client = client.create_nexus_client(TestService, endpoint_name)

        activity_id = f"blocking-activity-{uuid.uuid4()}"
        op_handle = await nexus_client.start_operation(
            TestService.blocking_activity, activity_id, id=str(uuid.uuid4())
        )

        await op_handle.cancel()

        activity_handle = client.get_activity_handle(activity_id)

        async def check_cancelled():
            op_desc = await op_handle.describe()
            assert op_desc.status is NexusOperationExecutionStatus.CANCELED
            activity_desc = await activity_handle.describe()
            assert activity_desc.status is ActivityExecutionStatus.CANCELED

        await assert_eventually(check_cancelled)


async def test_customized_temporal_operation_cancel_activity(
    client: Client, env: WorkflowEnvironment
):
    if env.supports_time_skipping_v1:
        pytest.skip(
            "Standalone Nexus Operation tests don't work with time-skipping server"
        )

    task_queue = str(uuid.uuid4())
    endpoint_name = make_nexus_endpoint_name(task_queue)
    await env.create_nexus_endpoint(endpoint_name, task_queue)

    service_handler = TestServiceHandler()
    async with Worker(
        env.client,
        task_queue=task_queue,
        nexus_service_handlers=[service_handler],
        activities=[wait_for_cancel_activity],
    ):
        nexus_client = client.create_nexus_client(TestService, endpoint_name)

        activity_id = f"custom-cancel-activity-{uuid.uuid4()}"
        op_handle = await nexus_client.start_operation(
            TestService.custom_cancel_activity, activity_id, id=str(uuid.uuid4())
        )
        await service_handler.started_custom_cancel_activity.wait()

        await op_handle.cancel()

        activity_handle = client.get_activity_handle(activity_id)

        async def check_cancelled():
            assert service_handler.custom_cancel_activity_called.is_set()
            op_desc = await op_handle.describe()
            assert op_desc.status is NexusOperationExecutionStatus.CANCELED
            activity_desc = await activity_handle.describe()
            assert activity_desc.status is ActivityExecutionStatus.CANCELED

        await assert_eventually(check_cancelled)


async def test_temporal_operation_double_start_activity_raises_handler_err(
    client: Client, env: WorkflowEnvironment
):
    if env.supports_time_skipping_v1:
        pytest.skip(
            "Standalone Nexus Operation tests don't work with time-skipping server"
        )

    task_queue = str(uuid.uuid4())
    endpoint_name = make_nexus_endpoint_name(task_queue)
    await env.create_nexus_endpoint(endpoint_name, task_queue)
    async with Worker(
        env.client,
        task_queue=task_queue,
        nexus_service_handlers=[TestServiceHandler()],
        activities=[wait_for_cancel_activity],
    ):
        nexus_client = client.create_nexus_client(TestService, endpoint_name)

        with pytest.raises(NexusOperationFailureError) as err:
            await nexus_client.execute_operation(
                TestService.double_start_activity,
                Input(value="test", task_queue=task_queue),
                id=str(uuid.uuid4()),
            )

        assert isinstance(err.value.cause, nexusrpc.HandlerError)
        assert err.value.cause.type == HandlerErrorType.BAD_REQUEST
        assert (
            "Only one async operation can be started per operation handler invocation"
            in err.value.cause.message
        )


@dataclass
class TemporalOperationOverloadTestValue:
    value: int


@workflow.defn
class TemporalOperationOverloadTestWorkflow:
    @workflow.run
    async def run(
        self, input: TemporalOperationOverloadTestValue
    ) -> TemporalOperationOverloadTestValue:
        return TemporalOperationOverloadTestValue(value=input.value * 2)


@workflow.defn
class TemporalOperationOverloadTestWorkflowNoParam:
    @workflow.run
    async def run(self) -> TemporalOperationOverloadTestValue:
        return TemporalOperationOverloadTestValue(value=0)


@service_handler
class TemporalOperationOverloadTestServiceHandler:
    @nexus.temporal_operation
    async def no_param(
        self,
        client: nexus.TemporalNexusClient,
        _input: TemporalOperationOverloadTestValue,
    ) -> nexus.TemporalOperationResult[TemporalOperationOverloadTestValue]:
        return await client.start_workflow(
            TemporalOperationOverloadTestWorkflowNoParam.run,
            id=str(uuid.uuid4()),
        )

    @nexus.temporal_operation
    async def single_param(
        self,
        client: nexus.TemporalNexusClient,
        input: TemporalOperationOverloadTestValue,
    ) -> nexus.TemporalOperationResult[TemporalOperationOverloadTestValue]:
        return await client.start_workflow(
            TemporalOperationOverloadTestWorkflow.run,
            input,
            id=str(uuid.uuid4()),
        )

    @nexus.temporal_operation
    async def multi_param(
        self,
        client: nexus.TemporalNexusClient,
        input: TemporalOperationOverloadTestValue,
    ) -> nexus.TemporalOperationResult[TemporalOperationOverloadTestValue]:
        return await client.start_workflow(
            TemporalOperationOverloadTestWorkflow.run,
            args=[input],
            id=str(uuid.uuid4()),
        )

    @nexus.temporal_operation
    async def by_name(
        self,
        client: nexus.TemporalNexusClient,
        input: TemporalOperationOverloadTestValue,
    ) -> nexus.TemporalOperationResult[TemporalOperationOverloadTestValue]:
        return await client.start_workflow(
            "TemporalOperationOverloadTestWorkflow",
            input,
            id=str(uuid.uuid4()),
            result_type=TemporalOperationOverloadTestValue,
        )

    @nexus.temporal_operation
    async def by_name_multi_param(
        self,
        client: nexus.TemporalNexusClient,
        input: TemporalOperationOverloadTestValue,
    ) -> nexus.TemporalOperationResult[TemporalOperationOverloadTestValue]:
        return await client.start_workflow(
            "TemporalOperationOverloadTestWorkflow",
            args=[input],
            id=str(uuid.uuid4()),
            result_type=TemporalOperationOverloadTestValue,
        )


@workflow.defn
class TemporalOperationOverloadTestCallerWorkflow:
    @workflow.run
    async def run(
        self, op: str, input: TemporalOperationOverloadTestValue
    ) -> TemporalOperationOverloadTestValue:
        client = workflow.create_nexus_client(
            service=TemporalOperationOverloadTestServiceHandler,
            endpoint=make_nexus_endpoint_name(workflow.info().task_queue),
        )

        if op == "no_param":
            return await client.execute_operation(
                TemporalOperationOverloadTestServiceHandler.no_param, input
            )
        elif op == "single_param":
            return await client.execute_operation(
                TemporalOperationOverloadTestServiceHandler.single_param, input
            )
        elif op == "multi_param":
            return await client.execute_operation(
                TemporalOperationOverloadTestServiceHandler.multi_param, input
            )
        elif op == "by_name":
            return await client.execute_operation(
                TemporalOperationOverloadTestServiceHandler.by_name, input
            )
        elif op == "by_name_multi_param":
            return await client.execute_operation(
                TemporalOperationOverloadTestServiceHandler.by_name_multi_param, input
            )
        else:
            raise ValueError(f"Unknown op: {op}")


@pytest.mark.export_history(
    replay_factory=make_temporal_operation_overload_test_caller_workflow_history_replayer
)
@pytest.mark.parametrize(
    "op",
    [
        "no_param",
        "single_param",
        "multi_param",
        "by_name",
        "by_name_multi_param",
    ],
)
async def test_temporal_operation_overloads(
    client: Client, env: WorkflowEnvironment, op: str
):
    task_queue = str(uuid.uuid4())
    endpoint_name = make_nexus_endpoint_name(task_queue)
    await env.create_nexus_endpoint(endpoint_name, task_queue)
    async with Worker(
        client,
        task_queue=task_queue,
        workflows=[
            TemporalOperationOverloadTestCallerWorkflow,
            TemporalOperationOverloadTestWorkflow,
            TemporalOperationOverloadTestWorkflowNoParam,
        ],
        nexus_service_handlers=[TemporalOperationOverloadTestServiceHandler()],
    ):
        result = await client.execute_workflow(
            TemporalOperationOverloadTestCallerWorkflow.run,
            args=[op, TemporalOperationOverloadTestValue(value=2)],
            id=str(uuid.uuid4()),
            task_queue=task_queue,
        )
        assert result == (
            TemporalOperationOverloadTestValue(value=0)
            if op == "no_param"
            else TemporalOperationOverloadTestValue(value=4)
        )


@pytest.mark.export_history(replay_factory=make_echo_workflow_history_replayer)
async def test_temporal_operation_includes_token_in_callback(
    client: Client, env: WorkflowEnvironment
):
    task_queue = str(uuid.uuid4())
    endpoint_name = make_nexus_endpoint_name(task_queue)
    await env.create_nexus_endpoint(endpoint_name, task_queue)
    async with Worker(
        env.client,
        task_queue=task_queue,
        nexus_service_handlers=[TestServiceHandler()],
        workflows=[EchoWorkflow, EchoWorkflowCaller],
    ):
        input_value = f"test-{uuid.uuid4()}"
        wf_handle = await client.start_workflow(
            EchoWorkflowCaller.run,
            Input(value=input_value, task_queue=task_queue),
            task_queue=task_queue,
            id=str(uuid.uuid4()),
        )
        result = await wf_handle.result()
        assert result == input_value

        target_handle = client.get_workflow_handle(f"echo-{input_value}")

        desc = await target_handle.describe()
        token = desc.raw_description.callbacks[0].callback.nexus.header[
            "nexus-operation-token"
        ]

        expected_token = OperationToken(
            type=OperationTokenType.WORKFLOW,
            namespace=client.namespace,
            workflow_id=target_handle.id,
        ).encode()

        assert token == expected_token


@workflow.defn
class UpdateWorkflowCaller:
    """Simple caller workflow that triggers a workflow update via nexus op"""

    @workflow.run
    async def run(self, input: Input) -> str:
        client = workflow.create_nexus_client(
            service=TestService,
            endpoint=make_nexus_endpoint_name(input.task_queue),
        )
        op_handle = await client.start_operation(TestService.update_op, input)
        if input.expect_sync_response:
            if op_handle.operation_token:
                raise RuntimeError("unexpected operation token on a sync operation")
        else:
            if not op_handle.operation_token:
                raise RuntimeError(
                    "unexpected empty operation token on an async operation"
                )
        return await op_handle


@workflow.defn
class BadUpdateStageCaller:
    """Caller workflow for an update op that requests an unsupported update stage."""

    @workflow.run
    async def run(self, input: Input) -> str:
        client = workflow.create_nexus_client(
            service=TestService,
            endpoint=make_nexus_endpoint_name(input.task_queue),
        )
        return await client.execute_operation(TestService.bad_update_stage_op, input)


@workflow.defn
class UpdatableWorkflow:
    """Workflow that accepts updates and exits when it receives a specific status"""

    def __init__(self) -> None:
        self.order_status = "Pending"

    @workflow.run
    async def run(self) -> None:
        await workflow.wait_condition(lambda: self.order_status == "Completed")
        # some more order processing etc

    @workflow.update
    async def do_update(self, value: str) -> str:
        status = self.order_status
        await workflow.sleep(
            timedelta(seconds=1)
        )  # small sleep to ensure updates are async and backlinks are to STARTED events
        self.order_status = value
        update_result = f"Updated workflow status from {status} to {value}"
        return update_result


async def test_temporal_operation_includes_activity_token_in_callback(
    client: Client, env: WorkflowEnvironment
):
    if env.supports_time_skipping_v1:
        pytest.skip(
            "Standalone Nexus Operation tests don't work with time-skipping server"
        )
    task_queue = str(uuid.uuid4())
    endpoint_name = make_nexus_endpoint_name(task_queue)
    await env.create_nexus_endpoint(endpoint_name, task_queue)

    @service_handler
    class ActivityTokenHandler:
        @nexus.temporal_operation
        async def echo_activity(
            self,
            client: nexus.TemporalNexusClient,
            input: Input,
        ) -> nexus.TemporalOperationResult[str]:
            return await client.start_activity(
                echo_activity,
                input,
                id=input.value,
                start_to_close_timeout=timedelta(seconds=10),
                start_delay=timedelta(milliseconds=100),
            )

    async with Worker(
        client,
        task_queue=task_queue,
        nexus_service_handlers=[ActivityTokenHandler()],
        activities=[echo_activity],
    ):
        input_value = f"test-{uuid.uuid4()}"

        nexus_client = client.create_nexus_client(ActivityTokenHandler, endpoint_name)

        result = await nexus_client.execute_operation(
            ActivityTokenHandler.echo_activity,
            Input(value=input_value, task_queue=task_queue),
            id=str(uuid.uuid4()),
        )
        assert result == input_value

        activity_handle = client.get_activity_handle(input_value)

        desc = await activity_handle.describe()
        token = desc.raw_callbacks[0].info.callback.nexus.header[
            "nexus-operation-token"
        ]

        expected_token = OperationToken(
            type=OperationTokenType.ACTIVITY,
            namespace=client.namespace,
            activity_id=input_value,
        ).encode()

        assert token == expected_token
