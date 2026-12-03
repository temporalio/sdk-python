import logging
import uuid
from datetime import timedelta
from typing import Any

import nexusrpc
import opentelemetry.trace
import pytest
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from opentelemetry.trace import (
    get_tracer,
)

import temporalio._workflow_context
import temporalio.contrib.opentelemetry.workflow
import temporalio.worker
from temporalio import activity, nexus, workflow
from temporalio.api.common.v1 import WorkflowExecution
from temporalio.api.enums.v1 import EventType, ResetReapplyType
from temporalio.api.workflowservice.v1 import ResetWorkflowExecutionRequest
from temporalio.client import (
    Client,
    WorkflowFailureError,
    WorkflowQueryFailedError,
    WorkflowUpdateFailedError,
)
from temporalio.contrib.opentelemetry import OpenTelemetryPlugin, create_tracer_provider
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment

# Import the dump_spans function from the original opentelemetry test
from tests.contrib.opentelemetry.test_opentelemetry import dump_spans
from tests.helpers import assert_eventually, new_worker
from tests.helpers.nexus import make_nexus_endpoint_name


def make_otel_tracing_basic_replayer() -> temporalio.worker.Replayer:
    provider = create_tracer_provider()
    opentelemetry.trace.set_tracer_provider(provider)
    return temporalio.worker.Replayer(
        workflows=[BasicTraceWorkflow],
        plugins=[OpenTelemetryPlugin(add_temporal_spans=False)],
    )


def make_workflow_signal_with_start_propagates_trace_headers_replayer() -> (
    temporalio.worker.Replayer
):
    provider = create_tracer_provider()
    opentelemetry.trace.set_tracer_provider(provider)
    return temporalio.worker.Replayer(
        workflows=[SignalWithStartCallerWorkflow, SignalWithStartHeaderWorkflow],
        plugins=[OpenTelemetryPlugin(add_temporal_spans=True)],
    )


def make_opentelemetry_comprehensive_tracing_replayer() -> temporalio.worker.Replayer:
    provider = create_tracer_provider()
    opentelemetry.trace.set_tracer_provider(provider)
    return temporalio.worker.Replayer(
        workflows=[BasicTraceWorkflow, ComprehensiveWorkflow, SimpleNexusWorkflow],
        plugins=[OpenTelemetryPlugin(add_temporal_spans=True)],
    )


def make_otel_tracing_with_added_spans_replayer() -> temporalio.worker.Replayer:
    provider = create_tracer_provider()
    opentelemetry.trace.set_tracer_provider(provider)
    return temporalio.worker.Replayer(
        workflows=[BasicTraceWorkflow],
        plugins=[OpenTelemetryPlugin(add_temporal_spans=True)],
    )


def make_otel_tracing_workflow_task_failure_replayer() -> temporalio.worker.Replayer:
    provider = create_tracer_provider()
    opentelemetry.trace.set_tracer_provider(provider)
    return temporalio.worker.Replayer(
        workflows=[FailingTaskWorkflow],
        plugins=[OpenTelemetryPlugin(add_temporal_spans=True)],
    )


def make_otel_tracing_workflow_failure_replayer() -> temporalio.worker.Replayer:
    provider = create_tracer_provider()
    opentelemetry.trace.set_tracer_provider(provider)
    return temporalio.worker.Replayer(
        workflows=[FailingWorkflow],
        plugins=[OpenTelemetryPlugin(add_temporal_spans=True)],
    )


def make_otel_tracing_rejected_update_and_failed_query_replayer() -> (
    temporalio.worker.Replayer
):
    provider = create_tracer_provider()
    opentelemetry.trace.set_tracer_provider(provider)
    return temporalio.worker.Replayer(
        workflows=[RejectingHandlersWorkflow],
        plugins=[OpenTelemetryPlugin(add_temporal_spans=True)],
    )


def make_otel_tracing_reset_reapplied_update_span_id_replayer() -> (
    temporalio.worker.Replayer
):
    provider = create_tracer_provider()
    opentelemetry.trace.set_tracer_provider(provider)
    return temporalio.worker.Replayer(
        workflows=[ResetReapplyUpdateWorkflow],
        plugins=[OpenTelemetryPlugin(add_temporal_spans=True)],
    )


logger = logging.getLogger(__name__)


@activity.defn
async def simple_no_context_activity() -> str:
    with get_tracer(__name__).start_as_current_span("Activity"):
        pass
    return "success"


@workflow.defn
class SimpleNexusWorkflow:
    @workflow.run
    async def run(self, input: str) -> str:
        return f"nexus-result-{input}"


@nexusrpc.handler.service_handler
class ComprehensiveNexusService:
    @nexus.workflow_run_operation
    async def test_operation(
        self, ctx: nexus.WorkflowRunOperationContext, input: str
    ) -> nexus.WorkflowHandle[str]:
        return await ctx.start_workflow(
            SimpleNexusWorkflow.run,
            input,
            id=f"nexus-wf-{ctx.request_id}",
        )


@workflow.defn
class BasicTraceWorkflow:
    @workflow.run
    async def run(self):
        tracer = get_tracer(__name__)
        temporalio.contrib.opentelemetry.workflow.completed_span("Completed Span")
        with tracer.start_as_current_span("Hello World"):
            await workflow.execute_activity(
                simple_no_context_activity,
                start_to_close_timeout=timedelta(seconds=10),
            )
            await workflow.execute_activity(
                simple_no_context_activity,
                start_to_close_timeout=timedelta(seconds=10),
            )
            span = tracer.start_span("Not context")
            with tracer.start_as_current_span("Inner"):
                await workflow.execute_activity(
                    simple_no_context_activity,
                    start_to_close_timeout=timedelta(seconds=10),
                )
            span.end()
        return


@workflow.defn
class SignalWithStartHeaderWorkflow:
    def __init__(self) -> None:
        self._signaled = False

    @workflow.run
    async def run(self) -> bool:
        await workflow.wait_condition(lambda: self._signaled)
        return "_tracer-data" in workflow.info().headers

    @workflow.signal
    def notify(self) -> None:
        self._signaled = True


@workflow.defn
class SignalWithStartCallerWorkflow:
    @workflow.run
    async def run(self, target_id: str, task_queue: str) -> str:
        handle = await workflow.signal_with_start_workflow(
            SignalWithStartHeaderWorkflow.run,
            id=target_id,
            task_queue=task_queue,
            signal=SignalWithStartHeaderWorkflow.notify,
        )
        return handle.id


@pytest.mark.export_history(replay_factory=make_otel_tracing_basic_replayer)
async def test_otel_tracing_basic(client: Client, reset_otel_tracer_provider: Any):  # type: ignore[reportUnusedParameter]
    exporter = InMemorySpanExporter()
    provider = create_tracer_provider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    opentelemetry.trace.set_tracer_provider(provider)

    new_config = client.config()
    new_config["plugins"] = [OpenTelemetryPlugin()]
    new_client = Client(**new_config)

    async with new_worker(
        new_client,
        BasicTraceWorkflow,
        activities=[simple_no_context_activity],
        max_cached_workflows=0,
    ) as worker:
        tracer = get_tracer(__name__)

        with tracer.start_as_current_span("Research workflow"):
            workflow_handle = await new_client.start_workflow(
                BasicTraceWorkflow.run,
                id=f"research-workflow-{uuid.uuid4()}",
                task_queue=worker.task_queue,
                execution_timeout=timedelta(seconds=120),
            )
            await workflow_handle.result()

    spans = exporter.get_finished_spans()

    expected_hierarchy = [
        "Research workflow",
        "  Completed Span",
        "  Hello World",
        "    Activity",
        "    Activity",
        "    Inner",
        "      Activity",
        "    Not context",
    ]

    # Verify the span hierarchy matches expectations
    actual_hierarchy = dump_spans(spans, with_attributes=False)
    assert actual_hierarchy == expected_hierarchy, (
        f"Span hierarchy mismatch.\nExpected:\n{expected_hierarchy}\nActual:\n{actual_hierarchy}"
    )


@pytest.mark.export_history(
    replay_factory=make_workflow_signal_with_start_propagates_trace_headers_replayer
)
@pytest.mark.requires_local_server
async def test_workflow_signal_with_start_propagates_trace_headers(
    client: Client,
    env: WorkflowEnvironment,
    reset_otel_tracer_provider: Any,  # type: ignore[reportUnusedParameter]
):
    if env.supports_time_skipping_v1:
        pytest.skip("Nexus tests don't work with the Java test server")
    exporter = InMemorySpanExporter()
    provider = create_tracer_provider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    opentelemetry.trace.set_tracer_provider(provider)
    config = client.config()
    config["plugins"] = [OpenTelemetryPlugin(add_temporal_spans=True)]
    client = Client(**config)

    async with new_worker(
        client, SignalWithStartCallerWorkflow, SignalWithStartHeaderWorkflow
    ) as worker:
        target_id = f"signal-with-start-target-{uuid.uuid4()}"
        with get_tracer(__name__).start_as_current_span("signal-with-start"):
            caller = await client.start_workflow(
                SignalWithStartCallerWorkflow.run,
                args=[target_id, worker.task_queue],
                id=f"signal-with-start-caller-{uuid.uuid4()}",
                task_queue=worker.task_queue,
                execution_timeout=timedelta(seconds=3),
            )
            assert await caller.result() == target_id
        assert await client.get_workflow_handle(target_id).result() is True
    assert any(
        span.name == "SignalWithStartWorkflow" for span in exporter.get_finished_spans()
    )


@workflow.defn
class ComprehensiveWorkflow:
    def __init__(self) -> None:
        self._signal_count = 0
        self._update_completed = False
        self._nexus_result: str = ""

    @workflow.run
    async def run(self, actions: list[str]) -> dict[str, str]:
        results = {}
        tracer = get_tracer(__name__)
        with tracer.start_as_current_span("MainWorkflow"):
            for action in actions:
                if action == "activity":
                    with tracer.start_as_current_span("ActivitySection"):
                        result = await workflow.execute_activity(
                            simple_no_context_activity,
                            start_to_close_timeout=timedelta(seconds=10),
                        )
                        results["activity"] = result

                elif action == "local_activity":
                    with tracer.start_as_current_span("LocalActivitySection"):
                        result = await workflow.execute_local_activity(
                            simple_no_context_activity,
                            start_to_close_timeout=timedelta(seconds=10),
                        )
                        results["local_activity"] = result

                elif action == "child_workflow":
                    with tracer.start_as_current_span("ChildWorkflowSection"):
                        child_handle = await workflow.start_child_workflow(
                            BasicTraceWorkflow.run,
                            id=f"child-{workflow.info().workflow_id}",
                        )

                        await child_handle
                        results["child_workflow"] = "completed"

                elif action == "timer":
                    with tracer.start_as_current_span("TimerSection"):
                        await workflow.sleep(0.01)
                        results["timer"] = "completed"

                elif action == "wait_signal":
                    with tracer.start_as_current_span("WaitSignalSection"):
                        await workflow.wait_condition(lambda: self._signal_count > 0)
                        results["wait_signal"] = (
                            f"received_{self._signal_count}_signals"
                        )

                elif action == "wait_update":
                    with tracer.start_as_current_span("WaitUpdateSection"):
                        await workflow.wait_condition(lambda: self._update_completed)
                        results["wait_update"] = "update_received"

                elif action == "nexus":
                    with tracer.start_as_current_span("NexusSection"):
                        nexus_client = workflow.create_nexus_client(
                            endpoint=make_nexus_endpoint_name(
                                workflow.info().task_queue
                            ),
                            service=ComprehensiveNexusService,
                        )
                        nexus_handle = await nexus_client.start_operation(
                            operation=ComprehensiveNexusService.test_operation,
                            input="test-input",
                        )
                        nexus_result = await nexus_handle
                        results["nexus"] = nexus_result

                elif action == "continue_as_new":
                    with tracer.start_as_current_span("ContinueAsNewSection"):
                        if (
                            len(results) > 0
                        ):  # Only continue as new if we've done some work
                            workflow.continue_as_new(
                                []
                            )  # Empty actions to finish quickly
                        results["continue_as_new"] = "prepared"

        return results

    @workflow.query
    def get_status(self) -> dict[str, Any]:
        return {
            "signal_count": self._signal_count,
            "update_completed": self._update_completed,
        }

    @workflow.signal
    def notify(self, message: str) -> None:  # type: ignore[reportUnusedParameter]
        self._signal_count += 1

    @workflow.update
    def update_status(self, status: str) -> str:
        self._update_completed = True
        return f"updated_to_{status}"

    @update_status.validator
    def validate_update_status(self, status: str) -> None:
        if not status:
            raise ValueError("Status cannot be empty")


@pytest.mark.export_history(
    replay_factory=make_opentelemetry_comprehensive_tracing_replayer
)
@pytest.mark.requires_local_server
async def test_opentelemetry_comprehensive_tracing(
    client: Client,
    env: WorkflowEnvironment,
    reset_otel_tracer_provider: Any,  # type: ignore[reportUnusedParameter]
):
    """Test OpenTelemetry v2 integration across all workflow operations."""
    if env.supports_time_skipping_v1:
        pytest.skip("Fails on java test server.")

    exporter = InMemorySpanExporter()
    provider = create_tracer_provider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    opentelemetry.trace.set_tracer_provider(provider)

    new_config = client.config()
    new_config["plugins"] = [OpenTelemetryPlugin(add_temporal_spans=True)]
    new_client = Client(**new_config)

    async with new_worker(
        new_client,
        ComprehensiveWorkflow,
        BasicTraceWorkflow,  # For child workflow
        SimpleNexusWorkflow,  # For Nexus operation
        activities=[simple_no_context_activity],
        nexus_service_handlers=[ComprehensiveNexusService()],
        max_cached_workflows=0,
    ) as worker:
        # Create Nexus endpoint for this task queue
        await env.create_nexus_endpoint(
            make_nexus_endpoint_name(worker.task_queue), worker.task_queue
        )

        with get_tracer(__name__).start_as_current_span("ComprehensiveTest") as span:
            span.set_attribute("test.type", "comprehensive")

            # Start workflow with various actions
            workflow_handle = await new_client.start_workflow(
                ComprehensiveWorkflow.run,
                [
                    "activity",
                    "local_activity",
                    "child_workflow",
                    "timer",
                    "nexus",
                    "wait_signal",
                    "wait_update",
                ],
                id=f"comprehensive-workflow-{uuid.uuid4()}",
                task_queue=worker.task_queue,
                execution_timeout=timedelta(seconds=120),
            )

            logger.info(f"Comprehensive workflow query")

            # Test query
            status = await workflow_handle.query(ComprehensiveWorkflow.get_status)
            assert status["signal_count"] == 0

            logger.info(f"Comprehensive workflow signal")

            # Test signal
            await workflow_handle.signal(ComprehensiveWorkflow.notify, "test-signal-1")
            await workflow_handle.signal(ComprehensiveWorkflow.notify, "test-signal-2")

            logger.info(f"Comprehensive workflow update")

            # Test update
            update_result = await workflow_handle.execute_update(
                ComprehensiveWorkflow.update_status, "active"
            )
            assert update_result == "updated_to_active"

            logger.info(f"Comprehensive workflow get result")

            # Get final result
            result = await workflow_handle.result()

            # Verify results
            expected_keys = {
                "activity",
                "local_activity",
                "child_workflow",
                "timer",
                "nexus",
                "wait_signal",
                "wait_update",
            }
            assert all(key in result for key in expected_keys)
            assert result["activity"] == "success"
            assert result["local_activity"] == "success"
            assert result["child_workflow"] == "completed"
            assert result["timer"] == "completed"
            assert result["nexus"] == "nexus-result-test-input"
            assert result["wait_signal"] == "received_2_signals"
            assert result["wait_update"] == "update_received"

    spans = exporter.get_finished_spans()

    # Note: Even though we call signal twice, dump_spans() deduplicates signal spans
    # as they "can duplicate in rare situations" according to the original test

    expected_hierarchy = [
        "ComprehensiveTest",
        "  StartWorkflow:ComprehensiveWorkflow",
        "    RunWorkflow:ComprehensiveWorkflow",
        "      MainWorkflow",
        "        ActivitySection",
        "          StartActivity:simple_no_context_activity",
        "            RunActivity:simple_no_context_activity",
        "              Activity",
        "        LocalActivitySection",
        "          StartActivity:simple_no_context_activity",
        "            RunActivity:simple_no_context_activity",
        "              Activity",
        "        ChildWorkflowSection",
        "          StartChildWorkflow:BasicTraceWorkflow",
        "            RunWorkflow:BasicTraceWorkflow",
        "              Completed Span",
        "              Hello World",
        "                StartActivity:simple_no_context_activity",
        "                  RunActivity:simple_no_context_activity",
        "                    Activity",
        "                StartActivity:simple_no_context_activity",
        "                  RunActivity:simple_no_context_activity",
        "                    Activity",
        "                Inner",
        "                  StartActivity:simple_no_context_activity",
        "                    RunActivity:simple_no_context_activity",
        "                      Activity",
        "                Not context",
        "        TimerSection",
        "        NexusSection",
        "          StartNexusOperation:ComprehensiveNexusService/test_operation",
        "            RunStartNexusOperationHandler:ComprehensiveNexusService/test_operation",
        "              StartWorkflow:SimpleNexusWorkflow",
        "                RunWorkflow:SimpleNexusWorkflow",
        "        WaitSignalSection",
        "        WaitUpdateSection",
        "  QueryWorkflow:get_status",
        "    HandleQuery:get_status",
        "  SignalWorkflow:notify",
        "    HandleSignal:notify",
        "  StartWorkflowUpdate:update_status",
        "    ValidateUpdate:update_status",
        "    HandleUpdate:update_status",
    ]

    # Verify the span hierarchy matches expectations
    actual_hierarchy = dump_spans(spans, with_attributes=False)
    assert actual_hierarchy == expected_hierarchy, (
        f"Span hierarchy mismatch.\nExpected:\n{expected_hierarchy}\nActual:\n{actual_hierarchy}"
    )


@pytest.mark.export_history(replay_factory=make_otel_tracing_with_added_spans_replayer)
async def test_otel_tracing_with_added_spans(
    client: Client,
    reset_otel_tracer_provider: Any,  # type: ignore[reportUnusedParameter]
):
    exporter = InMemorySpanExporter()
    provider = create_tracer_provider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    opentelemetry.trace.set_tracer_provider(provider)

    plugin = OpenTelemetryPlugin(add_temporal_spans=True)
    new_config = client.config()
    new_config["plugins"] = [plugin]
    new_client = Client(**new_config)

    async with new_worker(
        new_client,
        BasicTraceWorkflow,
        activities=[simple_no_context_activity],
        max_cached_workflows=0,
    ) as worker:
        with get_tracer(__name__).start_as_current_span("Research workflow"):
            workflow_handle = await new_client.start_workflow(
                BasicTraceWorkflow.run,
                id=f"research-workflow-{uuid.uuid4()}",
                task_queue=worker.task_queue,
                execution_timeout=timedelta(seconds=120),
            )
            await workflow_handle.result()

    spans = exporter.get_finished_spans()

    expected_hierarchy = [
        "Research workflow",
        "  StartWorkflow:BasicTraceWorkflow",
        "    RunWorkflow:BasicTraceWorkflow",
        "      Completed Span",
        "      Hello World",
        "        StartActivity:simple_no_context_activity",
        "          RunActivity:simple_no_context_activity",
        "            Activity",
        "        StartActivity:simple_no_context_activity",
        "          RunActivity:simple_no_context_activity",
        "            Activity",
        "        Inner",
        "          StartActivity:simple_no_context_activity",
        "            RunActivity:simple_no_context_activity",
        "              Activity",
        "        Not context",
    ]

    # Verify the span hierarchy matches expectations
    actual_hierarchy = dump_spans(spans, with_attributes=False)
    assert actual_hierarchy == expected_hierarchy, (
        f"Span hierarchy mismatch.\nExpected:\n{expected_hierarchy}\nActual:\n{actual_hierarchy}"
    )


task_fail_once_workflow_has_failed = False


@workflow.defn(sandboxed=False)
class FailingTaskWorkflow:
    @workflow.run
    async def run(self):
        tracer = get_tracer(__name__)
        with tracer.start_as_current_span("FailingWorkflowSpan"):
            with tracer.start_as_current_span("FailingWorkflow CompletedSpan"):
                pass
            global task_fail_once_workflow_has_failed
            if not task_fail_once_workflow_has_failed:
                task_fail_once_workflow_has_failed = True
                raise RuntimeError("Intentional workflow task failure")
            task_fail_once_workflow_has_failed = False

        return


@pytest.mark.export_history(
    replay_factory=make_otel_tracing_workflow_task_failure_replayer
)
async def test_otel_tracing_workflow_task_failure(
    client: Client,
    reset_otel_tracer_provider: Any,  # type: ignore[reportUnusedParameter]
):
    """Test OpenTelemetry behavior when a workflow task fails."""
    exporter = InMemorySpanExporter()
    provider = create_tracer_provider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    opentelemetry.trace.set_tracer_provider(provider)

    new_config = client.config()
    new_config["plugins"] = [OpenTelemetryPlugin(add_temporal_spans=True)]
    new_client = Client(**new_config)

    async with new_worker(
        new_client,
        FailingTaskWorkflow,
        max_cached_workflows=0,
    ) as worker:
        with get_tracer(__name__).start_as_current_span("FailingWorkflowTest"):
            workflow_handle = await new_client.start_workflow(
                FailingTaskWorkflow.run,
                id=f"failing-workflow-{uuid.uuid4()}",
                task_queue=worker.task_queue,
                execution_timeout=timedelta(seconds=30),
            )

            await workflow_handle.result()

    spans = exporter.get_finished_spans()

    # Verify the span hierarchy includes the failure, but only once
    # Spans which completed during the failed task will duplicate
    expected_hierarchy = [
        "FailingWorkflowTest",
        "  StartWorkflow:FailingTaskWorkflow",
        "    RunWorkflow:FailingTaskWorkflow",
        "      FailingWorkflowSpan",
        "        FailingWorkflow CompletedSpan",
        "        FailingWorkflow CompletedSpan",
    ]

    actual_hierarchy = dump_spans(spans, with_attributes=False)
    assert actual_hierarchy == expected_hierarchy, (
        f"Span hierarchy mismatch.\nExpected:\n{expected_hierarchy}\nActual:\n{actual_hierarchy}"
    )


@workflow.defn
class FailingWorkflow:
    @workflow.run
    async def run(self):
        tracer = get_tracer(__name__)
        with tracer.start_as_current_span("FailingWorkflowSpan"):
            raise ApplicationError("Intentional workflow failure", non_retryable=True)


@pytest.mark.export_history(replay_factory=make_otel_tracing_workflow_failure_replayer)
async def test_otel_tracing_workflow_failure(
    client: Client,
    reset_otel_tracer_provider: Any,  # type: ignore[reportUnusedParameter]
):
    """Test OpenTelemetry behavior when a workflow task fails."""
    exporter = InMemorySpanExporter()
    provider = create_tracer_provider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    opentelemetry.trace.set_tracer_provider(provider)

    new_config = client.config()
    new_config["plugins"] = [OpenTelemetryPlugin(add_temporal_spans=True)]
    new_client = Client(**new_config)

    async with new_worker(
        new_client,
        FailingWorkflow,
        max_cached_workflows=0,
    ) as worker:
        with get_tracer(__name__).start_as_current_span("FailingWorkflowTest"):
            workflow_handle = await new_client.start_workflow(
                FailingWorkflow.run,
                id=f"failing-workflow-{uuid.uuid4()}",
                task_queue=worker.task_queue,
                execution_timeout=timedelta(seconds=30),
            )

            with pytest.raises(WorkflowFailureError):
                await workflow_handle.result()

    spans = exporter.get_finished_spans()

    # Verify the span hierarchy includes the failure when it fails the whole workflow
    expected_hierarchy = [
        "FailingWorkflowTest",
        "  StartWorkflow:FailingWorkflow",
        "    RunWorkflow:FailingWorkflow",
        "      FailingWorkflowSpan",
    ]

    actual_hierarchy = dump_spans(spans, with_attributes=False)
    assert actual_hierarchy == expected_hierarchy, (
        f"Span hierarchy mismatch.\nExpected:\n{expected_hierarchy}\nActual:\n{actual_hierarchy}"
    )


async def test_otel_standalone_activity_tracing(
    client: Client,
    env: WorkflowEnvironment,
    reset_otel_tracer_provider: Any,  # type: ignore[reportUnusedParameter]
):
    if env.supports_time_skipping_v1:
        pytest.skip(
            "Java test server: https://github.com/temporalio/sdk-java/issues/2741"
        )
    exporter = InMemorySpanExporter()
    provider = create_tracer_provider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    opentelemetry.trace.set_tracer_provider(provider)

    new_config = client.config()
    new_config["plugins"] = [OpenTelemetryPlugin(add_temporal_spans=True)]
    new_client = Client(**new_config)

    activity_id = f"activity_{uuid.uuid4()}"
    async with new_worker(
        new_client,
        activities=[simple_no_context_activity],
    ) as worker:
        handle = await new_client.start_activity(
            simple_no_context_activity,
            id=activity_id,
            task_queue=worker.task_queue,
            schedule_to_close_timeout=timedelta(seconds=10),
        )
        await handle.result()

    finished_spans = exporter.get_finished_spans()
    assert dump_spans(finished_spans, with_attributes=False) == [
        "StartActivity:simple_no_context_activity",
        "  RunActivity:simple_no_context_activity",
        "    Activity",
    ]
    start_activity_span = next(
        s
        for s in finished_spans
        if s.name == "StartActivity:simple_no_context_activity"
        and s.attributes is not None
        and s.attributes.get("temporalActivityID") == activity_id
    )
    assert start_activity_span.attributes is not None
    assert (
        start_activity_span.attributes["temporalActivityType"]
        == "simple_no_context_activity"
    )


def test_replay_safe_span_delegates_extra_attributes():
    """Test that _ReplaySafeSpan delegates attribute access to the underlying span.

    Concrete span implementations (e.g. opentelemetry.sdk.trace.Span) expose
    attributes beyond the Span ABC such as .attributes, .name, .kind, and
    .resource. _ReplaySafeSpan must forward these so that instrumentation
    libraries that rely on them work correctly.
    """
    from opentelemetry.sdk.trace import TracerProvider as SdkTracerProvider

    from temporalio.contrib.opentelemetry._tracer_provider import _ReplaySafeSpan

    provider = SdkTracerProvider()
    tracer = provider.get_tracer("test")
    inner_span = tracer.start_span("test-span")

    wrapper = _ReplaySafeSpan(inner_span)

    # These properties exist on the SDK span but not on the Span ABC
    assert wrapper.name == "test-span"
    assert wrapper.kind is not None
    assert wrapper.resource is not None
    assert wrapper.attributes is not None or wrapper.attributes == {}

    # Verify that AttributeError is still raised for truly missing attributes
    with pytest.raises(AttributeError):
        _ = wrapper.nonexistent_attribute_xyz

    inner_span.end()


@workflow.defn
class RejectingHandlersWorkflow:
    def __init__(self) -> None:
        self._value: int | None = None

    @workflow.run
    async def run(self) -> int | None:
        await workflow.wait_condition(lambda: self._value is not None)
        return self._value

    @workflow.update
    def set_value(self, value: int) -> None:
        self._value = value

    @set_value.validator
    def validate_set_value(self, value: int) -> None:
        if value < 0:
            raise ValueError("value must not be negative")

    @workflow.query
    def failing_query(self) -> str:
        raise ValueError("query failed")


@pytest.mark.export_history(
    replay_factory=make_otel_tracing_rejected_update_and_failed_query_replayer
)
async def test_otel_tracing_rejected_update_and_failed_query(
    client: Client,
    reset_otel_tracer_provider: Any,  # type: ignore[reportUnusedParameter]
):
    exporter = InMemorySpanExporter()
    provider = create_tracer_provider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    opentelemetry.trace.set_tracer_provider(provider)

    new_config = client.config()
    new_config["plugins"] = [OpenTelemetryPlugin(add_temporal_spans=True)]
    new_client = Client(**new_config)

    async with new_worker(new_client, RejectingHandlersWorkflow) as worker:
        handle = await new_client.start_workflow(
            RejectingHandlersWorkflow.run,
            id=f"rejecting-handlers-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        with pytest.raises(WorkflowUpdateFailedError):
            await handle.execute_update(RejectingHandlersWorkflow.set_value, -1)
        with pytest.raises(WorkflowQueryFailedError):
            await handle.query(RejectingHandlersWorkflow.failing_query)
        await handle.execute_update(RejectingHandlersWorkflow.set_value, 1)
        assert await handle.result() == 1

    spans = exporter.get_finished_spans()

    # The rejected update and the failed query are still traced
    expected_hierarchy = [
        "StartWorkflow:RejectingHandlersWorkflow",
        "  RunWorkflow:RejectingHandlersWorkflow",
        "StartWorkflowUpdate:set_value",
        "  ValidateUpdate:set_value",
        "QueryWorkflow:failing_query",
        "  HandleQuery:failing_query",
        "StartWorkflowUpdate:set_value",
        "  ValidateUpdate:set_value",
        "  HandleUpdate:set_value",
    ]
    actual_hierarchy = dump_spans(spans, with_attributes=False)
    assert actual_hierarchy == expected_hierarchy, (
        f"Span hierarchy mismatch.\nExpected:\n{expected_hierarchy}\nActual:\n{actual_hierarchy}"
    )
    failed_spans = [
        span
        for span in spans
        if span.name in ("ValidateUpdate:set_value", "HandleQuery:failing_query")
        and span.status.status_code == opentelemetry.trace.StatusCode.ERROR
    ]
    assert len(failed_spans) == 2


@workflow.defn
class ResetReapplyUpdateWorkflow:
    def __init__(self) -> None:
        self._approved = False

    @workflow.run
    async def run(self) -> str:
        await workflow.execute_activity(
            simple_no_context_activity, start_to_close_timeout=timedelta(seconds=10)
        )
        await workflow.wait_condition(lambda: self._approved)
        return "done"

    @workflow.update
    async def approve(self) -> None:
        self._approved = True


@pytest.mark.export_history(
    replay_factory=make_otel_tracing_reset_reapplied_update_span_id_replayer
)
async def test_otel_tracing_reset_reapplied_update_span_id(
    client: Client,
    env: WorkflowEnvironment,
    reset_otel_tracer_provider: Any,  # type: ignore[reportUnusedParameter]
):
    """A reapplied update after a reset must not reuse another span's ID.

    The random seed update arrives in the same activation as the reapplied
    update, so the handler must only run once the new seed is applied.
    """
    if env.supports_time_skipping_v1:
        pytest.skip("Java test server doesn't support reset")

    exporter = InMemorySpanExporter()
    provider = create_tracer_provider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    opentelemetry.trace.set_tracer_provider(provider)

    new_config = client.config()
    new_config["plugins"] = [OpenTelemetryPlugin(add_temporal_spans=True)]
    new_client = Client(**new_config)

    worker = new_worker(
        new_client,
        ResetReapplyUpdateWorkflow,
        activities=[simple_no_context_activity],
        max_cached_workflows=0,
    )
    worker._set_default_workflow_logic_flag(
        temporalio._workflow_context._WorkflowLogicFlag.PROCESS_WORKFLOW_ACTIVATION_JOBS_AS_SINGLE_BATCH,
        enabled=True,
    )
    async with worker:
        handle = await new_client.start_workflow(
            ResetReapplyUpdateWorkflow.run,
            id=f"otel-reset-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )

        # Let the first workflow task complete before sending the update so the
        # original run handles the update in a later task.
        async def first_task_completed() -> int:
            async for event in handle.fetch_history_events():
                if event.event_type is EventType.EVENT_TYPE_WORKFLOW_TASK_COMPLETED:
                    return event.event_id
            raise AssertionError("First workflow task has not completed")

        reset_point = await assert_eventually(first_task_completed)
        await handle.execute_update(ResetReapplyUpdateWorkflow.approve)
        assert await handle.result() == "done"

        # Reset to the first workflow task, reapplying the update.
        await new_client.workflow_service.reset_workflow_execution(
            ResetWorkflowExecutionRequest(
                namespace=new_client.namespace,
                workflow_execution=WorkflowExecution(workflow_id=handle.id),
                reason="test",
                reset_reapply_type=ResetReapplyType.RESET_REAPPLY_TYPE_ALL_ELIGIBLE,
                request_id=str(uuid.uuid4()),
                workflow_task_finish_event_id=reset_point,
            )
        )
        assert await new_client.get_workflow_handle(handle.id).result() == "done"

    spans = exporter.get_finished_spans()
    assert [span.name for span in spans].count("HandleUpdate:approve") == 2
    names_by_span_id: dict[int, set[str]] = {}
    for span in spans:
        assert span.context is not None
        names_by_span_id.setdefault(span.context.span_id, set()).add(span.name)
    shared = {k: v for k, v in names_by_span_id.items() if len(v) > 1}
    assert not shared, f"different spans share a span ID: {shared}"
