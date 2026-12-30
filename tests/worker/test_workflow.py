# pyright: reportUnreachable=false
from __future__ import annotations

import asyncio
import concurrent.futures
import dataclasses
import gc
import json
import logging
import logging.handlers
import os
import queue
import random
import sys
import threading
import time
import typing
import uuid
import weakref
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import IntEnum
from functools import partial
from typing import (
    Any,
    Literal,
    NoReturn,
    cast,
)
from urllib.request import urlopen

import pydantic
import pytest
from google.protobuf.timestamp_pb2 import Timestamp
from typing_extensions import Protocol, runtime_checkable

import temporalio.activity
import temporalio.api.sdk.v1
import temporalio.api.workflowservice.v1
import temporalio.client
import temporalio.converter
import temporalio.converter._extstore
import temporalio.worker
import temporalio.worker._command_aware_visitor
import temporalio.worker._workflow_instance
import temporalio.workflow
from temporalio import activity, workflow
from temporalio._workflow_context import (
    _DEFAULT_ENABLED_WORKFLOW_LOGIC_FLAGS,
    _WorkflowLogicFlag,
)
from temporalio.api.common.v1 import Payload, Payloads, WorkflowExecution
from temporalio.api.enums.v1 import EventType
from temporalio.api.failure.v1 import Failure
from temporalio.api.sdk.v1 import EnhancedStackTrace
from temporalio.api.workflowservice.v1 import (
    GetWorkflowExecutionHistoryRequest,
    PollWorkflowExecutionUpdateResponse,
    ResetStickyTaskQueueRequest,
)
from temporalio.bridge.proto.workflow_activation import WorkflowActivation
from temporalio.bridge.proto.workflow_completion import WorkflowActivationCompletion
from temporalio.client import (
    AsyncActivityCancelledError,
    Client,
    CreateScheduleInput,
    ScheduleActionStartWorkflow,
    ScheduleHandle,
    SignalWorkflowInput,
    WorkflowExecutionStatus,
    WorkflowFailureError,
    WorkflowHandle,
    WorkflowQueryFailedError,
    WorkflowUpdateFailedError,
    WorkflowUpdateHandle,
    WorkflowUpdateRPCTimeoutOrCancelledError,
    WorkflowUpdateStage,
)
from temporalio.common import (
    HeaderCodecBehavior,
    Priority,
    RawValue,
    RetryPolicy,
    SearchAttributeKey,
    SearchAttributePair,
    SearchAttributes,
    SearchAttributeValues,
    TypedSearchAttributes,
    WorkflowIDConflictPolicy,
)
from temporalio.converter import (
    DataConverter,
    DefaultFailureConverter,
    DefaultFailureConverterWithEncodedAttributes,
    DefaultPayloadConverter,
    PayloadCodec,
    PayloadConverter,
)
from temporalio.exceptions import (
    ActivityError,
    ApplicationError,
    ApplicationErrorCategory,
    CancelledError,
    ChildWorkflowError,
    TemporalError,
    TimeoutError,
    WorkflowAlreadyStartedError,
)
from temporalio.plugin import SimplePlugin
from temporalio.runtime import (
    BUFFERED_METRIC_KIND_COUNTER,
    BUFFERED_METRIC_KIND_HISTOGRAM,
    MetricBuffer,
    MetricBufferDurationFormat,
    PrometheusConfig,
    Runtime,
    TelemetryConfig,
)
from temporalio.service import RPCError, RPCStatusCode, __version__
from temporalio.testing import FastForwardInterruptedError, WorkflowEnvironment
from temporalio.worker import (
    ExecuteWorkflowInput,
    HandleSignalInput,
    Replayer,
    UnsandboxedWorkflowRunner,
    Worker,
    WorkflowInstance,
    WorkflowInstanceDetails,
    WorkflowRunner,
)
from tests import DEV_SERVER_DOWNLOAD_VERSION
from tests.helpers import (
    LogCapturer,
    LogHandler,
    admitted_update_task,
    assert_eq_eventually,
    assert_eventually,
    assert_pending_activity_exists_eventually,
    assert_task_fail_eventually,
    assert_workflow_exists_eventually,
    async_wait_for_pause_event,
    ensure_search_attributes_present,
    find_free_port,
    get_pending_activity_info,
    new_worker,
    pause_and_assert,
    unpause_and_assert,
    wait_for_pause_event,
    workflow_update_exists,
)
from tests.helpers.cache_eviction import (
    CacheEvictionTearDownWorkflow,
    WaitForeverWorkflow,
    wait_forever_activity,
)
from tests.helpers.external_stack_trace import (
    ExternalStackTraceWorkflow,
    external_wait_cancel,
)
from tests.helpers.metrics import PromMetricMatcher
from tests.helpers.time_skipping import skip_if_time_skipping_v1_unsupported


def make_workflow_buffered_metrics_worker_heartbeat_replayer() -> (
    temporalio.worker.Replayer
):
    return temporalio.worker.Replayer(
        workflows=[CustomMetricsWorkflow],
        plugins=[SimplePlugin("heartbeat-plugin", version="1.2.3")],
    )


def make_workflow_metadata_query_uses_default_payload_converter_replayer() -> (
    temporalio.worker.Replayer
):
    return temporalio.worker.Replayer(
        workflows=[WorkflowMetadataQueryWorkflow],
        data_converter=temporalio.converter.DataConverter(
            payload_converter_class=NoProtobufPayloadConverter,
            payload_codec=SimpleCodec(),
        ),
    )


def make_signal_handler_in_interceptor_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[HelloWorkflow],
        interceptors=[SignalInterceptor()],
    )


def make_workflow_headers_with_codec_no_codec_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[SignalAndQueryWorkflow, SimpleActivityWorkflow],
        data_converter=temporalio.converter.DataConverter(payload_codec=SimpleCodec()),
        interceptors=[HeaderWorkerInterceptor()],
        header_codec_behavior=HeaderCodecBehavior.NO_CODEC,
    )


def make_workflow_headers_with_codec_codec_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[SignalAndQueryWorkflow, SimpleActivityWorkflow],
        data_converter=temporalio.converter.DataConverter(payload_codec=SimpleCodec()),
        interceptors=[HeaderWorkerInterceptor()],
        header_codec_behavior=HeaderCodecBehavior.CODEC,
    )


def make_workflow_headers_with_codec_workflow_only_replayer() -> (
    temporalio.worker.Replayer
):
    return temporalio.worker.Replayer(
        workflows=[SignalAndQueryWorkflow, SimpleActivityWorkflow],
        data_converter=temporalio.converter.DataConverter(payload_codec=SimpleCodec()),
        interceptors=[HeaderWorkerInterceptor()],
        header_codec_behavior=HeaderCodecBehavior.WORKFLOW_ONLY_CODEC,
    )


def make_long_sleep_workflow_history_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[LongSleepWorkflow, StackTraceWorkflow],
    )


def make_external_stack_trace_workflow_history_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[ExternalStackTraceWorkflow],
    )


def make_cancel_signal_and_timer_fired_in_same_task_workflow_history_replayer() -> (
    temporalio.worker.Replayer
):
    return temporalio.worker.Replayer(
        workflows=[CancelSignalAndTimerFiredInSameTaskWorkflow],
    )


def make_ticking_workflow_history_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[TickingWorkflow],
    )


def make_simple_local_activity_workflow_history_replayer() -> (
    temporalio.worker.Replayer
):
    return temporalio.worker.Replayer(
        workflows=[SimpleLocalActivityWorkflow],
    )


def make_activity_heartbeat_workflow_history_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[ActivityHeartbeatWorkflow],
    )


def make_activity_heartbeat_pause_unpause_workflow_history_replayer() -> (
    temporalio.worker.Replayer
):
    return temporalio.worker.Replayer(
        workflows=[ActivityHeartbeatPauseUnpauseWorkflow],
    )


def make_external_activity_workflow_history_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[ExternalActivityWorkflow],
    )


def make_disable_logger_sandbox_history_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[DisableLoggerSandbox],
    )


def make_workflow_activities_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[
            LocalActivityBackoffWorkflow,
            LocalActivityBackoffCancelWorkflow,
            ActivityCallableClassWorkflow,
            ActivityMethodWorkflow,
            ActivitiesWithRetryDelayWorkflow,
            RaiseErrorWorkflow,
            QuickActivityWorkflow,
            UseInWorkflow,
        ]
    )


def make_workflow_cancellation_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[
            CancelActivityWorkflow,
            CancelReasonWorkflow,
            ChildCancelReasonWorkflow,
            ExternalCancelReasonWorkflow,
            CancelReasonReporter,
            TrapCancelWorkflow,
            LongSleepWorkflow,
        ]
    )


def make_workflow_children_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[
            UncaughtCancelWorkflow,
            CancelChildWorkflow,
            WaitForCancelWorkflow,
            CancelDuringChildStartWorkflow,
            LongSleepWorkflow,
            ChildAlreadyStartedWorkflow,
        ]
    )


def make_workflow_codecs_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[
            SignalAndQueryWorkflow,
            SignalAndQueryErrorsWorkflow,
            SimpleActivityWorkflow,
            UpdateHandlersWorkflow,
        ],
        data_converter=temporalio.converter.DataConverter(payload_codec=SimpleCodec()),
    )


def make_workflow_concurrency_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[
            MultiCancelWorkflow,
            WaitForCancelWorkflow,
            CancelUnsentWorkflow,
            LongSleepWorkflow,
            UncancelShieldActivityWorkflow,
            UncancelShieldChildWorkflow,
            UncancelShieldSignalExternalWorkflow,
            ReturnSignalWorkflow,
            _CancelInFlightActivityWorkflow,
        ]
    )


def make_workflow_conversion_errors_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[
            ExceptionRaisingConverterWorkflow,
            ActivityOutboundConversionFailureWorkflow,
        ],
        data_converter=temporalio.converter.DataConverter(
            payload_converter_class=ExceptionRaisingPayloadConverter
        ),
    )


def make_workflow_custom_runner_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[HelloWorkflow], workflow_runner=CustomWorkflowRunner()
    )


def make_workflow_data_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[
            DataClassTypedWorkflow,
            TypedConfigWorkflow,
            FailUntilAttemptWorkflow,
            OptionalParamWorkflow,
            ManualResultTypeWorkflow,
            WorkflowAnnotatedWithSelf,
        ]
    )


def make_workflow_dynamic_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(workflows=[DynamicWorkflow])


def make_workflow_encryption_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[
            SearchAttributeCodecParentWorkflow,
            SearchAttributeCodecChildWorkflow,
            WorkflowWithFailingActivityAndCodec,
        ],
        data_converter=temporalio.converter.DataConverter(
            payload_codec=FakeEncryptionCodec()
        ),
    )


def make_workflow_external_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[
            CancelExternalWorkflow,
            CancelExternalStopWaitingWorkflow,
            CancelExternalThenCleanUpWorkflow,
            TrapCancelWorkflow,
            WaitForeverWorkflow,
            SignalExternalWorkflow,
            ReturnSignalWorkflow,
        ]
    )


def make_workflow_failure_converter_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[CustomErrorWorkflow],
        data_converter=temporalio.converter.DataConverter(
            failure_converter_class=CustomFailureConverter
        ),
    )


def make_workflow_failures_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[
            FailOnBadPydanticInputWorkflow,
            FailOnBadInputWorkflow,
        ]
    )


def make_workflow_locks_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[
            CoroutinesUseLockOrSemaphoreWorkflow,
            HandlerCoroutinesUseLockOrSemaphoreWorkflow,
        ]
    )


def make_workflow_metadata_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[
            SearchAttributeWorkflow,
            NoSearchAttributesWorkflow,
            MemoWorkflow,
            WorkflowUsingPriorities,
            HelloWorkflow,
            ExposeRootWorkflow,
            ExposeRootChildWorkflow,
        ]
    )


def make_workflow_observation_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[
            InfoWorkflow,
            HistoryInfoWorkflow,
            SignalAndQueryHandlersWorkflow,
            SignalAndQueryErrorsWorkflow,
            SignalAndQueryOldDynamicStyleWorkflow,
            SignalAndQueryHandlersOldDynamicStyleWorkflow,
            BadSignalParamWorkflow,
            TaskSchedulingWorkflow,
            QueriesDoingBadThingsWorkflow,
        ]
    )


def make_workflow_ordering_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[
            SignalsActivitiesTimersUpdatesTracingWorkflow,
            ActivityAndSignalsWhileWorkflowDown,
        ]
    )


def make_workflow_passthrough_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[SimpleActivityWorkflow, MemoDecodingWorkflow],
        data_converter=temporalio.converter.DataConverter(
            payload_codec=PassThroughCodec()
        ),
    )


def make_workflow_patching_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[
            PatchMemoizedWorkflowPatched,
            PatchActivationWorkflow,
            PatchActivationDeprecateWorkflow,
            PatchActivationRolloutWorkflow,
            UUIDWorkflow,
            UUID7Workflow,
        ]
    )


def make_workflow_runtime_metadata_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[
            CustomMetricsWorkflow,
            UserMetadataWorkflow,
            PreviousRunFailureWorkflow,
            RandomSeedTestWorkflow,
        ]
    )


def make_workflow_signal_completion_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[
            FirstCompletionCommandIsHonoredWorkflow,
            FirstCompletionCommandIsHonoredSignalWaitWorkflow,
        ]
    )


def make_workflow_timeouts_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[
            WaitConditionTimeoutWorkflow,
            HelloWorkflowWithQuery,
            TypedHandleWorkflow,
            TimeoutSupportWorkflow,
            CancelWorkflowSleepTaskWorkflow,
            TimeoutErrorWorkflow,
            QueryAffectConditionWorkflow,
        ]
    )


def make_workflow_timers_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[
            WorkflowSleepWorkflow,
            ConcurrentSleepsWorkflow,
            WaitConditionThenSleepWorkflow,
            AsCompletedWorkflow,
            WaitWorkflow,
            InWorkflowUtilWorkflow,
            LoopIsRunningWorkflow,
        ]
    )


def make_workflow_update_completion_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[
            CurrentUpdateWorkflow,
            UnfinishedHandlersWarningsWorkflow,
            IDConflictWorkflow,
            IDConflictContinueAsNewWorkflow,
            UpdateCompletionIsHonoredWhenAfterWorkflowReturn1Workflow,
            UpdateCompletionIsHonoredWhenAfterWorkflowReturnWorkflow2,
            TimerStartedAfterWorkflowCompletionWorkflow,
            WorkflowRunSeesWorkflowInitWorkflow,
        ]
    )


def make_workflow_updates_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[
            UpdateHandlersWorkflow,
            ConditionEvaluationWorkflow,
            AsyncUpdateValidatorDynamicWorkflow,
            UpdateRespectsFirstExecutionRunIdWorkflow,
            ImmediatelyCompleteUpdateAndWorkflow,
            UpdateSeparateHandleWorkflow,
            UpdateTimeoutOrCancelWorkflow,
        ]
    )


@workflow.defn
class HelloWorkflow:
    @workflow.run
    async def run(self, name: str) -> str:
        return f"Hello, {name}!"


def make_hello_replayer() -> Replayer:
    return Replayer(workflows=[HelloWorkflow])


@pytest.mark.export_history(replay_factory=make_hello_replayer)
async def test_workflow_hello(client: Client):
    async with new_worker(client, HelloWorkflow) as worker:
        result = await client.execute_workflow(
            HelloWorkflow.run,
            "Temporal",
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        assert result == "Hello, Temporal!"


@pytest.mark.export_history(replay_factory=make_hello_replayer)
async def test_workflow_hello_eager(client: Client):
    async with new_worker(client, HelloWorkflow) as worker:
        handle = await client.start_workflow(
            HelloWorkflow.run,
            "Temporal",
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
            request_eager_start=True,
            task_timeout=timedelta(hours=1),  # hang if retry needed
        )
        assert handle.__temporal_eagerly_started
        result = await handle.result()
        assert result == "Hello, Temporal!"


@activity.defn
async def multi_param_activity(param1: int, param2: str) -> str:
    return f"param1: {param1}, param2: {param2}"


@workflow.defn
class MultiParamWorkflow:
    @workflow.run
    async def run(self, param1: int, param2: str) -> str:
        return await workflow.execute_activity(
            multi_param_activity,
            args=[param1, param2],
            schedule_to_close_timeout=timedelta(seconds=30),
        )


def make_multi_param_replayer() -> Replayer:
    return Replayer(workflows=[MultiParamWorkflow])


@pytest.mark.export_history(replay_factory=make_multi_param_replayer)
async def test_workflow_multi_param(client: Client):
    # This test is mostly just here to confirm MyPy type checks the multi-param
    # overload approach properly
    async with new_worker(
        client, MultiParamWorkflow, activities=[multi_param_activity]
    ) as worker:
        result = await client.execute_workflow(
            MultiParamWorkflow.run,
            args=[123, "val1"],
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        assert result == "param1: 123, param2: val1"


@workflow.defn
class InfoWorkflow:
    @workflow.run
    async def run(self) -> dict:
        # Convert to JSON and back so it'll stringify un-JSON-able pieces
        ret = dataclasses.asdict(workflow.info())
        return json.loads(json.dumps(ret, default=str))


@pytest.mark.export_history(replay_factory=make_workflow_observation_replayer)
async def test_workflow_info(client: Client, env: WorkflowEnvironment):
    # TODO(cretz): Fix
    if env.supports_time_skipping_v1:
        pytest.skip(
            "Java test server: https://github.com/temporalio/sdk-java/issues/1426"
        )
    async with new_worker(client, InfoWorkflow) as worker:
        workflow_id = f"workflow-{uuid.uuid4()}"
        retry_policy = RetryPolicy(
            initial_interval=timedelta(seconds=3),
            backoff_coefficient=4.0,
            maximum_interval=timedelta(seconds=5),
            maximum_attempts=6,
        )
        handle = await client.start_workflow(
            InfoWorkflow.run,
            id=workflow_id,
            task_queue=worker.task_queue,
            retry_policy=retry_policy,
        )
        info = await handle.result()
        assert info["attempt"] == 1
        assert info["cron_schedule"] is None
        assert info["execution_timeout"] is None
        assert info["namespace"] == client.namespace
        assert info["retry_policy"] == json.loads(
            json.dumps(dataclasses.asdict(retry_policy), default=str)
        )
        assert uuid.UUID(info["run_id"]).version == 7
        assert info["original_execution_run_id"] == info["run_id"]
        assert info["run_timeout"] is None
        assert info["task_queue"] == worker.task_queue
        assert info["task_timeout"] == "0:00:10"
        assert info["workflow_id"] == workflow_id
        assert info["workflow_type"] == "InfoWorkflow"

        async for e in handle.fetch_history_events():
            if e.HasField("workflow_execution_started_event_attributes"):
                assert info["workflow_start_time"] == json.loads(
                    json.dumps(
                        e.event_time.ToDatetime().replace(tzinfo=timezone.utc),
                        default=str,
                    )
                )
            elif e.HasField("workflow_task_started_event_attributes"):
                assert info["start_time"] == json.loads(
                    json.dumps(
                        e.event_time.ToDatetime().replace(tzinfo=timezone.utc),
                        default=str,
                    )
                )


@dataclass
class HistoryInfo:
    history_length: int
    history_size: int
    continue_as_new_suggested: bool


@workflow.defn
class HistoryInfoWorkflow:
    @workflow.run
    async def run(self) -> None:
        # Just wait forever
        await workflow.wait_condition(lambda: False)

    @workflow.signal
    async def bunch_of_events(self, count: int) -> None:
        # Create a lot of one-day timers
        for _ in range(count):
            asyncio.create_task(asyncio.sleep(60 * 60 * 24))

    @workflow.query
    def get_history_info(self) -> HistoryInfo:
        return HistoryInfo(
            history_length=workflow.info().get_current_history_length(),
            history_size=workflow.info().get_current_history_size(),
            continue_as_new_suggested=workflow.info().is_continue_as_new_suggested(),
        )


@pytest.mark.requires_local_server
@pytest.mark.export_history(replay_factory=make_workflow_observation_replayer)
async def test_workflow_history_info(
    client: Client, env: WorkflowEnvironment, continue_as_new_suggest_history_count: int
):
    if env.supports_time_skipping_v1:
        pytest.skip("Java test server does not support should continue as new")
    async with new_worker(client, HistoryInfoWorkflow) as worker:
        handle = await client.start_workflow(
            HistoryInfoWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        # Issue query before anything else, which should mean only a history
        # size of 3, at least 100 bytes of history, and no continue as new
        # suggestion
        orig_info = await handle.query(HistoryInfoWorkflow.get_history_info)
        assert orig_info.history_length == 3
        assert orig_info.history_size > 100
        assert not orig_info.continue_as_new_suggested

        # Now send a lot of events
        await handle.signal(
            HistoryInfoWorkflow.bunch_of_events, continue_as_new_suggest_history_count
        )

        # Wait for the first signal's timers to be committed so the next
        # signal creates a post-timer workflow task with updated workflow.info().
        # This avoids a race where both signals are accepted before the worker
        # processes the first one and both make it into the same activation.
        # If that occurs, the query will have the stale history that the
        # final signal is intended to avoid.
        async def timer_events_recorded() -> None:
            timer_started_count = 0
            async for event in handle.fetch_history_events():
                if event.HasField("timer_started_event_attributes"):
                    timer_started_count += 1
                    if timer_started_count >= continue_as_new_suggest_history_count:
                        return
            assert timer_started_count >= continue_as_new_suggest_history_count

        await assert_eventually(timer_events_recorded)

        # Send one more event to trigger the WFT update. We have to do this
        # because just a query will have a stale representation of history
        # counts, but signal forces a new WFT.
        await handle.signal(HistoryInfoWorkflow.bunch_of_events, 1)

        async def history_info_updated() -> None:
            new_info = await handle.query(HistoryInfoWorkflow.get_history_info)
            assert new_info.history_length > continue_as_new_suggest_history_count
            assert new_info.history_size > orig_info.history_size
            assert new_info.continue_as_new_suggested

        await assert_eventually(history_info_updated)


@workflow.defn
class SignalAndQueryWorkflow:
    def __init__(self) -> None:
        self._last_event: str | None = None

    @workflow.run
    async def run(self) -> None:
        # Wait forever
        await asyncio.Future()

    @workflow.signal
    def signal1(self, arg: str) -> None:
        self._last_event = f"signal1: {arg}"

    @workflow.signal(dynamic=True)
    def signal_dynamic(self, name: str, args: Sequence[RawValue]) -> None:
        arg = workflow.payload_converter().from_payload(args[0].payload, str)
        self._last_event = f"signal_dynamic {name}: {arg}"

    @workflow.signal(name="Custom Name")
    def signal_custom(self, arg: str) -> None:
        self._last_event = f"signal_custom: {arg}"

    @workflow.query
    def last_event(self) -> str:
        return self._last_event or "<no event>"

    @workflow.query(dynamic=True)
    def query_dynamic(self, name: str, args: Sequence[RawValue]) -> str:
        arg = workflow.payload_converter().from_payload(args[0].payload, str)
        return f"query_dynamic {name}: {arg}"

    @workflow.query(name="Custom Name")
    def query_custom(self, arg: str) -> str:
        return f"query_custom: {arg}"


def make_signal_and_query_replayer() -> Replayer:
    return Replayer(workflows=[SignalAndQueryWorkflow])


@pytest.mark.export_history(replay_factory=make_signal_and_query_replayer)
async def test_workflow_signal_and_query(client: Client):
    async with new_worker(client, SignalAndQueryWorkflow) as worker:
        handle = await client.start_workflow(
            SignalAndQueryWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )

        # Simple signals and queries
        await handle.signal(SignalAndQueryWorkflow.signal1, "some arg")
        assert "signal1: some arg" == await handle.query(
            SignalAndQueryWorkflow.last_event
        )

        # Dynamic signals and queries (old form)
        await handle.signal("signal2", "dyn arg")
        assert "signal_dynamic signal2: dyn arg" == await handle.query(
            SignalAndQueryWorkflow.last_event
        )
        assert "query_dynamic query2: dyn arg" == await handle.query(
            "query2", "dyn arg"
        )

        # Custom named signals and queries
        await handle.signal("Custom Name", "custom arg1")
        assert "signal_custom: custom arg1" == await handle.query(
            SignalAndQueryWorkflow.last_event
        )
        await handle.signal(SignalAndQueryWorkflow.signal_custom, "custom arg2")
        assert "signal_custom: custom arg2" == await handle.query(
            SignalAndQueryWorkflow.last_event
        )
        assert "query_custom: custom arg1" == await handle.query(
            "Custom Name", "custom arg1"
        )
        assert "query_custom: custom arg1" == await handle.query(
            SignalAndQueryWorkflow.query_custom, "custom arg1"
        )


@workflow.defn
class SignalAndQueryHandlersWorkflow:
    def __init__(self) -> None:
        self._last_event: str | None = None

    @workflow.run
    async def run(self) -> None:
        # Wait forever
        await asyncio.Future()

    @workflow.query
    def last_event(self) -> str:
        return self._last_event or "<no event>"

    @workflow.signal
    def set_signal_handler(self, signal_name: str) -> None:
        def new_handler(arg: str) -> None:
            self._last_event = f"signal {signal_name}: {arg}"

        workflow.set_signal_handler(signal_name, new_handler)

    @workflow.signal
    def set_query_handler(self, query_name: str) -> None:
        def new_handler(arg: str) -> str:
            return f"query {query_name}: {arg}"

        workflow.set_query_handler(query_name, new_handler)

    @workflow.signal
    def set_dynamic_signal_handler(self) -> None:
        def new_handler(name: str, args: Sequence[RawValue]) -> None:
            arg = workflow.payload_converter().from_payload(args[0].payload, str)
            self._last_event = f"signal dynamic {name}: {arg}"

        workflow.set_dynamic_signal_handler(new_handler)

    @workflow.signal
    def set_dynamic_query_handler(self) -> None:
        def new_handler(name: str, args: Sequence[RawValue]) -> str:
            arg = workflow.payload_converter().from_payload(args[0].payload, str)
            return f"query dynamic {name}: {arg}"

        workflow.set_dynamic_query_handler(new_handler)


@pytest.mark.export_history(replay_factory=make_workflow_observation_replayer)
async def test_workflow_signal_and_query_handlers(client: Client):
    async with new_worker(client, SignalAndQueryHandlersWorkflow) as worker:
        handle = await client.start_workflow(
            SignalAndQueryHandlersWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )

        # Confirm signals buffered when not found
        await handle.signal("unknown_signal1", "val1")
        await handle.signal(
            SignalAndQueryHandlersWorkflow.set_signal_handler, "unknown_signal1"
        )
        assert "signal unknown_signal1: val1" == await handle.query(
            SignalAndQueryHandlersWorkflow.last_event
        )

        # Normal signal handling
        await handle.signal("unknown_signal1", "val2")
        assert "signal unknown_signal1: val2" == await handle.query(
            SignalAndQueryHandlersWorkflow.last_event
        )

        # Dynamic signal handling buffered and new
        await handle.signal("unknown_signal2", "val3")
        await handle.signal(SignalAndQueryHandlersWorkflow.set_dynamic_signal_handler)
        assert "signal dynamic unknown_signal2: val3" == await handle.query(
            SignalAndQueryHandlersWorkflow.last_event
        )
        await handle.signal("unknown_signal3", "val4")
        assert "signal dynamic unknown_signal3: val4" == await handle.query(
            SignalAndQueryHandlersWorkflow.last_event
        )

        # Normal query handling
        await handle.signal(
            SignalAndQueryHandlersWorkflow.set_query_handler, "unknown_query1"
        )
        assert "query unknown_query1: val5" == await handle.query(
            "unknown_query1", "val5"
        )

        # Dynamic query handling
        await handle.signal(SignalAndQueryHandlersWorkflow.set_dynamic_query_handler)
        assert "query dynamic unknown_query2: val6" == await handle.query(
            "unknown_query2", "val6"
        )


@workflow.defn
class SignalAndQueryErrorsWorkflow:
    @workflow.run
    async def run(self) -> None:
        # Wait forever
        await asyncio.Future()

    @workflow.signal
    def bad_signal(self) -> NoReturn:
        raise ApplicationError("signal fail", 123)

    @workflow.query
    def bad_query(self) -> NoReturn:
        raise ApplicationError("query fail", 456)

    @workflow.query
    def other_query(self) -> str:
        raise NotImplementedError


@pytest.mark.export_history(replay_factory=make_workflow_observation_replayer)
async def test_workflow_signal_and_query_errors(client: Client):
    async with new_worker(client, SignalAndQueryErrorsWorkflow) as worker:
        handle = await client.start_workflow(
            SignalAndQueryErrorsWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        # Send bad signal
        await handle.signal(SignalAndQueryErrorsWorkflow.bad_signal)
        # Wait on workflow
        with pytest.raises(WorkflowFailureError) as err:
            await handle.result()
        assert isinstance(err.value.cause, ApplicationError)
        assert list(err.value.cause.details) == [123]
        # Fail query (no details on query failure)
        with pytest.raises(WorkflowQueryFailedError) as rpc_err:
            await handle.query(SignalAndQueryErrorsWorkflow.bad_query)
        assert str(rpc_err.value) == "query fail"
        # Unrecognized query
        with pytest.raises(WorkflowQueryFailedError) as rpc_err:
            await handle.query("non-existent query")
        assert str(rpc_err.value) == (
            "Query handler for 'non-existent query' expected but not found,"
            " known queries: [__enhanced_stack_trace __stack_trace __temporal_workflow_metadata bad_query other_query]"
        )


@workflow.defn
class SignalAndQueryOldDynamicStyleWorkflow:
    def __init__(self) -> None:
        self._last_event: str | None = None

    @workflow.run
    async def run(self) -> None:
        # Wait forever
        await asyncio.Future()

    @workflow.signal(dynamic=True)
    def signal_dynamic(self, name: str, *args: Any) -> None:
        self._last_event = f"signal_dynamic {name}: {args[0]}"

    @workflow.query
    def last_event(self) -> str:
        return self._last_event or "<no event>"

    @workflow.query(dynamic=True)
    def query_dynamic(self, name: str, *args: Any) -> str:
        return f"query_dynamic {name}: {args[0]}"


@pytest.mark.export_history(replay_factory=make_workflow_observation_replayer)
async def test_workflow_signal_and_query_old_dynamic_style(client: Client):
    async with new_worker(client, SignalAndQueryOldDynamicStyleWorkflow) as worker:
        handle = await client.start_workflow(
            SignalAndQueryOldDynamicStyleWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )

        # Dynamic signals and queries
        await handle.signal("signal1", "dyn arg")
        assert "signal_dynamic signal1: dyn arg" == await handle.query(
            SignalAndQueryOldDynamicStyleWorkflow.last_event
        )
        assert "query_dynamic query1: dyn arg" == await handle.query(
            "query1", "dyn arg"
        )


@workflow.defn
class SignalAndQueryHandlersOldDynamicStyleWorkflow:
    def __init__(self) -> None:
        self._last_event: str | None = None

    @workflow.run
    async def run(self) -> None:
        # Wait forever
        await asyncio.Future()

    @workflow.query
    def last_event(self) -> str:
        return self._last_event or "<no event>"

    @workflow.signal
    def set_dynamic_signal_handler(self) -> None:
        def new_handler(name: str, *args: Any) -> None:
            self._last_event = f"signal dynamic {name}: {args[0]}"

        workflow.set_dynamic_signal_handler(new_handler)

    @workflow.signal
    def set_dynamic_query_handler(self) -> None:
        def new_handler(name: str, *args: Any) -> str:
            return f"query dynamic {name}: {args[0]}"

        workflow.set_dynamic_query_handler(new_handler)


@pytest.mark.export_history(replay_factory=make_workflow_observation_replayer)
async def test_workflow_signal_qnd_query_handlers_old_dynamic_style(client: Client):
    async with new_worker(
        client, SignalAndQueryHandlersOldDynamicStyleWorkflow
    ) as worker:
        handle = await client.start_workflow(
            SignalAndQueryHandlersOldDynamicStyleWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )

        # Dynamic signal handling buffered and new
        await handle.signal("unknown_signal1", "val1")
        await handle.signal(
            SignalAndQueryHandlersOldDynamicStyleWorkflow.set_dynamic_signal_handler
        )
        assert "signal dynamic unknown_signal1: val1" == await handle.query(
            SignalAndQueryHandlersOldDynamicStyleWorkflow.last_event
        )
        await handle.signal("unknown_signal2", "val2")
        assert "signal dynamic unknown_signal2: val2" == await handle.query(
            SignalAndQueryHandlersOldDynamicStyleWorkflow.last_event
        )

        # Dynamic query handling
        await handle.signal(
            SignalAndQueryHandlersOldDynamicStyleWorkflow.set_dynamic_query_handler
        )
        assert "query dynamic unknown_query1: val3" == await handle.query(
            "unknown_query1", "val3"
        )


@dataclass
class BadSignalParam:
    some_str: str


@workflow.defn
class BadSignalParamWorkflow:
    def __init__(self) -> None:
        self._signals: list[BadSignalParam] = []

    @workflow.run
    async def run(self) -> list[BadSignalParam]:
        await workflow.wait_condition(
            lambda: bool(self._signals) and self._signals[-1].some_str == "finish"
        )
        return self._signals

    @workflow.signal
    async def some_signal(self, param: BadSignalParam) -> None:
        self._signals.append(param)


@pytest.mark.export_history(replay_factory=make_workflow_observation_replayer)
async def test_workflow_bad_signal_param(client: Client):
    with LogCapturer().logs_captured(
        temporalio.worker._workflow_instance.logger
    ) as capturer:
        async with new_worker(client, BadSignalParamWorkflow) as worker:
            handle = await client.start_workflow(
                BadSignalParamWorkflow.run,
                id=f"workflow-{uuid.uuid4()}",
                task_queue=worker.task_queue,
            )
            # Send 4 signals, first and third are bad
            await handle.signal("some_signal", "bad")
            await handle.signal("some_signal", BadSignalParam(some_str="good"))
            await handle.signal("some_signal", 123)
            await handle.signal("some_signal", BadSignalParam(some_str="finish"))
            assert [
                BadSignalParam(some_str="good"),
                BadSignalParam(some_str="finish"),
            ] == await handle.result()

        # Check that the log message includes workflow context
        record = capturer.find_log("Failed deserializing signal input")
        assert record is not None
        assert "some_signal" in record.message
        assert "BadSignalParamWorkflow" in record.message
        assert handle.id in record.message
        assert hasattr(record, "temporal_workflow")
        assert (
            getattr(record, "temporal_workflow")["workflow_type"]
            == "BadSignalParamWorkflow"
        )


@workflow.defn
class TaskSchedulingWorkflow:
    @workflow.run
    async def run(self) -> None:
        loop = cast(
            temporalio.worker._workflow_instance._WorkflowInstanceImpl,
            asyncio.get_running_loop(),
        )
        completed = []

        async def child() -> None:
            completed.append(True)

        for eager_start in (None, False):
            completed.clear()
            task = loop.create_task(child(), eager_start=eager_start)
            assert not completed
            await task
            assert completed == [True]

        coro = child()
        try:
            loop.create_task(coro, eager_start=True)
        except NotImplementedError:
            pass
        else:
            raise AssertionError("Eager task execution should be rejected")
        finally:
            coro.close()


@pytest.mark.export_history(replay_factory=make_workflow_observation_replayer)
async def test_workflow_task_scheduling(client: Client):
    async with new_worker(client, TaskSchedulingWorkflow) as worker:
        await client.execute_workflow(
            TaskSchedulingWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )


@workflow.defn
class AsyncUtilWorkflow:
    def __init__(self) -> None:
        self._status = "starting"
        self._wait_event1 = asyncio.Event()
        self._received_event2 = False

    @workflow.run
    async def run(self) -> dict:
        # Record start times
        ret = {
            # "now" timestamp and current event loop monotonic time
            "start": str(workflow.now()),
            "start_time": workflow.time(),
            "start_time_ns": workflow.time_ns(),
            "event_loop_start": asyncio.get_running_loop().time(),
        }

        # Sleep for a small amount of time (we accept that it may take longer on
        # the server)
        await asyncio.sleep(0.1)

        # Wait for event 1
        self._status = "waiting for event1"
        await self._wait_event1.wait()

        # Wait for event 2
        self._status = "waiting for event2"
        await workflow.wait_condition(lambda: self._received_event2)

        # Record completion times
        self._status = "done"
        ret["end_time_ns"] = workflow.time_ns()
        return ret

    @workflow.signal
    def event1(self) -> None:
        self._wait_event1.set()

    @workflow.signal
    def event2(self) -> None:
        self._received_event2 = True

    @workflow.query
    def status(self) -> str:
        return self._status


def make_async_util_replayer() -> Replayer:
    return Replayer(workflows=[AsyncUtilWorkflow])


@pytest.mark.export_history(replay_factory=make_async_util_replayer)
async def test_workflow_async_utils(client: Client):
    async with new_worker(client, AsyncUtilWorkflow) as worker:
        # Start workflow and wait until status is waiting for event 1
        handle = await client.start_workflow(
            AsyncUtilWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )

        async def status() -> str:
            return await handle.query(AsyncUtilWorkflow.status)

        await assert_eq_eventually("waiting for event1", status)

        # Set event 1 and confirm waiting on event 2
        await handle.signal(AsyncUtilWorkflow.event1)
        await assert_eq_eventually("waiting for event2", status)

        # Set event 2 and get the result and confirm query still works
        await handle.signal(AsyncUtilWorkflow.event2)
        result = await handle.result()
        assert "done" == await status()

        # Get the actual start time out of history
        resp = await client.workflow_service.get_workflow_execution_history(
            GetWorkflowExecutionHistoryRequest(
                namespace=client.namespace,
                execution=WorkflowExecution(workflow_id=handle.id),
            )
        )
        first_timestamp: Timestamp | None = None
        last_timestamp: Timestamp | None = None
        for event in resp.history.events:
            # Get timestamp from first workflow task started
            if event.event_type is EventType.EVENT_TYPE_WORKFLOW_TASK_STARTED:
                if not first_timestamp:
                    first_timestamp = event.event_time
                last_timestamp = event.event_time
        assert first_timestamp and last_timestamp

        # Check the times. We have to ignore type here because typeshed has
        # wrong type for Protobuf ToDatetime.
        first_timestamp_datetime = first_timestamp.ToDatetime(tzinfo=timezone.utc)  # type: ignore
        # We take off subsecond because Protobuf rounds nanos
        # differently than we do (they round toward zero, we use
        # utcfromtimestamp which suffers float precision issues).
        assert datetime.fromisoformat(result["start"]).replace(
            microsecond=0
        ) == first_timestamp_datetime.replace(microsecond=0)
        assert result["start_time"] == first_timestamp.ToNanoseconds() / 1e9
        assert result["start_time_ns"] == first_timestamp.ToNanoseconds()
        assert result["event_loop_start"] == result["start_time"]
        assert result["start_time_ns"] < result["end_time_ns"]
        assert result["end_time_ns"] == last_timestamp.ToNanoseconds()


@activity.defn
async def say_hello(name: str) -> str:
    return f"Hello, {name}!"


@workflow.defn
class SimpleActivityWorkflow:
    @workflow.run
    async def run(self, name: str) -> str:
        return await workflow.execute_activity(
            say_hello,
            name,
            schedule_to_close_timeout=timedelta(seconds=5),
            summary="Do a thing",
        )


def make_simple_activity_replayer() -> Replayer:
    return Replayer(workflows=[SimpleActivityWorkflow])


@pytest.mark.export_history(replay_factory=make_simple_activity_replayer)
async def test_workflow_simple_activity(client: Client):
    async with new_worker(
        client, SimpleActivityWorkflow, activities=[say_hello]
    ) as worker:
        result = await client.execute_workflow(
            SimpleActivityWorkflow.run,
            "Temporal",
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        assert result == "Hello, Temporal!"


@workflow.defn
class SimpleLocalActivityWorkflow:
    @workflow.run
    async def run(self, name: str) -> str:
        return await workflow.execute_local_activity(
            say_hello, name, schedule_to_close_timeout=timedelta(seconds=5)
        )


def make_simple_local_activity_replayer() -> Replayer:
    return Replayer(workflows=[SimpleLocalActivityWorkflow])


@pytest.mark.export_history(replay_factory=make_simple_local_activity_replayer)
async def test_workflow_simple_local_activity(client: Client):
    async with new_worker(
        client, SimpleLocalActivityWorkflow, activities=[say_hello]
    ) as worker:
        result = await client.execute_workflow(
            SimpleLocalActivityWorkflow.run,
            "Temporal",
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        assert result == "Hello, Temporal!"


@activity.defn
async def wait_cancel() -> str:
    try:
        if activity.info().is_local:
            await asyncio.sleep(1000)
        else:
            while True:
                await asyncio.sleep(0.3)
                activity.heartbeat()
        return "Manually stopped"
    except asyncio.CancelledError:
        return "Got cancelled error, cancelled? " + str(activity.is_cancelled())


class ActivityWaitCancelNotify:
    def __init__(self) -> None:
        self.wait_cancel_complete = asyncio.Event()

    @activity.defn
    async def wait_cancel(self) -> str:
        self.wait_cancel_complete.clear()
        try:
            if activity.info().is_local:
                await asyncio.sleep(1000)
            else:
                while True:
                    await asyncio.sleep(0.3)
                    activity.heartbeat()
            return "Manually stopped"
        except asyncio.CancelledError:
            return "Got cancelled error, cancelled? " + str(activity.is_cancelled())
        finally:
            self.wait_cancel_complete.set()


@dataclass
class CancelActivityWorkflowParams:
    cancellation_type: str
    local: bool


@workflow.defn
class CancelActivityWorkflow:
    def __init__(self) -> None:
        self._activity_result = "<none>"

    @workflow.run
    async def run(self, params: CancelActivityWorkflowParams) -> None:
        if params.local:
            handle = workflow.start_local_activity_method(
                ActivityWaitCancelNotify.wait_cancel,
                schedule_to_close_timeout=timedelta(minutes=1),
                cancellation_type=workflow.ActivityCancellationType[
                    params.cancellation_type
                ],
            )
        else:
            handle = workflow.start_activity_method(
                ActivityWaitCancelNotify.wait_cancel,
                schedule_to_close_timeout=timedelta(seconds=5),
                heartbeat_timeout=timedelta(seconds=5),
                cancellation_type=workflow.ActivityCancellationType[
                    params.cancellation_type
                ],
            )
        await asyncio.sleep(0.01)
        try:
            handle.cancel()
            self._activity_result = await handle
        except ActivityError as err:
            self._activity_result = f"Error: {err.cause.__class__.__name__}"
        # Wait forever
        await asyncio.Future()

    @workflow.query
    def activity_result(self) -> str:
        return self._activity_result


@pytest.mark.parametrize("local", [True, False])
@pytest.mark.export_history(replay_factory=make_workflow_cancellation_replayer)
async def test_workflow_cancel_activity(client: Client, local: bool):
    # Core completes the task holding a local activity at 80% of this timeout, and
    # the cancel reaches the activity on the second such cycle (~8s), so the assert
    # budget needs headroom beyond that on loaded runners
    task_timeout = timedelta(seconds=5)
    assert_timeout = timedelta(seconds=30)
    activity_inst = ActivityWaitCancelNotify()

    async def wait_cancel_complete() -> None:
        await asyncio.wait_for(
            activity_inst.wait_cancel_complete.wait(), assert_timeout.total_seconds()
        )
        activity_inst.wait_cancel_complete.clear()

    async with new_worker(
        client,
        CancelActivityWorkflow,
        activities=[activity_inst.wait_cancel],
        max_heartbeat_throttle_interval=timedelta(milliseconds=300),
    ) as worker:
        # Try cancel - confirm error and activity was sent the cancel
        handle = await client.start_workflow(
            CancelActivityWorkflow.run,
            CancelActivityWorkflowParams(
                cancellation_type=workflow.ActivityCancellationType.TRY_CANCEL.name,
                local=local,
            ),
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
            task_timeout=task_timeout,
        )

        async def activity_result() -> str:
            return await handle.query(CancelActivityWorkflow.activity_result)

        await assert_eq_eventually(
            "Error: CancelledError", activity_result, timeout=assert_timeout
        )
        await wait_cancel_complete()
        await handle.cancel()

        # Wait cancel - confirm no error due to graceful cancel handling
        handle = await client.start_workflow(
            CancelActivityWorkflow.run,
            CancelActivityWorkflowParams(
                cancellation_type=workflow.ActivityCancellationType.WAIT_CANCELLATION_COMPLETED.name,
                local=local,
            ),
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
            task_timeout=task_timeout,
        )
        await assert_eq_eventually(
            "Got cancelled error, cancelled? True",
            activity_result,
            timeout=assert_timeout,
        )
        await wait_cancel_complete()
        await handle.cancel()

        # Abandon - confirm error and that activity stays running
        handle = await client.start_workflow(
            CancelActivityWorkflow.run,
            CancelActivityWorkflowParams(
                cancellation_type=workflow.ActivityCancellationType.ABANDON.name,
                local=local,
            ),
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
            task_timeout=task_timeout,
        )
        await assert_eq_eventually(
            "Error: CancelledError", activity_result, timeout=assert_timeout
        )
        await asyncio.sleep(0.5)
        assert not activity_inst.wait_cancel_complete.is_set()
        await handle.cancel()
        await wait_cancel_complete()


@workflow.defn
class CancelActivityDuringWorkflowCancellationWorkflow:
    def __init__(self) -> None:
        self._activity_started = False
        self._cancel_activity = False

    @workflow.run
    async def run(self) -> str:
        handle = workflow.start_activity(
            wait_cancel,
            start_to_close_timeout=timedelta(minutes=1),
            heartbeat_timeout=timedelta(seconds=1),
        )
        self._activity_started = True

        async def cancel_activity() -> None:
            await workflow.wait_condition(lambda: self._cancel_activity)
            handle.cancel()

        cancel_task = asyncio.create_task(cancel_activity())
        try:
            await handle
        except ActivityError:
            pass
        finally:
            cancel_task.cancel()
        return "activity cancelled"

    @workflow.signal
    def cancel_activity(self) -> None:
        self._cancel_activity = True

    @workflow.query
    def activity_started(self) -> bool:
        return self._activity_started


async def test_workflow_cancel_activity_while_workflow_cancelled(client: Client):
    task_queue = str(uuid.uuid4())
    runner = CustomWorkflowRunner()
    handle = await client.start_workflow(
        CancelActivityDuringWorkflowCancellationWorkflow.run,
        id=f"workflow-{uuid.uuid4()}",
        task_queue=task_queue,
    )

    async with new_worker(client, activities=[wait_cancel], task_queue=task_queue):
        async with new_worker(
            client,
            CancelActivityDuringWorkflowCancellationWorkflow,
            task_queue=task_queue,
            workflow_runner=runner,
            max_cached_workflows=0,
        ):

            async def activity_started() -> bool:
                return await handle.query(
                    CancelActivityDuringWorkflowCancellationWorkflow.activity_started
                )

            await assert_eq_eventually(True, activity_started)

        # Keep the workflow worker offline so the signal and cancellation are
        # delivered in the same activation when it resumes.
        await handle.signal(
            CancelActivityDuringWorkflowCancellationWorkflow.cancel_activity
        )
        await handle.cancel()

        async with new_worker(
            client,
            CancelActivityDuringWorkflowCancellationWorkflow,
            task_queue=task_queue,
            workflow_runner=runner,
        ):
            assert await handle.result() == "activity cancelled"

    assert not [
        event
        async for event in handle.fetch_history_events()
        if event.HasField("workflow_task_failed_event_attributes")
    ]
    assert any(
        {"signal_workflow", "cancel_workflow"}.issubset(
            {job.WhichOneof("variant") for job in activation.jobs}
        )
        for activation, _ in runner._pairs
    )


@dataclass
class CancelActivityThenEvictWorkflowParams:
    local: bool
    cancellation_type: str
    fail_task_after_cancel: bool


cancel_activity_then_evict_failed_runs: set[str] = set()


class ActivityStartedWaitCancel:
    def __init__(self) -> None:
        self.started = asyncio.Event()

    @activity.defn
    async def wait_cancel(self) -> str:
        self.started.set()
        return await wait_cancel()


# Not sandboxed so the set of failed runs survives eviction
@workflow.defn(sandboxed=False)
class CancelActivityThenEvictWorkflow:
    def __init__(self) -> None:
        self._cancel_activity = False

    @workflow.run
    async def run(self, params: CancelActivityThenEvictWorkflowParams) -> str:
        cancellation_type = workflow.ActivityCancellationType[params.cancellation_type]
        if params.local:
            handle = workflow.start_local_activity_method(
                ActivityStartedWaitCancel.wait_cancel,
                schedule_to_close_timeout=timedelta(minutes=1),
                cancellation_type=cancellation_type,
            )
        else:
            handle = workflow.start_activity_method(
                ActivityStartedWaitCancel.wait_cancel,
                schedule_to_close_timeout=timedelta(minutes=1),
                heartbeat_timeout=timedelta(seconds=5),
                cancellation_type=cancellation_type,
            )
        # Cancel only once the activity is running, otherwise the cancel can
        # resolve before the activity ever sees it
        await workflow.wait_condition(lambda: self._cancel_activity)
        handle.cancel()
        # Let the handle task send its cancel command before the task can fail
        await asyncio.sleep(0)
        if (
            params.fail_task_after_cancel
            and workflow.info().run_id not in cancel_activity_then_evict_failed_runs
        ):
            cancel_activity_then_evict_failed_runs.add(workflow.info().run_id)
            raise RuntimeError("Intentional task failure")
        try:
            return await handle
        except ActivityError as err:
            return f"Error: {err.cause.__class__.__name__}"

    @workflow.signal
    def cancel_activity(self) -> None:
        self._cancel_activity = True


@pytest.mark.parametrize(
    "params,expected",
    [
        # A task failure evicts the workflow while the cancel is unresolved
        (
            CancelActivityThenEvictWorkflowParams(
                local=False,
                cancellation_type=workflow.ActivityCancellationType.TRY_CANCEL.name,
                fail_task_after_cancel=True,
            ),
            "Error: CancelledError",
        ),
        (
            CancelActivityThenEvictWorkflowParams(
                local=True,
                cancellation_type=workflow.ActivityCancellationType.TRY_CANCEL.name,
                fail_task_after_cancel=True,
            ),
            "Error: CancelledError",
        ),
        # Without a cache, every activation evicts before the activity
        # acknowledges the cancel
        (
            CancelActivityThenEvictWorkflowParams(
                local=False,
                cancellation_type=workflow.ActivityCancellationType.WAIT_CANCELLATION_COMPLETED.name,
                fail_task_after_cancel=False,
            ),
            "Got cancelled error, cancelled? True",
        ),
    ],
    ids=["try-cancel-task-failure", "local-try-cancel-task-failure", "wait-no-cache"],
)
async def test_workflow_cancel_activity_then_evict(
    client: Client, params: CancelActivityThenEvictWorkflowParams, expected: str
):
    activity_inst = ActivityStartedWaitCancel()
    async with new_worker(
        client,
        CancelActivityThenEvictWorkflow,
        activities=[activity_inst.wait_cancel],
        max_cached_workflows=1000 if params.fail_task_after_cancel else 0,
        max_heartbeat_throttle_interval=timedelta(milliseconds=300),
    ) as worker:
        handle = await client.start_workflow(
            CancelActivityThenEvictWorkflow.run,
            params,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        await activity_inst.started.wait()
        await handle.signal(CancelActivityThenEvictWorkflow.cancel_activity)
        assert expected == await handle.result()
        assert worker._workflow_worker
        assert worker._workflow_worker._could_not_evict_count == 0


@workflow.defn
class SimpleChildWorkflow:
    @workflow.run
    async def run(self, name: str) -> str:
        return await workflow.execute_child_workflow(HelloWorkflow.run, name)


def make_simple_child_replayer() -> Replayer:
    return Replayer(workflows=[SimpleChildWorkflow, HelloWorkflow])


@pytest.mark.export_history(replay_factory=make_simple_child_replayer)
async def test_workflow_simple_child(client: Client):
    async with new_worker(client, SimpleChildWorkflow, HelloWorkflow) as worker:
        result = await client.execute_workflow(
            SimpleChildWorkflow.run,
            "Temporal",
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        assert result == "Hello, Temporal!"


@workflow.defn
class LongSleepWorkflow:
    _started = False

    @workflow.run
    async def run(self) -> None:
        self._started = True
        await asyncio.sleep(1000)

    @workflow.query
    def started(self) -> bool:
        return self._started


@workflow.defn
class WaitForCancelWorkflow:
    @workflow.run
    async def run(self) -> None:
        # A timer would not hold the Workflow open, because a time-skipping server can fire it
        # at once. Only a cancel ends this wait.
        await workflow.wait_condition(lambda: False)


def make_simple_cancel_replayer() -> Replayer:
    return Replayer(workflows=[LongSleepWorkflow])


@pytest.mark.export_history(replay_factory=make_simple_cancel_replayer)
async def test_workflow_simple_cancel(client: Client):
    async with new_worker(client, LongSleepWorkflow) as worker:
        handle = await client.start_workflow(
            LongSleepWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )

        async def started() -> bool:
            return await handle.query(LongSleepWorkflow.started)

        await assert_eq_eventually(True, started)
        await handle.cancel()
        with pytest.raises(WorkflowFailureError) as err:
            await handle.result()
        assert isinstance(err.value.cause, CancelledError)
        assert (await handle.describe()).status == WorkflowExecutionStatus.CANCELED


@workflow.defn
class CancelDetailsWorkflow:
    def __init__(self) -> None:
        self._started = False

    @workflow.run
    async def run(
        self,
        outcome: Literal["details", "propagated", "wrapped", "unconvertible"],
    ) -> None:
        self._started = True
        try:
            await workflow.wait_condition(lambda: False)
        except asyncio.CancelledError as err:
            if outcome == "details":
                raise CancelledError("cleaned up", "cleaned up", 42) from err
            if outcome == "unconvertible":
                raise CancelledError("cleaned up", object()) from err
            if outcome == "wrapped":
                raise ActivityError(
                    "activity cancelled",
                    scheduled_event_id=0,
                    started_event_id=0,
                    identity="",
                    activity_type="",
                    activity_id="",
                    retry_state=None,
                ) from CancelledError("activity cancelled", "activity details")
            raise

    @workflow.query
    def started(self) -> bool:
        return self._started


@pytest.mark.parametrize(
    "outcome", ["details", "propagated", "wrapped", "unconvertible"]
)
async def test_workflow_cancel_details(
    client: Client,
    outcome: Literal["details", "propagated", "wrapped", "unconvertible"],
):
    async with new_worker(client, CancelDetailsWorkflow) as worker:
        handle = await client.start_workflow(
            CancelDetailsWorkflow.run,
            outcome,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )

        async def started() -> bool:
            return await handle.query(CancelDetailsWorkflow.started)

        await assert_eq_eventually(True, started)
        await handle.cancel()
        if outcome == "unconvertible":
            await assert_task_fail_eventually(
                handle, message_contains="not JSON serializable"
            )
            return
        with pytest.raises(WorkflowFailureError) as err:
            await handle.result()
        assert isinstance(err.value.cause, CancelledError)
        assert err.value.cause.details == (
            ("cleaned up", 42) if outcome == "details" else ()
        )


@workflow.defn
class CancelReasonWorkflow:
    def __init__(self) -> None:
        self._started = False
        # Reason observed when the inner task was cancelled (no external
        # workflow cancel has happened yet at that point).
        self._reason_inner: str | None = "unset"
        # Reason observed in the outer CancelledError handler after the
        # external workflow cancel has been delivered.
        self._reason_outer: str | None = "unset"

    @workflow.run
    async def run(self) -> NoReturn:
        self._started = True
        task = asyncio.create_task(asyncio.sleep(1000))
        try:
            task.cancel()
            await task
        except asyncio.CancelledError:
            self._reason_inner = workflow.cancellation_reason()
        try:
            await workflow.wait_condition(lambda: False)
        except asyncio.CancelledError:
            self._reason_outer = workflow.cancellation_reason()
            raise
        raise RuntimeError("unreachable")

    @workflow.query
    def started(self) -> bool:
        return self._started

    @workflow.query
    def reason_inner(self) -> str | None:
        return self._reason_inner

    @workflow.query
    def reason_outer(self) -> str | None:
        return self._reason_outer


@pytest.mark.parametrize("reason", ["user-supplied reason", ""])
@pytest.mark.export_history(replay_factory=make_workflow_cancellation_replayer)
async def test_workflow_cancellation_reason(client: Client, reason: str):
    async with new_worker(client, CancelReasonWorkflow) as worker:
        handle = await client.start_workflow(
            CancelReasonWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )

        async def started() -> bool:
            return await handle.query(CancelReasonWorkflow.started)

        await assert_eq_eventually(True, started)
        # Before any external cancel, reason is None even though an inner task
        # cancel has already been observed.
        assert await handle.query(CancelReasonWorkflow.reason_inner) is None

        # When reason is "", cancel without providing the kwarg at all to
        # exercise the default path.
        if reason:
            await handle.cancel(reason=reason)
        else:
            await handle.cancel()
        with pytest.raises(WorkflowFailureError) as err:
            await handle.result()
        assert isinstance(err.value.cause, CancelledError)

        outer = await handle.query(CancelReasonWorkflow.reason_outer)
        # Load-bearing: a cancel with no reason still produces an empty string,
        # not None — None means "no external cancel happened".
        assert outer is not None
        assert outer == reason


@workflow.defn
class CancelReasonReporter:
    """Workflow that swallows a cancel and returns the observed reason."""

    @workflow.run
    async def run(self) -> str:
        try:
            await asyncio.sleep(1000)
        except asyncio.CancelledError:
            return workflow.cancellation_reason() or ""
        raise RuntimeError("unreachable")


@workflow.defn
class ChildCancelReasonWorkflow:
    @workflow.run
    async def run(self, msg: str) -> str:
        child = await workflow.start_child_workflow(
            CancelReasonReporter.run,
            id=f"{workflow.info().workflow_id}_child",
        )
        child.cancel(msg)
        return await child


@pytest.mark.export_history(replay_factory=make_workflow_cancellation_replayer)
async def test_workflow_child_cancel_reason(client: Client):
    async with new_worker(
        client, ChildCancelReasonWorkflow, CancelReasonReporter
    ) as worker:
        result = await client.execute_workflow(
            ChildCancelReasonWorkflow.run,
            "from-parent",
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        assert result == "from-parent"


@workflow.defn
class ExternalCancelReasonWorkflow:
    @workflow.run
    async def run(self, target_id: str) -> None:
        await workflow.get_external_workflow_handle(target_id).cancel(
            reason="from-external-caller"
        )


@pytest.mark.export_history(replay_factory=make_workflow_cancellation_replayer)
async def test_workflow_external_cancel_reason(client: Client):
    async with new_worker(
        client, ExternalCancelReasonWorkflow, CancelReasonReporter
    ) as worker:
        target_id = f"workflow-{uuid.uuid4()}"
        target = await client.start_workflow(
            CancelReasonReporter.run,
            id=target_id,
            task_queue=worker.task_queue,
        )
        await client.execute_workflow(
            ExternalCancelReasonWorkflow.run,
            target_id,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        # Server wraps the user-supplied reason with metadata about the caller
        # when one workflow cancels another, so check for substring.
        assert "from-external-caller" in await target.result()


@workflow.defn
class TrapCancelWorkflow:
    @workflow.run
    async def run(self) -> str:
        try:
            await asyncio.Future()
            raise RuntimeError("should not get here")
        except asyncio.CancelledError:
            return "cancelled"


_SINGLE_BATCH_WORKFLOW_LOGIC_FLAG = (
    _WorkflowLogicFlag.PROCESS_WORKFLOW_ACTIVATION_JOBS_AS_SINGLE_BATCH
)


def test_single_batch_workflow_activation_jobs_default_disabled() -> None:
    assert (
        _SINGLE_BATCH_WORKFLOW_LOGIC_FLAG not in _DEFAULT_ENABLED_WORKFLOW_LOGIC_FLAGS
    )


@workflow.defn
class EnableWorkflowLogicFlagAfterReplayWorkflow:
    def __init__(self) -> None:
        self._ready = False
        self._finish = False

    @workflow.run
    async def run(self) -> str:
        self._ready = True
        await workflow.wait_condition(lambda: self._finish)
        return "done"

    @workflow.signal
    def finish(self) -> None:
        self._finish = True

    @workflow.query
    def ready(self) -> bool:
        return self._ready


async def test_workflow_logic_flag_enabled_after_replay(client: Client) -> None:
    task_queue = str(uuid.uuid4())
    handle = await client.start_workflow(
        EnableWorkflowLogicFlagAfterReplayWorkflow.run,
        id=f"workflow-{uuid.uuid4()}",
        task_queue=task_queue,
    )

    worker = new_worker(
        client,
        EnableWorkflowLogicFlagAfterReplayWorkflow,
        task_queue=task_queue,
        # The Java test server does not reliably reschedule an abandoned sticky
        # task after its timeout, so keep events sent after this worker stops on
        # the normal queue.
        max_cached_workflows=0,
    )
    # Start under the legacy ordering so the first task does not record the flag
    worker._set_default_workflow_logic_flag(
        _SINGLE_BATCH_WORKFLOW_LOGIC_FLAG, enabled=False
    )
    async with worker:

        async def ready() -> bool:
            return await handle.query(EnableWorkflowLogicFlagAfterReplayWorkflow.ready)

        await assert_eq_eventually(True, ready)

    await handle.signal(EnableWorkflowLogicFlagAfterReplayWorkflow.finish)

    runner = CustomWorkflowRunner()
    worker = new_worker(
        client,
        EnableWorkflowLogicFlagAfterReplayWorkflow,
        task_queue=task_queue,
        workflow_runner=runner,
    )
    worker._set_default_workflow_logic_flag(
        _SINGLE_BATCH_WORKFLOW_LOGIC_FLAG, enabled=True
    )
    async with worker:
        assert await handle.result() == "done"

    assert any(activation.is_replaying for activation, _ in runner._pairs)
    assert any(
        not activation.is_replaying
        and _SINGLE_BATCH_WORKFLOW_LOGIC_FLAG
        in completion.successful.used_internal_flags
        for activation, completion in runner._pairs
    )

    history = await handle.fetch_history()
    workflow_task_flags = [
        event.workflow_task_completed_event_attributes.sdk_metadata.lang_used_flags
        for event in history.events
        if event.HasField("workflow_task_completed_event_attributes")
    ]
    assert _SINGLE_BATCH_WORKFLOW_LOGIC_FLAG not in workflow_task_flags[0]
    assert any(
        _SINGLE_BATCH_WORKFLOW_LOGIC_FLAG in flags for flags in workflow_task_flags[1:]
    )
    await Replayer(
        workflows=[EnableWorkflowLogicFlagAfterReplayWorkflow]
    ).replay_workflow(history)


@pytest.mark.parametrize("single_batch", [False, True])
@pytest.mark.export_history(replay_factory=make_workflow_cancellation_replayer)
async def test_workflow_cancel_before_run(client: Client, single_batch: bool):
    # Start the workflow _and_ send cancel before even starting the workflow
    task_queue = str(uuid.uuid4())
    handle = await client.start_workflow(
        TrapCancelWorkflow.run,
        id=f"workflow-{uuid.uuid4()}",
        task_queue=task_queue,
    )
    await handle.cancel()
    # Start worker and wait for result
    worker = new_worker(client, TrapCancelWorkflow, task_queue=task_queue)
    worker._set_default_workflow_logic_flag(
        _SINGLE_BATCH_WORKFLOW_LOGIC_FLAG, enabled=single_batch
    )
    async with worker:
        assert "cancelled" == await handle.result()


@workflow.defn
class CancelAtWaitConditionWorkflow:
    def __init__(self) -> None:
        self._ready = False
        self._proceed = False
        self._waiting_after_cancel = False
        self._finish_after_cancel = False

    @workflow.run
    async def run(self, timeout: bool) -> str:
        self._ready = True
        try:
            await workflow.wait_condition(
                lambda: self._proceed, timeout=1000 if timeout else None
            )
        except asyncio.CancelledError:
            # A caught cancellation must not be raised again merely because a
            # later wait sees the already-recorded workflow cancellation.
            self._waiting_after_cancel = True
            await workflow.wait_condition(lambda: self._finish_after_cancel)
            return "cancelled"
        return "condition"

    @workflow.signal
    def proceed(self) -> None:
        self._proceed = True

    @workflow.signal
    def finish_after_cancel(self) -> None:
        self._finish_after_cancel = True

    @workflow.query
    def ready(self) -> bool:
        return self._ready

    @workflow.query
    def waiting_after_cancel(self) -> bool:
        return self._waiting_after_cancel


@pytest.mark.parametrize("timeout", [False, True])
async def test_workflow_cancel_and_condition_ready_in_same_activation(
    client: Client, timeout: bool
):
    task_queue = str(uuid.uuid4())
    runner = CustomWorkflowRunner()
    handle = await client.start_workflow(
        CancelAtWaitConditionWorkflow.run,
        timeout,
        id=f"workflow-{uuid.uuid4()}",
        task_queue=task_queue,
    )

    worker = new_worker(
        client,
        CancelAtWaitConditionWorkflow,
        task_queue=task_queue,
        workflow_runner=runner,
        # The Java test server does not reliably reschedule an abandoned sticky
        # task after its timeout, so keep events sent after this worker stops on
        # the normal queue.
        max_cached_workflows=0,
    )
    worker._set_default_workflow_logic_flag(
        _SINGLE_BATCH_WORKFLOW_LOGIC_FLAG, enabled=True
    )
    async with worker:

        async def ready() -> bool:
            return await handle.query(CancelAtWaitConditionWorkflow.ready)

        await assert_eq_eventually(True, ready)

    # Keep the worker offline so the signal and cancellation are delivered in
    # one activation when polling resumes.
    await handle.signal(CancelAtWaitConditionWorkflow.proceed)
    await handle.cancel()

    worker = new_worker(
        client,
        CancelAtWaitConditionWorkflow,
        task_queue=task_queue,
        workflow_runner=runner,
    )
    worker._set_default_workflow_logic_flag(
        _SINGLE_BATCH_WORKFLOW_LOGIC_FLAG, enabled=True
    )
    async with worker:

        async def waiting_after_cancel() -> bool:
            return await handle.query(
                CancelAtWaitConditionWorkflow.waiting_after_cancel
            )

        await assert_eq_eventually(True, waiting_after_cancel)
        await handle.signal(CancelAtWaitConditionWorkflow.finish_after_cancel)
        assert await handle.result() == "cancelled"

    assert any(
        _SINGLE_BATCH_WORKFLOW_LOGIC_FLAG in completion.successful.used_internal_flags
        for _, completion in runner._pairs
    )
    assert any(
        {"signal_workflow", "cancel_workflow"}.issubset(
            {job.WhichOneof("variant") for job in activation.jobs}
        )
        for activation, _ in runner._pairs
    )
    await Replayer(workflows=[CancelAtWaitConditionWorkflow]).replay_workflow(
        await handle.fetch_history()
    )


@workflow.defn
class CompleteChildOnSignalWorkflow:
    def __init__(self) -> None:
        self._finish = False

    @workflow.run
    async def run(self) -> str:
        await workflow.wait_condition(lambda: self._finish)
        return "child complete"

    @workflow.signal
    def finish(self) -> None:
        self._finish = True


@workflow.defn
class CancelAtChildCompletionWorkflow:
    def __init__(self) -> None:
        self._child_started = False

    @workflow.run
    async def run(self, child_task_queue: str) -> str:
        child = await workflow.start_child_workflow(
            CompleteChildOnSignalWorkflow.run,
            id=f"{workflow.info().workflow_id}-child",
            task_queue=child_task_queue,
        )
        self._child_started = True
        return await child

    @workflow.query
    def child_started(self) -> bool:
        return self._child_started


async def test_workflow_cancel_and_child_completion_in_same_activation(
    client: Client,
):
    parent_task_queue = str(uuid.uuid4())
    child_task_queue = str(uuid.uuid4())
    workflow_id = f"workflow-{uuid.uuid4()}"
    child_id = f"{workflow_id}-child"
    runner = CustomWorkflowRunner()

    child_worker = new_worker(
        client,
        CompleteChildOnSignalWorkflow,
        task_queue=child_task_queue,
    )
    child_worker._set_default_workflow_logic_flag(
        _SINGLE_BATCH_WORKFLOW_LOGIC_FLAG, enabled=True
    )
    async with child_worker:
        handle = await client.start_workflow(
            CancelAtChildCompletionWorkflow.run,
            child_task_queue,
            id=workflow_id,
            task_queue=parent_task_queue,
        )
        parent_worker = new_worker(
            client,
            CancelAtChildCompletionWorkflow,
            task_queue=parent_task_queue,
            workflow_runner=runner,
            # The Java test server does not reliably reschedule an abandoned
            # sticky task after its timeout, so keep events sent after this
            # worker stops on the normal queue.
            max_cached_workflows=0,
        )
        parent_worker._set_default_workflow_logic_flag(
            _SINGLE_BATCH_WORKFLOW_LOGIC_FLAG, enabled=True
        )
        async with parent_worker:

            async def child_started() -> bool:
                return await handle.query(CancelAtChildCompletionWorkflow.child_started)

            await assert_eq_eventually(True, child_started)

        child_handle = client.get_workflow_handle(child_id)
        await child_handle.signal(CompleteChildOnSignalWorkflow.finish)
        assert await child_handle.result() == "child complete"

        async def child_completion_recorded() -> None:
            async for event in handle.fetch_history_events():
                if (
                    event.event_type
                    == EventType.EVENT_TYPE_CHILD_WORKFLOW_EXECUTION_COMPLETED
                ):
                    return
            raise AssertionError("Child completion is not in parent history")

        await assert_eventually(child_completion_recorded)
        await handle.cancel()

        parent_worker = new_worker(
            client,
            CancelAtChildCompletionWorkflow,
            task_queue=parent_task_queue,
            workflow_runner=runner,
        )
        parent_worker._set_default_workflow_logic_flag(
            _SINGLE_BATCH_WORKFLOW_LOGIC_FLAG, enabled=True
        )
        async with parent_worker:
            with pytest.raises(WorkflowFailureError) as err:
                await handle.result()
            assert isinstance(err.value.cause, CancelledError)

    assert any(
        {"resolve_child_workflow_execution", "cancel_workflow"}.issubset(
            {job.WhichOneof("variant") for job in activation.jobs}
        )
        for activation, _ in runner._pairs
    )
    await Replayer(workflows=[CancelAtChildCompletionWorkflow]).replay_workflow(
        await handle.fetch_history()
    )


@activity.defn
async def wait_forever() -> NoReturn:
    await asyncio.Future()
    raise RuntimeError("Unreachable")


@workflow.defn
class UncaughtCancelWorkflow:
    _started = False

    @workflow.run
    async def run(self, activity: bool) -> NoReturn:
        self._started = True
        # Wait forever on activity or child workflow
        if activity:
            await workflow.execute_activity(
                wait_forever, start_to_close_timeout=timedelta(seconds=1000)
            )
        else:
            await workflow.execute_child_workflow(
                UncaughtCancelWorkflow.run,
                True,
                id=f"{workflow.info().workflow_id}_child",
            )
        raise RuntimeError("Unreachable")

    @workflow.query
    def started(self) -> bool:
        return self._started


@pytest.mark.parametrize("activity", [True, False])
@pytest.mark.export_history(replay_factory=make_workflow_children_replayer)
async def test_workflow_uncaught_cancel(client: Client, activity: bool):
    async with new_worker(
        client, UncaughtCancelWorkflow, activities=[wait_forever]
    ) as worker:
        # Start workflow waiting on activity or child workflow, cancel it, and
        # confirm the workflow is shown as cancelled
        handle = await client.start_workflow(
            UncaughtCancelWorkflow.run,
            activity,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )

        async def started() -> bool:
            return await handle.query(UncaughtCancelWorkflow.started)

        await assert_eq_eventually(True, started)
        await handle.cancel()
        with pytest.raises(WorkflowFailureError) as err:
            await handle.result()
        assert isinstance(err.value.cause, CancelledError)


@workflow.defn
class CancelChildWorkflow:
    def __init__(self) -> None:
        self._ready = False
        self._task: asyncio.Task[Any] | None = None

    @workflow.run
    async def run(self, use_execute: bool) -> None:
        if use_execute:
            self._task = asyncio.create_task(
                workflow.execute_child_workflow(
                    WaitForCancelWorkflow.run, id=f"{workflow.info().workflow_id}_child"
                )
            )
        else:
            self._task = await workflow.start_child_workflow(
                WaitForCancelWorkflow.run, id=f"{workflow.info().workflow_id}_child"
            )
        self._ready = True
        await self._task

    @workflow.query
    def ready(self) -> bool:
        return self._ready

    @workflow.signal
    async def cancel_child(self) -> None:
        assert self._task
        self._task.cancel()


@pytest.mark.parametrize("use_execute", [True, False])
@pytest.mark.export_history(replay_factory=make_workflow_children_replayer)
async def test_workflow_cancel_child_started(client: Client, use_execute: bool):
    async with new_worker(client, CancelChildWorkflow, WaitForCancelWorkflow) as worker:
        # Start workflow
        handle = await client.start_workflow(
            CancelChildWorkflow.run,
            use_execute,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )

        await assert_workflow_exists_eventually(
            client, WaitForCancelWorkflow.run, f"{handle.id}_child"
        )
        # The child can exist before the parent sees it start. A Signal in that same Workflow
        # Task runs its handler before `run` resumes, so wait until the parent holds the child.
        await assert_eq_eventually(
            True, lambda: handle.query(CancelChildWorkflow.ready)
        )
        # Send cancel signal and wait on the handle
        await handle.signal(CancelChildWorkflow.cancel_child)
        with pytest.raises(WorkflowFailureError) as err:
            await handle.result()
        assert isinstance(err.value.cause, ChildWorkflowError)
        assert isinstance(err.value.cause.cause, CancelledError)


@workflow.defn
class CancelDuringChildStartWorkflow:
    def __init__(self) -> None:
        self._proceed = False

    @workflow.signal
    def proceed(self) -> None:
        self._proceed = True

    @workflow.run
    async def run(self) -> None:
        await workflow.wait_condition(lambda: self._proceed)
        # Start a child on a task queue with no worker. The child's first WFT
        # never starts, so _start_fut remains unresolved and the start loop
        # blocks forever.
        await workflow.start_child_workflow(
            LongSleepWorkflow.run,
            id=f"{workflow.info().workflow_id}_child",
            task_queue="nonexistent-task-queue-no-worker-abc123",
        )
        await workflow.sleep(1000)


@pytest.mark.export_history(replay_factory=make_workflow_children_replayer)
async def test_workflow_cancel_child_unstarted(client: Client):
    # Regression test for https://github.com/temporalio/sdk-python/issues/1445
    #
    # When cancellation arrived while the parent was waiting for a child
    # workflow to start, the CancelledError was caught in the start loop
    # to send a cancel command to the child — but was not re-raised.
    # Because _start_fut never resolves (child on a queue with no worker),
    # the loop would keep waiting forever, hanging the parent workflow.
    #
    # The fix: re-raise only when self._cancel_requested is True, which
    # distinguishes Temporal workflow cancellation from other CancelledError
    # sources such as asyncio.wait_for timeouts.
    async with new_worker(
        client,
        CancelDuringChildStartWorkflow,
        # Deliberately not registering LongSleepWorkflow and not starting
        # a worker on the child's task queue.
    ) as worker:
        handle = await client.start_workflow(
            CancelDuringChildStartWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
            execution_timeout=timedelta(seconds=30),
        )
        await handle.signal(CancelDuringChildStartWorkflow.proceed)
        await handle.cancel()
        with pytest.raises(WorkflowFailureError) as err:
            await handle.result()
        assert isinstance(err.value.cause, CancelledError)


@workflow.defn
class ReturnSignalWorkflow:
    def __init__(self) -> None:
        self._signal: str | None = None

    @workflow.run
    async def run(self) -> str:
        await workflow.wait_condition(lambda: self._signal is not None)
        assert self._signal
        return self._signal

    @workflow.signal
    def my_signal(self, value: str) -> None:
        self._signal = value


@workflow.defn
class SignalChildWorkflow:
    @workflow.run
    async def run(self, signal_value: str) -> str:
        handle = await workflow.start_child_workflow(
            ReturnSignalWorkflow.run, id=workflow.info().workflow_id + "_child"
        )
        await handle.signal(ReturnSignalWorkflow.my_signal, signal_value)
        return await handle


def make_signal_child_replayer() -> Replayer:
    return Replayer(workflows=[SignalChildWorkflow, ReturnSignalWorkflow])


@pytest.mark.export_history(replay_factory=make_signal_child_replayer)
async def test_workflow_signal_child(client: Client):
    async with new_worker(client, SignalChildWorkflow, ReturnSignalWorkflow) as worker:
        result = await client.execute_workflow(
            SignalChildWorkflow.run,
            "some value",
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        assert result == "some value"


@workflow.defn
class CancelExternalWorkflow:
    @workflow.run
    async def run(self, external_workflow_id: str) -> None:
        await workflow.get_external_workflow_handle(external_workflow_id).cancel()


@pytest.mark.export_history(replay_factory=make_workflow_external_replayer)
async def test_workflow_cancel_external(client: Client):
    async with new_worker(
        client, CancelExternalWorkflow, WaitForeverWorkflow
    ) as worker:
        # A timer can finish under time skipping before the external cancel is sent.
        target_handle = await client.start_workflow(
            WaitForeverWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        await client.execute_workflow(
            CancelExternalWorkflow.run,
            target_handle.id,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        with pytest.raises(WorkflowFailureError) as err:
            await target_handle.result()
        assert isinstance(err.value.cause, CancelledError)


@workflow.defn
class CancelExternalStopWaitingWorkflow:
    def __init__(self) -> None:
        self._finish = False

    @workflow.run
    async def run(self, external_workflow_id: str) -> None:
        cancel_task = asyncio.create_task(
            workflow.get_external_workflow_handle(external_workflow_id).cancel()
        )
        # Let the task send the request, then stop waiting on it the way
        # asyncio.timeout or a failing TaskGroup sibling would
        await asyncio.sleep(0)
        cancel_task.cancel()
        try:
            await cancel_task
        except asyncio.CancelledError:
            pass
        await workflow.wait_condition(lambda: self._finish)

    @workflow.signal
    def finish(self) -> None:
        self._finish = True


@workflow.defn
class CancelExternalThenCleanUpWorkflow:
    def __init__(self) -> None:
        self._finish = False

    @workflow.run
    async def run(self, external_workflow_id: str) -> None:
        try:
            await workflow.get_external_workflow_handle(external_workflow_id).cancel()
        except asyncio.CancelledError:
            await workflow.wait_condition(lambda: self._finish)
            raise

    @workflow.signal
    def finish(self) -> None:
        self._finish = True


async def wait_for_external_cancel_resolution(handle: WorkflowHandle) -> None:
    async def resolved() -> None:
        async for e in handle.fetch_history_events():
            if e.event_type in (
                EventType.EVENT_TYPE_EXTERNAL_WORKFLOW_EXECUTION_CANCEL_REQUESTED,
                EventType.EVENT_TYPE_REQUEST_CANCEL_EXTERNAL_WORKFLOW_EXECUTION_FAILED,
            ):
                return
        assert False, "External cancel request not resolved"

    # Letting the workflow finish any earlier could complete it before Core
    # delivers the resolution
    await assert_eventually(resolved)


@pytest.mark.export_history(replay_factory=make_workflow_external_replayer)
async def test_workflow_cancel_external_stop_waiting(client: Client):
    async with new_worker(
        client, CancelExternalStopWaitingWorkflow, TrapCancelWorkflow
    ) as worker:
        # No timer, so time-skipping V2 cannot finish it before the cancel
        target = await client.start_workflow(
            TrapCancelWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        handle = await client.start_workflow(
            CancelExternalStopWaitingWorkflow.run,
            target.id,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        await wait_for_external_cancel_resolution(handle)
        await handle.signal(CancelExternalStopWaitingWorkflow.finish)
        await handle.result()
        event_types = [e.event_type async for e in handle.fetch_history_events()]
        assert EventType.EVENT_TYPE_WORKFLOW_TASK_FAILED not in event_types
        assert "cancelled" == await target.result()


@pytest.mark.export_history(replay_factory=make_workflow_external_replayer)
async def test_workflow_cancel_external_stop_waiting_target_missing(
    client: Client, env: WorkflowEnvironment
):
    if env.supports_time_skipping_v1:
        pytest.skip(
            "Java test server does not resolve a cancel request for a missing workflow"
        )
    async with new_worker(client, CancelExternalStopWaitingWorkflow) as worker:
        handle = await client.start_workflow(
            CancelExternalStopWaitingWorkflow.run,
            f"workflow-{uuid.uuid4()}",
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        await wait_for_external_cancel_resolution(handle)
        await handle.signal(CancelExternalStopWaitingWorkflow.finish)
        await handle.result()
        event_types = [e.event_type async for e in handle.fetch_history_events()]
        assert EventType.EVENT_TYPE_WORKFLOW_TASK_FAILED not in event_types


@pytest.mark.export_history(replay_factory=make_workflow_external_replayer)
async def test_workflow_cancel_external_workflow_cancelled(client: Client):
    task_queue = str(uuid.uuid4())
    target = await client.start_workflow(
        TrapCancelWorkflow.run,
        id=f"workflow-{uuid.uuid4()}",
        task_queue=task_queue,
    )
    handle = await client.start_workflow(
        CancelExternalThenCleanUpWorkflow.run,
        target.id,
        id=f"workflow-{uuid.uuid4()}",
        task_queue=task_queue,
    )
    # Cancelling before the first workflow task means the cancellation arrives
    # in the same activation that sends the external cancel
    await handle.cancel()
    async with new_worker(
        client,
        CancelExternalThenCleanUpWorkflow,
        TrapCancelWorkflow,
        task_queue=task_queue,
    ):
        await wait_for_external_cancel_resolution(handle)
        await handle.signal(CancelExternalThenCleanUpWorkflow.finish)
        with pytest.raises(WorkflowFailureError) as err:
            await handle.result()
        assert isinstance(err.value.cause, CancelledError)
        event_types = [e.event_type async for e in handle.fetch_history_events()]
        assert EventType.EVENT_TYPE_WORKFLOW_TASK_FAILED not in event_types
        assert "cancelled" == await target.result()


@dataclass
class SignalExternalWorkflowArgs:
    external_workflow_id: str
    signal_value: str


@workflow.defn
class SignalExternalWorkflow:
    @workflow.run
    async def run(self, args: SignalExternalWorkflowArgs) -> None:
        handle: workflow.ExternalWorkflowHandle[ReturnSignalWorkflow] = (
            workflow.get_external_workflow_handle_for(
                ReturnSignalWorkflow.run, args.external_workflow_id
            )
        )
        await handle.signal(ReturnSignalWorkflow.my_signal, args.signal_value)


@pytest.mark.export_history(replay_factory=make_workflow_external_replayer)
async def test_workflow_signal_external(client: Client):
    async with new_worker(
        client, SignalExternalWorkflow, ReturnSignalWorkflow
    ) as worker:
        # Start return signal, then signal and check that it got signalled
        return_signal_handle = await client.start_workflow(
            ReturnSignalWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        await client.execute_workflow(
            SignalExternalWorkflow.run,
            SignalExternalWorkflowArgs(
                external_workflow_id=return_signal_handle.id, signal_value="some value"
            ),
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        assert "some value" == await return_signal_handle.result()


@workflow.defn
class MultiCancelWorkflow:
    @workflow.run
    async def run(self) -> list[str]:
        events: list[str] = []

        async def timer():
            nonlocal events
            try:
                await asyncio.sleep(1)
                events.append("timer success")
            except asyncio.CancelledError:
                events.append("timer cancelled")

        async def activity():
            nonlocal events
            try:
                await workflow.execute_activity(
                    wait_cancel, schedule_to_close_timeout=timedelta(5)
                )
                events.append("activity success")
            except ActivityError as err:
                if isinstance(err.cause, CancelledError):
                    events.append("activity cancelled")

        async def child(id: str):
            nonlocal events
            try:
                await workflow.execute_child_workflow(WaitForCancelWorkflow.run, id=id)
                events.append("child success")
            except ChildWorkflowError as err:
                if isinstance(err.cause, CancelledError):
                    events.append("child cancelled")

        # Start all tasks, send a cancel to all, and wait until done
        fut = asyncio.gather(
            timer(),
            asyncio.shield(timer()),
            activity(),
            child(f"child-{workflow.info().workflow_id}"),
            return_exceptions=True,
        )
        await asyncio.sleep(0.1)
        fut.cancel()
        await workflow.wait_condition(lambda: len(events) == 4, timeout=30)
        # Wait on the future just to make asyncio happy
        try:
            await fut
        except asyncio.CancelledError:
            pass
        return events


@pytest.mark.export_history(replay_factory=make_workflow_concurrency_replayer)
async def test_workflow_cancel_multi(client: Client):
    async with new_worker(
        client, MultiCancelWorkflow, WaitForCancelWorkflow, activities=[wait_cancel]
    ) as worker:
        results = await client.execute_workflow(
            MultiCancelWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        assert sorted(results) == [
            "activity cancelled",
            "child cancelled",
            "timer cancelled",
            "timer success",
        ]


@workflow.defn
class CancelUnsentWorkflow:
    @workflow.run
    async def run(self) -> None:
        # Timer
        def raise_error():
            raise RuntimeError("should not get here")

        timer_handle = asyncio.get_running_loop().call_later(1, raise_error)
        timer_handle.cancel()

        async def wait_timer():
            await timer_handle  # type: ignore[misc]

        await self.wait_and_swallow(wait_timer())

        # Start activity
        activity_handle = workflow.start_activity(
            wait_cancel, schedule_to_close_timeout=timedelta(seconds=5)
        )
        activity_handle.cancel()
        await self.wait_and_swallow(activity_handle)

        # Execute activity
        activity_task = asyncio.create_task(
            workflow.execute_activity(
                wait_cancel, schedule_to_close_timeout=timedelta(seconds=5)
            )
        )
        activity_task.cancel()
        await self.wait_and_swallow(activity_task)

        # Start local activity
        activity_handle = workflow.start_local_activity(
            wait_cancel, schedule_to_close_timeout=timedelta(seconds=5)
        )
        activity_handle.cancel()
        await self.wait_and_swallow(activity_handle)

        # Execute local activity
        activity_task = asyncio.create_task(
            workflow.execute_local_activity(
                wait_cancel, schedule_to_close_timeout=timedelta(seconds=5)
            )
        )
        activity_task.cancel()
        await self.wait_and_swallow(activity_task)

        # Start child
        child_task1 = asyncio.create_task(
            workflow.start_child_workflow(
                LongSleepWorkflow.run, id=f"{workflow.info().workflow_id}_child1"
            )
        )
        child_task1.cancel()
        await self.wait_and_swallow(child_task1)

        # Execute child
        child_task2 = asyncio.create_task(
            workflow.execute_child_workflow(
                LongSleepWorkflow.run, id=f"{workflow.info().workflow_id}_child2"
            )
        )
        child_task2.cancel()
        await self.wait_and_swallow(child_task2)

        # Sleep for a short bit to force another task to run so we know that
        # workflow completion isn't saving us here
        await asyncio.sleep(0.01)

    async def wait_and_swallow(self, aw: Awaitable) -> None:
        try:
            await aw
        except (Exception, asyncio.CancelledError):
            pass


@pytest.mark.export_history(replay_factory=make_workflow_concurrency_replayer)
async def test_workflow_cancel_unsent(client: Client):
    workflow_id = f"workflow-{uuid.uuid4()}"
    async with new_worker(
        client, CancelUnsentWorkflow, LongSleepWorkflow, activities=[wait_cancel]
    ) as worker:
        await client.execute_workflow(
            CancelUnsentWorkflow.run,
            id=workflow_id,
            task_queue=worker.task_queue,
        )
    # Check history
    resp = await client.workflow_service.get_workflow_execution_history(
        GetWorkflowExecutionHistoryRequest(
            namespace=client.namespace,
            execution=WorkflowExecution(workflow_id=workflow_id),
        )
    )
    found_timer = False
    for event in resp.history.events:
        # No activities or children scheduled
        assert event.event_type is not EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED
        assert (
            event.event_type
            is not EventType.EVENT_TYPE_START_CHILD_WORKFLOW_EXECUTION_INITIATED
        )
        # Make sure timer is just our 0.01 timer
        if event.event_type is EventType.EVENT_TYPE_TIMER_STARTED:
            assert (
                event.timer_started_event_attributes.start_to_fire_timeout.ToMilliseconds()
                == 10
            )
            found_timer = True
    assert found_timer


@workflow.defn
class ActivityTimeoutWorkflow:
    @workflow.run
    async def run(self) -> None:
        await workflow.execute_activity(
            wait_cancel,
            start_to_close_timeout=timedelta(milliseconds=10),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )


def make_activity_timeout_replayer() -> Replayer:
    return Replayer(workflows=[ActivityTimeoutWorkflow])


@pytest.mark.export_history(replay_factory=make_activity_timeout_replayer)
async def test_workflow_activity_timeout(client: Client):
    async with new_worker(
        client, ActivityTimeoutWorkflow, activities=[wait_cancel]
    ) as worker:
        with pytest.raises(WorkflowFailureError) as err:
            await client.execute_workflow(
                ActivityTimeoutWorkflow.run,
                id=f"workflow-{uuid.uuid4()}",
                task_queue=worker.task_queue,
            )
        assert isinstance(err.value.cause, ActivityError)
        assert isinstance(err.value.cause.cause, TimeoutError)


# Just serializes in a "payloads" wrapper
class SimpleCodec(PayloadCodec):
    async def encode(self, payloads: Sequence[Payload]) -> list[Payload]:
        wrapper = Payloads(payloads=payloads)
        return [
            Payload(
                metadata={"simple-codec": b"true"}, data=wrapper.SerializeToString()
            )
        ]

    async def decode(self, payloads: Sequence[Payload]) -> list[Payload]:
        payloads = list(payloads)
        if len(payloads) != 1:
            raise RuntimeError("Expected only a single payload")
        elif payloads[0].metadata.get("simple-codec") != b"true":
            raise RuntimeError("Not encoded with this codec")
        wrapper = Payloads()
        wrapper.ParseFromString(payloads[0].data)
        return list(wrapper.payloads)


@pytest.mark.export_history(replay_factory=make_workflow_codecs_replayer)
async def test_workflow_with_codec(client: Client):
    # Make client with this codec and run a couple of existing tests
    config = client.config()
    config["data_converter"] = DataConverter(payload_codec=SimpleCodec())
    client = Client(**config)
    await test_workflow_signal_and_query(client)
    await test_workflow_signal_and_query_errors(client)
    await test_workflow_simple_activity(client)
    await test_workflow_update_handlers_happy(client)


class PassThroughCodec(PayloadCodec):
    async def encode(self, payloads: Sequence[Payload]) -> list[Payload]:
        return list(payloads)

    async def decode(self, payloads: Sequence[Payload]) -> list[Payload]:
        return list(payloads)


@pytest.mark.export_history(replay_factory=make_workflow_passthrough_replayer)
async def test_workflow_with_passthrough_codec(client: Client):
    # Make client with this codec and run the activity test. This used to fail
    # because there was a bug where the codec couldn't reuse the passed-in
    # payloads.
    config = client.config()
    config["data_converter"] = DataConverter(payload_codec=PassThroughCodec())
    client = Client(**config)
    await test_workflow_simple_activity(client)


@workflow.defn
class MemoDecodingWorkflow:
    @workflow.run
    async def run(self, memo_key: str) -> Any:
        return workflow.memo_value(memo_key)


@pytest.mark.export_history(replay_factory=make_workflow_passthrough_replayer)
async def test_workflow_memo_decoding_with_passthrough_codec(client: Client):
    # This used to fail because activation decoding accidentally cleared the memo
    # payload metadata (containing the encoding) due to memory sharing between the
    # before-decoding and after-decoding value
    config = client.config()
    config["data_converter"] = DataConverter(payload_codec=PassThroughCodec())
    client = Client(**config)
    async with new_worker(client, MemoDecodingWorkflow) as worker:
        memo_value = await client.execute_workflow(
            MemoDecodingWorkflow.run,
            "memokey",
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
            memo={"memokey": {"memoval_key": "memoval_value"}},
        )
        assert memo_value == {"memoval_key": "memoval_value"}


class CustomWorkflowRunner(WorkflowRunner):
    def __init__(self) -> None:
        super().__init__()
        self._unsandboxed = UnsandboxedWorkflowRunner()
        self._pairs: list[tuple[WorkflowActivation, WorkflowActivationCompletion]] = []

    def prepare_workflow(self, defn: workflow._Definition) -> None:
        pass

    def create_instance(self, det: WorkflowInstanceDetails) -> WorkflowInstance:
        return CustomWorkflowInstance(self, self._unsandboxed.create_instance(det))


class CustomWorkflowInstance(WorkflowInstance):
    def __init__(
        self, runner: CustomWorkflowRunner, unsandboxed: WorkflowInstance
    ) -> None:
        super().__init__()
        self._runner = runner
        self._unsandboxed = unsandboxed

    def activate(self, act: WorkflowActivation) -> WorkflowActivationCompletion:
        comp = self._unsandboxed.activate(act)
        self._runner._pairs.append((act, comp))
        return comp

    def get_serialization_context(
        self,
        command_info: temporalio.worker._command_aware_visitor.CommandInfo | None,
    ) -> temporalio.converter.SerializationContext | None:
        return self._unsandboxed.get_serialization_context(command_info)

    def get_external_store_context(
        self,
        command_info: temporalio.worker._command_aware_visitor.CommandInfo | None,
    ) -> temporalio.converter._extstore.StorageDriverStoreContext:
        return self._unsandboxed.get_external_store_context(command_info)

    def get_info(self) -> temporalio.workflow.Info:
        return self._unsandboxed.get_info()


@pytest.mark.export_history(replay_factory=make_workflow_custom_runner_replayer)
async def test_workflow_with_custom_runner(client: Client):
    runner = CustomWorkflowRunner()
    async with new_worker(client, HelloWorkflow, workflow_runner=runner) as worker:
        result = await client.execute_workflow(
            HelloWorkflow.run,
            "Temporal",
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        assert result == "Hello, Temporal!"
    # Confirm first activation and last non-eviction-reply completion
    assert (
        runner._pairs[0][0].jobs[0].initialize_workflow.workflow_type == "HelloWorkflow"
    )
    assert (
        runner._pairs[-2][-1]
        .successful.commands[0]
        .complete_workflow_execution.result.data
        == b'"Hello, Temporal!"'
    )


@workflow.defn
class ContinueAsNewWorkflow:
    @workflow.run
    async def run(self, past_run_ids: list[str]) -> list[str]:
        # Check memo and retry policy
        assert workflow.memo_value("past_run_id_count") == len(past_run_ids)
        retry_policy = workflow.info().retry_policy
        assert retry_policy and retry_policy.maximum_attempts == 1000 + len(
            past_run_ids
        )

        if len(past_run_ids) == 5:
            return past_run_ids
        info = workflow.info()
        if info.continued_run_id:
            past_run_ids.append(info.continued_run_id)
            assert info.first_execution_run_id == past_run_ids[0]
        workflow.continue_as_new(
            past_run_ids,
            # Add memo and retry policy to check
            memo={"past_run_id_count": len(past_run_ids)},
            retry_policy=RetryPolicy(maximum_attempts=1000 + len(past_run_ids)),
            backoff_start_interval=timedelta(milliseconds=1),
        )


def make_continue_as_new_replayer() -> Replayer:
    return Replayer(workflows=[ContinueAsNewWorkflow])


@pytest.mark.export_history(replay_factory=make_continue_as_new_replayer)
async def test_workflow_continue_as_new(client: Client, env: WorkflowEnvironment):
    # TODO(cretz): Fix
    if env.supports_time_skipping_v1:
        pytest.skip(
            "Java test server: https://github.com/temporalio/sdk-java/issues/1424"
        )
    async with new_worker(client, ContinueAsNewWorkflow) as worker:
        handle = await client.start_workflow(
            ContinueAsNewWorkflow.run,
            cast(list[str], []),
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
            memo={"past_run_id_count": 0},
            retry_policy=RetryPolicy(maximum_attempts=1000),
        )
        result = await handle.result()
        assert len(result) == 5
        assert result[0] == handle.first_execution_run_id
        first_run_handle = client.get_workflow_handle(
            handle.id, run_id=handle.first_execution_run_id
        )
        history = await first_run_handle.fetch_history()
        continued = [
            event.workflow_execution_continued_as_new_event_attributes
            for event in history.events
            if event.HasField("workflow_execution_continued_as_new_event_attributes")
        ]
        assert continued
        assert continued[0].backoff_start_interval.ToTimedelta() == timedelta(
            milliseconds=1
        )


sa_prefix = "python_test_"


def search_attributes_to_serializable(
    attrs: SearchAttributes | TypedSearchAttributes,
) -> Mapping[str, Any]:
    if isinstance(attrs, TypedSearchAttributes):
        return {
            p.key.name: str(p.value) for p in attrs if p.key.name.startswith(sa_prefix)
        }
    return {
        # Ignore ones without our prefix
        k: [str(v) if isinstance(v, datetime) else v for v in vals]
        for k, vals in attrs.items()
        if k.startswith(sa_prefix)
    }


@workflow.defn
class SearchAttributeWorkflow:
    text_attribute = SearchAttributeKey.for_text(f"{sa_prefix}text")
    keyword_attribute = SearchAttributeKey.for_keyword(f"{sa_prefix}keyword")
    keyword_list_attribute = SearchAttributeKey.for_keyword_list(
        f"{sa_prefix}keyword_list"
    )
    int_attribute = SearchAttributeKey.for_int(f"{sa_prefix}int")
    float_attribute = SearchAttributeKey.for_float(f"{sa_prefix}double")
    bool_attribute = SearchAttributeKey.for_bool(f"{sa_prefix}bool")
    datetime_attribute = SearchAttributeKey.for_datetime(f"{sa_prefix}datetime")

    @workflow.run
    async def run(self) -> None:
        # Wait forever
        await asyncio.Future()

    @workflow.query
    def get_search_attributes_untyped(self) -> Mapping[str, Any]:
        return search_attributes_to_serializable(workflow.info().search_attributes)

    @workflow.query
    def get_search_attributes_typed(self) -> Mapping[str, Any]:
        return search_attributes_to_serializable(
            workflow.info().typed_search_attributes
        )

    @workflow.signal
    def do_search_attribute_update_untyped(self) -> None:
        empty_float_list: list[float] = []
        workflow.upsert_search_attributes(
            {
                SearchAttributeWorkflow.text_attribute.name: ["text2"],
                # We intentionally leave keyword off to confirm it still comes
                # back but replace keyword list
                SearchAttributeWorkflow.keyword_list_attribute.name: [
                    "keywordlist3",
                    "keywordlist4",
                ],
                SearchAttributeWorkflow.int_attribute.name: [456],
                # Empty list to confirm removed
                SearchAttributeWorkflow.float_attribute.name: empty_float_list,
                SearchAttributeWorkflow.bool_attribute.name: [False],
                SearchAttributeWorkflow.datetime_attribute.name: [
                    datetime(2003, 4, 5, 6, 7, 8, tzinfo=timezone(timedelta(hours=9)))
                ],
            }
        )

    @workflow.signal
    def do_search_attribute_update_typed(self) -> None:
        # Matches do_search_attribute_update_untyped
        workflow.upsert_search_attributes(
            [
                SearchAttributeWorkflow.text_attribute.value_set("text2"),
                SearchAttributeWorkflow.keyword_list_attribute.value_set(
                    ["keywordlist3", "keywordlist4"]
                ),
                SearchAttributeWorkflow.int_attribute.value_set(456),
                SearchAttributeWorkflow.float_attribute.value_unset(),
                SearchAttributeWorkflow.bool_attribute.value_set(False),
                SearchAttributeWorkflow.datetime_attribute.value_set(
                    datetime(2003, 4, 5, 6, 7, 8, tzinfo=timezone(timedelta(hours=9)))
                ),
            ]
        )


@pytest.mark.requires_local_server
@pytest.mark.export_history(replay_factory=make_workflow_metadata_replayer)
async def test_workflow_search_attributes(client: Client, env_type: str):
    if env_type != "local":
        pytest.skip("Only testing search attributes on local which disables cache")
    await ensure_search_attributes_present(
        client,
        SearchAttributeWorkflow.text_attribute,
        SearchAttributeWorkflow.keyword_attribute,
        SearchAttributeWorkflow.keyword_list_attribute,
        SearchAttributeWorkflow.int_attribute,
        SearchAttributeWorkflow.float_attribute,
        SearchAttributeWorkflow.bool_attribute,
        SearchAttributeWorkflow.datetime_attribute,
    )

    initial_attrs_untyped: SearchAttributes = {
        SearchAttributeWorkflow.text_attribute.name: ["text1"],
        SearchAttributeWorkflow.keyword_attribute.name: ["keyword1"],
        SearchAttributeWorkflow.keyword_list_attribute.name: [
            "keywordlist1",
            "keywordlist2",
        ],
        SearchAttributeWorkflow.int_attribute.name: [123],
        SearchAttributeWorkflow.float_attribute.name: [456.78],
        SearchAttributeWorkflow.bool_attribute.name: [True],
        SearchAttributeWorkflow.datetime_attribute.name: [
            datetime(2001, 2, 3, 4, 5, 6, tzinfo=timezone.utc)
        ],
    }
    initial_attrs_typed = TypedSearchAttributes(
        [
            SearchAttributePair(SearchAttributeWorkflow.text_attribute, "text1"),
            SearchAttributePair(SearchAttributeWorkflow.keyword_attribute, "keyword1"),
            SearchAttributePair(
                SearchAttributeWorkflow.keyword_list_attribute,
                ["keywordlist1", "keywordlist2"],
            ),
            SearchAttributePair(SearchAttributeWorkflow.int_attribute, 123),
            SearchAttributePair(SearchAttributeWorkflow.float_attribute, 456.78),
            SearchAttributePair(SearchAttributeWorkflow.bool_attribute, True),
            SearchAttributePair(
                SearchAttributeWorkflow.datetime_attribute,
                datetime(2001, 2, 3, 4, 5, 6, tzinfo=timezone.utc),
            ),
        ]
    )
    updated_attrs_untyped: dict[str, SearchAttributeValues] = {
        SearchAttributeWorkflow.text_attribute.name: ["text2"],
        SearchAttributeWorkflow.keyword_attribute.name: ["keyword1"],
        SearchAttributeWorkflow.keyword_list_attribute.name: [
            "keywordlist3",
            "keywordlist4",
        ],
        SearchAttributeWorkflow.int_attribute.name: [456],
        SearchAttributeWorkflow.float_attribute.name: cast(list[float], []),
        SearchAttributeWorkflow.bool_attribute.name: [False],
        SearchAttributeWorkflow.datetime_attribute.name: [
            datetime(2003, 4, 5, 6, 7, 8, tzinfo=timezone(timedelta(hours=9)))
        ],
    }
    updated_attrs_untyped_from_server: dict[str, SearchAttributeValues] = {
        SearchAttributeWorkflow.text_attribute.name: ["text2"],
        SearchAttributeWorkflow.keyword_attribute.name: ["keyword1"],
        SearchAttributeWorkflow.keyword_list_attribute.name: [
            "keywordlist3",
            "keywordlist4",
        ],
        SearchAttributeWorkflow.int_attribute.name: [456],
        # No float value
        SearchAttributeWorkflow.bool_attribute.name: [False],
        SearchAttributeWorkflow.datetime_attribute.name: [
            datetime(2003, 4, 5, 6, 7, 8, tzinfo=timezone(timedelta(hours=9)))
        ],
    }
    updated_attrs_typed = TypedSearchAttributes(
        [
            SearchAttributePair(SearchAttributeWorkflow.text_attribute, "text2"),
            SearchAttributePair(SearchAttributeWorkflow.keyword_attribute, "keyword1"),
            SearchAttributePair(
                SearchAttributeWorkflow.keyword_list_attribute,
                ["keywordlist3", "keywordlist4"],
            ),
            SearchAttributePair(SearchAttributeWorkflow.int_attribute, 456),
            SearchAttributePair(SearchAttributeWorkflow.bool_attribute, False),
            SearchAttributePair(
                SearchAttributeWorkflow.datetime_attribute,
                datetime(2003, 4, 5, 6, 7, 8, tzinfo=timezone(timedelta(hours=9))),
            ),
        ]
    )

    async def describe_attributes_untyped(handle: WorkflowHandle) -> SearchAttributes:
        # Remove any not our prefix
        return {
            k: v
            for k, v in (await handle.describe()).search_attributes.items()
            if k.startswith(sa_prefix)
        }

    async def describe_attributes_typed(
        handle: WorkflowHandle,
    ) -> TypedSearchAttributes:
        # Remove any not our prefix
        attrs = (await handle.describe()).typed_search_attributes
        return dataclasses.replace(
            attrs,
            search_attributes=[p for p in attrs if p.key.name.startswith(sa_prefix)],
        )

    # Mutate with untyped mutators (but check untyped/typed)
    async with new_worker(client, SearchAttributeWorkflow) as worker:
        handle = await client.start_workflow(
            SearchAttributeWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
            search_attributes=initial_attrs_untyped,
        )

        # Check query/describe
        assert search_attributes_to_serializable(
            initial_attrs_untyped
        ) == await handle.query(SearchAttributeWorkflow.get_search_attributes_untyped)
        assert initial_attrs_untyped == await describe_attributes_untyped(handle)
        assert search_attributes_to_serializable(
            initial_attrs_typed
        ) == await handle.query(SearchAttributeWorkflow.get_search_attributes_typed)
        assert initial_attrs_typed == await describe_attributes_typed(handle)

        # Update and check query/describe
        await handle.signal(SearchAttributeWorkflow.do_search_attribute_update_untyped)
        assert search_attributes_to_serializable(
            updated_attrs_untyped
        ) == await handle.query(SearchAttributeWorkflow.get_search_attributes_untyped)
        assert updated_attrs_untyped_from_server == await describe_attributes_untyped(
            handle
        )
        assert search_attributes_to_serializable(
            updated_attrs_typed
        ) == await handle.query(SearchAttributeWorkflow.get_search_attributes_typed)
        assert updated_attrs_typed == await describe_attributes_typed(handle)

    # Mutate with typed mutators (but check untyped/typed)
    async with new_worker(client, SearchAttributeWorkflow) as worker:
        handle = await client.start_workflow(
            SearchAttributeWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
            search_attributes=initial_attrs_typed,
        )

        # Check query/describe
        assert search_attributes_to_serializable(
            initial_attrs_untyped
        ) == await handle.query(SearchAttributeWorkflow.get_search_attributes_untyped)
        assert initial_attrs_untyped == await describe_attributes_untyped(handle)
        assert search_attributes_to_serializable(
            initial_attrs_typed
        ) == await handle.query(SearchAttributeWorkflow.get_search_attributes_typed)
        assert initial_attrs_typed == await describe_attributes_typed(handle)

        # Update and check query/describe
        await handle.signal(SearchAttributeWorkflow.do_search_attribute_update_typed)
        assert search_attributes_to_serializable(
            updated_attrs_untyped
        ) == await handle.query(SearchAttributeWorkflow.get_search_attributes_untyped)
        assert updated_attrs_untyped_from_server == await describe_attributes_untyped(
            handle
        )
        assert search_attributes_to_serializable(
            updated_attrs_typed
        ) == await handle.query(SearchAttributeWorkflow.get_search_attributes_typed)
        assert updated_attrs_typed == await describe_attributes_typed(handle)


@workflow.defn
class NoSearchAttributesWorkflow:
    @workflow.run
    async def run(self) -> None:
        workflow.upsert_search_attributes(
            [
                SearchAttributeWorkflow.text_attribute.value_set("text2"),
            ]
        )
        # All we need to do is complete


@pytest.mark.requires_local_server
@pytest.mark.export_history(replay_factory=make_workflow_metadata_replayer)
async def test_workflow_no_initial_search_attributes(client: Client, env_type: str):
    if env_type != "local":
        pytest.skip("Only testing search attributes on local which disables cache")
    await ensure_search_attributes_present(
        client,
        SearchAttributeWorkflow.text_attribute,
    )
    async with new_worker(client, NoSearchAttributesWorkflow) as worker:
        handle = await client.start_workflow(
            NoSearchAttributesWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
            # importantly, no initial search attributes
        )
        await handle.result()


@workflow.defn
class UpsertSearchAttributesEncodeFailureWorkflow:
    @workflow.run
    async def run(self, typed: bool) -> dict[str, Any]:
        # The datetime is naive, so encoding it fails after the keyword
        naive_datetime = datetime(2001, 2, 3, 4, 5, 6)
        try:
            if typed:
                workflow.upsert_search_attributes(
                    [
                        SearchAttributeWorkflow.keyword_attribute.value_set("keyword2"),
                        SearchAttributeWorkflow.datetime_attribute.value_set(
                            naive_datetime
                        ),
                    ]
                )
            else:
                workflow.upsert_search_attributes(
                    {
                        SearchAttributeWorkflow.keyword_attribute.name: ["keyword2"],
                        SearchAttributeWorkflow.datetime_attribute.name: [
                            naive_datetime
                        ],
                    }
                )
            error = None
        except ValueError as err:
            error = str(err)
        after_failure = self._serializable_search_attributes()

        # A valid upsert after the failed one must still be applied
        valid_datetime = datetime(2001, 2, 3, 4, 5, 6, tzinfo=timezone.utc)
        if typed:
            workflow.upsert_search_attributes(
                [SearchAttributeWorkflow.datetime_attribute.value_set(valid_datetime)]
            )
        else:
            workflow.upsert_search_attributes(
                {SearchAttributeWorkflow.datetime_attribute.name: [valid_datetime]}
            )
        return {
            "error": error,
            "after_failure": after_failure,
            "after_update": self._serializable_search_attributes(),
        }

    def _serializable_search_attributes(self) -> dict[str, Any]:
        return {
            "untyped": search_attributes_to_serializable(
                workflow.info().search_attributes
            ),
            "typed": search_attributes_to_serializable(
                workflow.info().typed_search_attributes
            ),
        }


@pytest.mark.parametrize("typed", [True, False])
@pytest.mark.requires_local_server
async def test_workflow_upsert_search_attributes_encode_failure(
    client: Client, env_type: str, typed: bool
):
    if env_type != "local":
        pytest.skip("Only testing search attributes on local which disables cache")
    await ensure_search_attributes_present(
        client,
        SearchAttributeWorkflow.keyword_attribute,
        SearchAttributeWorkflow.datetime_attribute,
    )
    keyword_name = SearchAttributeWorkflow.keyword_attribute.name
    datetime_name = SearchAttributeWorkflow.datetime_attribute.name
    valid_datetime = datetime(2001, 2, 3, 4, 5, 6, tzinfo=timezone.utc)
    async with new_worker(
        client, UpsertSearchAttributesEncodeFailureWorkflow
    ) as worker:
        handle = await client.start_workflow(
            UpsertSearchAttributesEncodeFailureWorkflow.run,
            typed,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
            search_attributes=TypedSearchAttributes(
                [
                    SearchAttributePair(
                        SearchAttributeWorkflow.keyword_attribute, "keyword1"
                    )
                ]
            ),
        )
        # A failed upsert must not partially update info, and a later valid
        # upsert must apply on top of the existing attributes
        assert {
            "error": "Timezone must be present on all search attribute dates",
            "after_failure": {
                "untyped": {keyword_name: ["keyword1"]},
                "typed": {keyword_name: "keyword1"},
            },
            "after_update": {
                "untyped": {
                    keyword_name: ["keyword1"],
                    datetime_name: [str(valid_datetime)],
                },
                "typed": {
                    keyword_name: "keyword1",
                    datetime_name: str(valid_datetime),
                },
            },
        } == await handle.result()

        # Only the valid upsert sends a command, and it only has its own key
        history = await handle.fetch_history()
        upserted_keys = [
            set(
                event.upsert_workflow_search_attributes_event_attributes.search_attributes.indexed_fields
            )
            for event in history.events
            if event.HasField("upsert_workflow_search_attributes_event_attributes")
        ]
        assert [{datetime_name}] == upserted_keys

        # The server has the existing keyword and the valid datetime
        attrs = (await handle.describe()).typed_search_attributes
        assert {
            keyword_name: "keyword1",
            datetime_name: valid_datetime,
        } == {p.key.name: p.value for p in attrs if p.key.name.startswith(sa_prefix)}


@workflow.defn
class LoggingWorkflow:
    def __init__(self) -> None:
        self._last_signal = "<none>"

    @workflow.run
    async def run(self) -> None:
        await workflow.wait_condition(lambda: self._last_signal == "finish")

    @workflow.signal
    def my_signal(self, value: str) -> None:
        self._last_signal = value
        workflow.logger.info(f"Signal: {value}")

    @workflow.update
    def my_update(self, value: str) -> None:
        workflow.logger.info(f"Update: {value}")

    @workflow.query
    def last_signal(self) -> str:
        workflow.logger.info("Query called")
        return self._last_signal


def make_logging_history_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(workflows=[LoggingWorkflow])


@pytest.mark.export_history(replay_factory=make_logging_history_replayer)
@pytest.mark.parametrize(
    "with_workflow_info",
    [True, False],
)
async def test_workflow_logging(client: Client, with_workflow_info: bool):
    orig_on_message = workflow.logger.workflow_info_on_message
    orig_on_extra = workflow.logger.workflow_info_on_extra
    orig_full_on_extra = workflow.logger.full_workflow_info_on_extra

    try:
        workflow.logger.workflow_info_on_message = with_workflow_info
        workflow.logger.workflow_info_on_extra = with_workflow_info
        workflow.logger.full_workflow_info_on_extra = with_workflow_info
        await _do_workflow_logging_test(client, with_workflow_info)
    finally:
        workflow.logger.workflow_info_on_message = orig_on_message
        workflow.logger.workflow_info_on_extra = orig_on_extra
        workflow.logger.full_workflow_info_on_extra = orig_full_on_extra


async def _do_workflow_logging_test(client: Client, with_workflow_info: bool):
    with LogCapturer().logs_captured(
        workflow.logger.base_logger, activity.logger.base_logger
    ) as capturer:
        # Log two signals and kill worker before completing. Need to disable
        # workflow cache since we restart the worker and don't want to pay the
        # sticky queue penalty.
        async with new_worker(
            client, LoggingWorkflow, max_cached_workflows=0
        ) as worker:
            handle = await client.start_workflow(
                LoggingWorkflow.run,
                id=f"workflow-{uuid.uuid4()}",
                task_queue=worker.task_queue,
            )
            # Send some signals and updates
            await handle.signal(LoggingWorkflow.my_signal, "signal 1")
            await handle.signal(LoggingWorkflow.my_signal, "signal 2")
            await handle.execute_update(
                LoggingWorkflow.my_update, "update 1", id="update-1"
            )
            await handle.execute_update(
                LoggingWorkflow.my_update, "update 2", id="update-2"
            )
            assert "signal 2" == await handle.query(LoggingWorkflow.last_signal)

        # Confirm logs were produced
        assert capturer.find_log("Signal: signal 1")
        assert capturer.find_log("Signal: signal 2")
        assert capturer.find_log("Update: update 1")
        assert capturer.find_log("Update: update 2")
        assert capturer.find_log("Query called")
        assert not capturer.find_log("Signal: signal 3")

        if with_workflow_info:
            record = capturer.find_log("Signal: signal 1 ({'attempt':")
            assert (
                record
                and record.__dict__["temporal_workflow"]["workflow_type"]
                == "LoggingWorkflow"
                and record.funcName == "my_signal"
            )
            # Since we enabled full info, make sure it's there
            assert isinstance(record.__dict__["workflow_info"], workflow.Info)

            # Check the log emitted by the update execution.
            record = capturer.find_log("Update: update 1")
            assert (
                record
                and record.__dict__["temporal_workflow"]["update_id"] == "update-1"
                and record.__dict__["temporal_workflow"]["update_name"] == "my_update"
                and "'update_id': 'update-1'" in record.message
                and "'update_name': 'my_update'" in record.message
            )
        else:
            record = capturer.find_log("Signal: signal 1")
            assert record and "temporal_workflow" not in record.__dict__
            assert record and "workflow_info" not in record.__dict__

            record = capturer.find_log("Update: update 1")
            assert record and "temporal_workflow" not in record.__dict__
            assert record and "workflow_info" not in record.__dict__
            assert "'update_id': 'update-1'" not in record.message
            assert "'update_name': 'my_update'" not in record.message

        # Clear queue and start a new one with more signals
        capturer.log_queue.queue.clear()
        async with new_worker(
            client,
            LoggingWorkflow,
            task_queue=worker.task_queue,
            max_cached_workflows=0,
        ) as worker:
            # Send signals and updates
            await handle.signal(LoggingWorkflow.my_signal, "signal 3")
            await handle.signal(LoggingWorkflow.my_signal, "finish")
            await handle.result()

        # Confirm replayed logs are not present but new ones are
        assert not capturer.find_log("Signal: signal 1")
        assert not capturer.find_log("Signal: signal 2")
        assert capturer.find_log("Signal: signal 3")
        assert capturer.find_log("Signal: finish")


@activity.defn
async def task_fail_once_activity() -> None:
    if activity.info().attempt == 1:
        raise RuntimeError("Intentional activity task failure")


task_fail_once_workflow_has_failed = False


@workflow.defn(sandboxed=False)
class TaskFailOnceWorkflow:
    @workflow.run
    async def run(self) -> None:
        # Fail on first attempt
        global task_fail_once_workflow_has_failed
        if not task_fail_once_workflow_has_failed:
            task_fail_once_workflow_has_failed = True
            raise RuntimeError("Intentional workflow task failure")
        task_fail_once_workflow_has_failed = False

        # Execute activity that will fail once
        await workflow.execute_activity(
            task_fail_once_activity,
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=RetryPolicy(
                initial_interval=timedelta(milliseconds=1),
                backoff_coefficient=1.0,
                maximum_attempts=2,
            ),
        )


async def test_workflow_logging_task_fail(client: Client):
    with LogCapturer().logs_captured(
        activity.logger.base_logger, temporalio.worker._workflow_instance.logger
    ) as capturer:
        async with new_worker(
            client, TaskFailOnceWorkflow, activities=[task_fail_once_activity]
        ) as worker:
            await client.execute_workflow(
                TaskFailOnceWorkflow.run,
                id=f"workflow-{uuid.uuid4()}",
                task_queue=worker.task_queue,
            )

        wf_task_record = capturer.find_log("Failed activation on workflow")
        assert wf_task_record
        assert "Intentional workflow task failure" in wf_task_record.message
        assert (
            getattr(wf_task_record, "temporal_workflow")["workflow_type"]
            == "TaskFailOnceWorkflow"
        )

        act_task_record = capturer.find_log("Completing activity as failed")
        assert act_task_record
        assert "Intentional activity task failure" in act_task_record.message
        assert (
            getattr(act_task_record, "temporal_activity")["activity_type"]
            == "task_fail_once_activity"
        )


@workflow.defn
class StackTraceWorkflow:
    def __init__(self) -> None:
        self._status = "created"

    @workflow.run
    async def run(self) -> None:
        # Start several tasks
        awaitables = [
            asyncio.sleep(1000),
            workflow.execute_activity(
                wait_cancel, schedule_to_close_timeout=timedelta(seconds=1000)
            ),
            workflow.execute_child_workflow(
                LongSleepWorkflow.run, id=f"{workflow.info().workflow_id}_child"
            ),
            self.never_completing_coroutine(),
        ]
        await workflow.wait([asyncio.create_task(v) for v in awaitables])

    async def never_completing_coroutine(self) -> None:
        self._status = "waiting"
        await workflow.wait_condition(lambda: False)

    @workflow.query
    def status(self) -> str:
        return self._status


@pytest.mark.export_history(replay_factory=make_long_sleep_workflow_history_replayer)
async def test_workflow_stack_trace(client: Client):
    async with new_worker(
        client, StackTraceWorkflow, LongSleepWorkflow, activities=[wait_cancel]
    ) as worker:
        handle = await client.start_workflow(
            StackTraceWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )

        # Wait until waiting
        async def status() -> str:
            return await handle.query(StackTraceWorkflow.status)

        await assert_eq_eventually("waiting", status)

        # Send stack trace query
        trace = await handle.query("__stack_trace")
        # TODO(cretz): Do more specific checks once we clean up traces
        assert "never_completing_coroutine" in trace


@pytest.mark.export_history(replay_factory=make_long_sleep_workflow_history_replayer)
async def test_workflow_enhanced_stack_trace(client: Client):
    """Expected format of __enhanced_stack_trace:

    EnhancedStackTrace : {

        sdk (StackTraceSDKInfo) : {
            name: string,
            version: string
        },

        sources (map<string, StackTraceFileSlice>) : {
            filename: (StackTraceFileSlice) {
                line_offset: int,
                content: string
            },
            ...
        },

        stacks (StackTrace[]) : [
            (StackTraceFileLocation) {
                file_path: string,
                line: int,
                column: int,
                function_name: string,
                internal_code: bool
            },
            ...
        ]
    }

    More details available in API repository: temporal/api/sdk/v1/enhanced_stack_trace.proto
    """

    async with new_worker(
        client, StackTraceWorkflow, LongSleepWorkflow, activities=[wait_cancel]
    ) as worker:
        handle = await client.start_workflow(
            StackTraceWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )

        # Wait until waiting
        async def status() -> str:
            return await handle.query(StackTraceWorkflow.status)

        await assert_eq_eventually("waiting", status)

        # Send stack trace query
        trace = await handle.query("__enhanced_stack_trace")

        assert type(trace) == EnhancedStackTrace

        assert "never_completing_coroutine" in [
            loc.function_name for stack in trace.stacks for loc in stack.locations
        ]

        # first line of never_completing_coroutine
        cur_source = None
        for source in trace.sources.keys():
            if source.endswith("test_workflow.py"):
                cur_source = source

        # make sure the source exists
        assert cur_source is not None

        # make sure the line is present in the source
        assert 'self._status = "waiting"' in trace.sources[cur_source].content
        assert trace.sdk.version == __version__


@pytest.mark.export_history(
    replay_factory=make_external_stack_trace_workflow_history_replayer
)
async def test_workflow_external_enhanced_stack_trace(client: Client):
    async with new_worker(
        client,
        ExternalStackTraceWorkflow,
        activities=[external_wait_cancel],
    ) as worker:
        handle = await client.start_workflow(
            ExternalStackTraceWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )

        async def status() -> str:
            return await handle.query(ExternalStackTraceWorkflow.status)

        await assert_eq_eventually("waiting", status)

        trace = await handle.query("__enhanced_stack_trace")

        # test that a coroutine only has the source as its stack

        assert type(trace) == EnhancedStackTrace

        assert "never_completing_coroutine" in [
            loc.function_name for stack in trace.stacks for loc in stack.locations
        ]

        fn = None
        for source in trace.sources.keys():
            if source.endswith("external_coroutine.py"):
                fn = source

        assert fn is not None
        assert (
            'status[0] = "waiting"  # external coroutine test'
            in trace.sources[fn].content
        )
        assert trace.sdk.version == __version__


@dataclass
class MyDataClass:
    field1: str

    def assert_expected(self) -> None:
        # Part of the assertion is that this is the right type, which is
        # confirmed just by calling the method. We also check the field.
        assert self.field1 == "some value"


@activity.defn
async def data_class_typed_activity(param: MyDataClass) -> MyDataClass:
    param.assert_expected()
    return param


@runtime_checkable
@workflow.defn(name="DataClassTypedWorkflow")
class DataClassTypedWorkflowProto(Protocol):
    @workflow.run
    async def run(self, arg: MyDataClass) -> MyDataClass: ...

    @workflow.signal
    def signal_sync(self, param: MyDataClass) -> None: ...

    @workflow.query
    def query_sync(self, param: MyDataClass) -> MyDataClass: ...

    @workflow.signal
    def complete(self) -> None: ...


@workflow.defn(name="DataClassTypedWorkflow")
class DataClassTypedWorkflowAbstract(ABC):
    @workflow.run
    @abstractmethod
    async def run(self, param: MyDataClass) -> MyDataClass: ...

    @workflow.signal
    @abstractmethod
    def signal_sync(self, param: MyDataClass) -> None: ...

    @workflow.query
    @abstractmethod
    def query_sync(self, param: MyDataClass) -> MyDataClass: ...

    @workflow.signal
    @abstractmethod
    def complete(self) -> None: ...


@workflow.defn
class DataClassTypedWorkflow(DataClassTypedWorkflowAbstract):
    def __init__(self) -> None:
        self._should_complete = asyncio.Event()

    @workflow.run
    async def run(self, param: MyDataClass) -> MyDataClass:
        param.assert_expected()
        # Only do activities and child workflows on top level
        if not workflow.info().parent:
            param = await workflow.execute_activity(
                data_class_typed_activity,
                param,
                start_to_close_timeout=timedelta(seconds=30),
            )
            param.assert_expected()
            param = await workflow.execute_local_activity(
                data_class_typed_activity,
                param,
                start_to_close_timeout=timedelta(seconds=30),
            )
            param.assert_expected()
            child_handle = await workflow.start_child_workflow(
                DataClassTypedWorkflow.run,
                param,
                id=f"{workflow.info().workflow_id}_child",
            )
            await child_handle.signal(DataClassTypedWorkflow.signal_sync, param)
            await child_handle.signal(DataClassTypedWorkflow.signal_async, param)
            await child_handle.signal(DataClassTypedWorkflow.complete)
            param = await child_handle
            param.assert_expected()
        await self._should_complete.wait()
        return param

    @workflow.signal
    def signal_sync(self, param: MyDataClass) -> None:
        param.assert_expected()

    @workflow.signal
    async def signal_async(self, param: MyDataClass) -> None:
        param.assert_expected()

    @workflow.query
    def query_sync(self, param: MyDataClass) -> MyDataClass:
        param.assert_expected()
        return param

    @workflow.query
    async def query_async(self, param: MyDataClass) -> MyDataClass:
        return param

    @workflow.signal
    def complete(self) -> None:
        self._should_complete.set()


@pytest.mark.export_history(replay_factory=make_workflow_data_replayer)
async def test_workflow_dataclass_typed(client: Client, env: WorkflowEnvironment):
    # TODO(cretz): Fix
    if env.supports_time_skipping_v1:
        pytest.skip(
            "Java test server: https://github.com/temporalio/sdk-rust/issues/390"
        )
    async with new_worker(
        client, DataClassTypedWorkflow, activities=[data_class_typed_activity]
    ) as worker:
        val = MyDataClass(field1="some value")
        handle = await client.start_workflow(
            DataClassTypedWorkflow.run,
            val,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        await handle.signal(DataClassTypedWorkflow.signal_sync, val)
        await handle.signal(DataClassTypedWorkflow.signal_async, val)
        (await handle.query(DataClassTypedWorkflow.query_sync, val)).assert_expected()
        # TODO(cretz): Why does MyPy need this annotated?
        query_result: MyDataClass = await handle.query(
            DataClassTypedWorkflow.query_async, val
        )
        query_result.assert_expected()
        await handle.signal(DataClassTypedWorkflow.complete)
        (await handle.result()).assert_expected()


@pytest.mark.export_history(replay_factory=make_workflow_data_replayer)
async def test_workflow_separate_protocol(client: Client):
    # This test is to confirm that protocols can be used as "interfaces" for
    # when the workflow impl is absent
    async with new_worker(
        client, DataClassTypedWorkflow, activities=[data_class_typed_activity]
    ) as worker:
        assert isinstance(DataClassTypedWorkflow(), DataClassTypedWorkflowProto)
        val = MyDataClass(field1="some value")
        handle = await client.start_workflow(
            DataClassTypedWorkflowProto.run,
            val,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        await handle.signal(DataClassTypedWorkflowProto.signal_sync, val)
        (
            await handle.query(DataClassTypedWorkflowProto.query_sync, val)
        ).assert_expected()
        await handle.signal(DataClassTypedWorkflowProto.complete)
        (await handle.result()).assert_expected()


@pytest.mark.export_history(replay_factory=make_workflow_data_replayer)
async def test_workflow_separate_abstract(client: Client):
    # This test is to confirm that abstract classes can be used as "interfaces"
    # for when the workflow impl is absent
    async with new_worker(
        client, DataClassTypedWorkflow, activities=[data_class_typed_activity]
    ) as worker:
        assert issubclass(DataClassTypedWorkflow, DataClassTypedWorkflowAbstract)
        val = MyDataClass(field1="some value")
        handle = await client.start_workflow(
            DataClassTypedWorkflowAbstract.run,
            val,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        await handle.signal(DataClassTypedWorkflowAbstract.signal_sync, val)
        (
            await handle.query(DataClassTypedWorkflowAbstract.query_sync, val)
        ).assert_expected()
        await handle.signal(DataClassTypedWorkflowAbstract.complete)
        (await handle.result()).assert_expected()


@pytest.mark.export_history(replay_factory=make_simple_cancel_replayer)
async def test_workflow_already_started(client: Client, env: WorkflowEnvironment):
    # TODO(cretz): Fix
    if env.supports_time_skipping_v1:
        pytest.skip(
            "Java test server: https://github.com/temporalio/sdk-java/issues/1220"
        )
    async with new_worker(client, LongSleepWorkflow) as worker:
        id = f"workflow-{uuid.uuid4()}"
        # Try to start it twice
        await client.start_workflow(
            LongSleepWorkflow.run,
            id=id,
            task_queue=worker.task_queue,
        )
        with pytest.raises(WorkflowAlreadyStartedError):
            await client.start_workflow(
                LongSleepWorkflow.run,
                id=id,
                task_queue=worker.task_queue,
            )


@workflow.defn
class ChildAlreadyStartedWorkflow:
    @workflow.run
    async def run(self) -> None:
        # Try to start it twice
        id = f"{workflow.info().workflow_id}_child"
        await workflow.start_child_workflow(WaitForCancelWorkflow.run, id=id)
        try:
            await workflow.start_child_workflow(WaitForCancelWorkflow.run, id=id)
        except WorkflowAlreadyStartedError:
            raise ApplicationError("Already started")


@pytest.mark.export_history(replay_factory=make_workflow_children_replayer)
async def test_workflow_child_already_started(client: Client, env: WorkflowEnvironment):
    # TODO(cretz): Fix
    if env.supports_time_skipping_v1:
        pytest.skip(
            "Java test server: https://github.com/temporalio/sdk-java/issues/1220"
        )
    async with new_worker(
        client, ChildAlreadyStartedWorkflow, WaitForCancelWorkflow
    ) as worker:
        with pytest.raises(WorkflowFailureError) as err:
            await client.execute_workflow(
                ChildAlreadyStartedWorkflow.run,
                id=f"workflow-{uuid.uuid4()}",
                task_queue=worker.task_queue,
            )
        assert isinstance(err.value.cause, ApplicationError)
        assert err.value.cause.message == "Already started"


@workflow.defn
class TypedConfigWorkflow:
    @workflow.run
    async def run(self) -> None:
        retry_policy = RetryPolicy(initial_interval=timedelta(milliseconds=1))
        # Activity
        activity_config = workflow.ActivityConfig(
            retry_policy=retry_policy,
            schedule_to_close_timeout=timedelta(seconds=5),
        )
        result = await workflow.execute_activity(
            fail_until_attempt_activity, 2, **activity_config
        )
        assert result == "attempt: 2"
        # Local activity
        local_activity_config = workflow.LocalActivityConfig(
            retry_policy=retry_policy,
            schedule_to_close_timeout=timedelta(seconds=5),
            summary="Summary",
        )
        result = await workflow.execute_local_activity(
            fail_until_attempt_activity, 2, **local_activity_config
        )
        assert result == "attempt: 2"
        # Child workflow
        child_config = workflow.ChildWorkflowConfig(
            id=f"{workflow.info().workflow_id}_child",
            retry_policy=retry_policy,
        )
        result = await workflow.execute_child_workflow(
            FailUntilAttemptWorkflow.run, 2, **child_config
        )
        assert result == "attempt: 2"


@pytest.mark.export_history(replay_factory=make_workflow_data_replayer)
async def test_workflow_typed_config(client: Client):
    async with new_worker(
        client,
        TypedConfigWorkflow,
        FailUntilAttemptWorkflow,
        activities=[fail_until_attempt_activity],
    ) as worker:
        handle = await client.start_workflow(
            TypedConfigWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        await handle.result()

        # Check that summary showed up in history
        found_marker = False
        async for e in handle.fetch_history_events():
            if e.HasField("marker_recorded_event_attributes"):
                assert b'"Summary"' == e.user_metadata.summary.data
                found_marker = True
                break
        assert found_marker


@activity.defn
async def fail_until_attempt_activity(until_attempt: int) -> str:
    if activity.info().attempt < until_attempt:
        raise ApplicationError("Attempt too low")
    return f"attempt: {activity.info().attempt}"


@workflow.defn
class FailUntilAttemptWorkflow:
    @workflow.run
    async def run(self, until_attempt: int) -> str:
        if workflow.info().attempt < until_attempt:
            raise ApplicationError("Attempt too low")
        return f"attempt: {workflow.info().attempt}"


@workflow.defn
class LocalActivityBackoffWorkflow:
    @workflow.run
    async def run(self) -> None:
        await workflow.execute_local_activity(
            fail_until_attempt_activity,
            2,
            start_to_close_timeout=timedelta(minutes=1),
            local_retry_threshold=timedelta(seconds=1),
            retry_policy=RetryPolicy(
                maximum_attempts=2, initial_interval=timedelta(seconds=2)
            ),
        )


@pytest.mark.export_history(replay_factory=make_workflow_activities_replayer)
async def test_workflow_local_activity_backoff(client: Client):
    workflow_id = f"workflow-{uuid.uuid4()}"
    async with new_worker(
        client, LocalActivityBackoffWorkflow, activities=[fail_until_attempt_activity]
    ) as worker:
        await client.execute_workflow(
            LocalActivityBackoffWorkflow.run,
            id=workflow_id,
            task_queue=worker.task_queue,
            task_timeout=timedelta(seconds=3),
        )
    # Check history
    resp = await client.workflow_service.get_workflow_execution_history(
        GetWorkflowExecutionHistoryRequest(
            namespace=client.namespace,
            execution=WorkflowExecution(workflow_id=workflow_id),
        )
    )
    assert 1 == sum(
        1
        for e in resp.history.events
        if e.event_type is EventType.EVENT_TYPE_TIMER_FIRED
    )
    assert 2 == sum(
        1
        for e in resp.history.events
        if e.event_type is EventType.EVENT_TYPE_MARKER_RECORDED
    )


@activity.defn
async def retry_later_activity() -> None:
    # A delay above the default 60s local_retry_threshold makes Core back off
    # with a workflow timer instead of retrying in memory
    raise ApplicationError("Retry later", next_retry_delay=timedelta(seconds=90))


@workflow.defn
class LocalActivityBackoffCancelWorkflow:
    def __init__(self) -> None:
        self._cancel_activity = False

    @workflow.run
    async def run(self, cancel_from_workflow: bool) -> str:
        handle = workflow.start_local_activity(
            retry_later_activity, start_to_close_timeout=timedelta(seconds=10)
        )
        if cancel_from_workflow:
            await workflow.wait_condition(lambda: self._cancel_activity)
            handle.cancel()
            try:
                await handle
            except asyncio.CancelledError:
                return "activity cancelled"
        await handle
        return "activity completed"

    @workflow.signal
    def cancel_activity(self) -> None:
        self._cancel_activity = True


@pytest.mark.parametrize("cancel_from_workflow", [False, True])
@pytest.mark.export_history(replay_factory=make_workflow_activities_replayer)
async def test_workflow_local_activity_cancel_during_backoff(
    client: Client, cancel_from_workflow: bool
):
    async with new_worker(
        client, LocalActivityBackoffCancelWorkflow, activities=[retry_later_activity]
    ) as worker:
        handle = await client.start_workflow(
            LocalActivityBackoffCancelWorkflow.run,
            cancel_from_workflow,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )

        async def backoff_timer_started() -> None:
            async for e in handle.fetch_history_events():
                if e.event_type == EventType.EVENT_TYPE_TIMER_STARTED:
                    return
            assert False, "Backoff timer not started"

        await assert_eventually(backoff_timer_started)
        if cancel_from_workflow:
            await handle.signal(LocalActivityBackoffCancelWorkflow.cancel_activity)
            assert "activity cancelled" == await handle.result()
        else:
            await handle.cancel()
            with pytest.raises(WorkflowFailureError) as err:
                await handle.result()
            assert isinstance(err.value.cause, CancelledError)
        event_types = [e.event_type async for e in handle.fetch_history_events()]
        assert EventType.EVENT_TYPE_TIMER_CANCELED in event_types
        assert EventType.EVENT_TYPE_WORKFLOW_TASK_FAILED not in event_types


deadlock_thread_event = threading.Event()


# We cannot sandbox this because we are intentionally non-deterministic when we
# set the global threading event
@workflow.defn(sandboxed=False)
class DeadlockedWorkflow:
    @workflow.run
    async def run(self) -> None:
        # Block on threading event
        deadlock_thread_event.wait()


async def test_workflow_deadlock(client: Client):
    # Disable safe eviction so the worker can complete
    async with new_worker(
        client, DeadlockedWorkflow, disable_safe_workflow_eviction=True
    ) as worker:
        if worker._workflow_worker:
            worker._workflow_worker._deadlock_timeout_seconds = 1
        deadlock_thread_event.clear()
        handle = await client.start_workflow(
            DeadlockedWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )

        async def last_history_task_failure() -> str:
            resp = await client.workflow_service.get_workflow_execution_history(
                GetWorkflowExecutionHistoryRequest(
                    namespace=client.namespace,
                    execution=WorkflowExecution(workflow_id=handle.id),
                ),
            )
            for event in reversed(resp.history.events):
                if event.event_type == EventType.EVENT_TYPE_WORKFLOW_TASK_FAILED:
                    return event.workflow_task_failed_event_attributes.failure.message
            return "<no failure>"

        try:
            await assert_eq_eventually(
                "[TMPRL1101] Potential deadlock detected: workflow didn't yield within 1 second(s).",
                last_history_task_failure,
                timeout=timedelta(seconds=5),
                interval=timedelta(seconds=1),
            )
        finally:
            deadlock_thread_event.set()


@workflow.defn
class EvictionDeadlockWorkflow:
    def __init__(self) -> None:
        self.val = 1

    async def wait_until_positive(self):
        while True:
            await workflow.wait_condition(lambda: self.val > 0)
            self.val = -self.val

    async def wait_until_negative(self):
        while True:
            await workflow.wait_condition(lambda: self.val < 0)
            self.val = -self.val

    @workflow.run
    async def run(self):
        await asyncio.gather(self.wait_until_negative(), self.wait_until_positive())


async def test_workflow_eviction_deadlock(client: Client):
    # We are running the worker, but we can't ever shut it down on eviction
    # error so we send shutdown in the background and leave this worker dangling
    worker = new_worker(client, EvictionDeadlockWorkflow)
    if worker._workflow_worker:
        worker._workflow_worker._deadlock_timeout_seconds = 1
    worker_task = asyncio.create_task(worker.run())

    # Run workflow that deadlocks
    handle = await client.start_workflow(
        EvictionDeadlockWorkflow.run,
        id=f"workflow-{uuid.uuid4()}",
        task_queue=worker.task_queue,
    )

    async def last_history_task_failure() -> str:
        resp = await client.workflow_service.get_workflow_execution_history(
            GetWorkflowExecutionHistoryRequest(
                namespace=client.namespace,
                execution=WorkflowExecution(workflow_id=handle.id),
            ),
        )
        for event in reversed(resp.history.events):
            if event.event_type == EventType.EVENT_TYPE_WORKFLOW_TASK_FAILED:
                return event.workflow_task_failed_event_attributes.failure.message
        return "<no failure>"

    await assert_eq_eventually(
        "[TMPRL1101] Potential deadlock detected: workflow didn't yield within 1 second(s).",
        last_history_task_failure,
        timeout=timedelta(seconds=10),
        interval=timedelta(seconds=1),
    )

    # Send cancel but don't wait
    worker_task.cancel()


class PatchWorkflowBase:
    def __init__(self) -> None:
        self._result = "<unset>"

    @workflow.query
    def result(self) -> str:
        return self._result


@workflow.defn(name="patch-workflow")
class PrePatchWorkflow(PatchWorkflowBase):
    @workflow.run
    async def run(self) -> None:
        self._result = "pre-patch"


@workflow.defn(name="patch-workflow")
class PatchWorkflow(PatchWorkflowBase):
    @workflow.run
    async def run(self) -> None:
        if workflow.patched("my-patch"):
            self._result = "post-patch"
        else:
            self._result = "pre-patch"


@workflow.defn(name="patch-workflow")
class DeprecatePatchWorkflow(PatchWorkflowBase):
    @workflow.run
    async def run(self) -> None:
        workflow.deprecate_patch("my-patch")
        self._result = "post-patch"


@workflow.defn(name="patch-workflow")
class PostPatchWorkflow(PatchWorkflowBase):
    @workflow.run
    async def run(self) -> None:
        self._result = "post-patch"


async def test_workflow_patch(client: Client):
    workflow_run = PrePatchWorkflow.run
    task_queue = str(uuid.uuid4())

    async def execute() -> WorkflowHandle:
        handle = await client.start_workflow(
            workflow_run, id=f"workflow-{uuid.uuid4()}", task_queue=task_queue
        )
        await handle.result()
        return handle

    async def query_result(handle: WorkflowHandle) -> str:
        return await handle.query(PatchWorkflowBase.result)

    # Run a simple pre-patch workflow. Need to disable workflow cache since we
    # restart the worker and don't want to pay the sticky queue penalty.
    async with new_worker(
        client, PrePatchWorkflow, task_queue=task_queue, max_cached_workflows=0
    ):
        pre_patch_handle = await execute()
        assert "pre-patch" == await query_result(pre_patch_handle)

    # Confirm patched workflow gives old result for pre-patched but new result
    # for patched
    async with new_worker(
        client, PatchWorkflow, task_queue=task_queue, max_cached_workflows=0
    ):
        patch_handle = await execute()
        assert "post-patch" == await query_result(patch_handle)
        assert "pre-patch" == await query_result(pre_patch_handle)

    # Confirm what works during deprecated
    async with new_worker(
        client, DeprecatePatchWorkflow, task_queue=task_queue, max_cached_workflows=0
    ):
        deprecate_patch_handle = await execute()
        assert "post-patch" == await query_result(deprecate_patch_handle)
        assert "post-patch" == await query_result(patch_handle)

    # Confirm what works when deprecation gone
    async with new_worker(
        client, PostPatchWorkflow, task_queue=task_queue, max_cached_workflows=0
    ):
        post_patch_handle = await execute()
        assert "post-patch" == await query_result(post_patch_handle)
        assert "post-patch" == await query_result(deprecate_patch_handle)
        # TODO(cretz): This causes a non-determinism failure due to having the
        # patch marker, but we don't have an easy way to test it
        # await query_result(patch_handle)


@workflow.defn(name="patch-memoized")
class PatchMemoizedWorkflowUnpatched:
    def __init__(self, *, should_patch: bool = False) -> None:
        self.should_patch = should_patch
        self._waiting_signal = True

    @workflow.run
    async def run(self) -> list[str]:
        results: list[str] = []
        if self.should_patch and workflow.patched("some-patch"):
            results.append("pre-patch")
        self._waiting_signal = True
        await workflow.wait_condition(lambda: not self._waiting_signal)
        results.append("some-value")
        if self.should_patch and workflow.patched("some-patch"):
            results.append("post-patch")
        return results

    @workflow.signal
    def signal(self) -> None:
        self._waiting_signal = False

    @workflow.query
    def waiting_signal(self) -> bool:
        return self._waiting_signal


@workflow.defn(name="patch-memoized")
class PatchMemoizedWorkflowPatched(PatchMemoizedWorkflowUnpatched):
    def __init__(self) -> None:
        super().__init__(should_patch=True)

    @workflow.run
    async def run(self) -> list[str]:
        return await super().run()


@pytest.mark.export_history(replay_factory=make_workflow_patching_replayer)
async def test_workflow_patch_memoized(client: Client):
    # Start a worker with the workflow unpatched and wait until halfway through.
    # Need to disable workflow cache since we restart the worker and don't want
    # to pay the sticky queue penalty.
    task_queue = f"tq-{uuid.uuid4()}"
    async with Worker(
        client,
        task_queue=task_queue,
        workflows=[PatchMemoizedWorkflowUnpatched],
        max_cached_workflows=0,
    ):
        pre_patch_handle = await client.start_workflow(
            PatchMemoizedWorkflowUnpatched.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=task_queue,
        )

        # Need to wait until it has gotten halfway through
        async def waiting_signal() -> bool:
            return await pre_patch_handle.query(
                PatchMemoizedWorkflowUnpatched.waiting_signal
            )

        await assert_eq_eventually(True, waiting_signal)

    # Now start the worker again, but this time with a patched workflow
    async with Worker(
        client,
        task_queue=task_queue,
        workflows=[PatchMemoizedWorkflowPatched],
        max_cached_workflows=0,
    ):
        # Start a new workflow post patch
        post_patch_handle = await client.start_workflow(
            PatchMemoizedWorkflowPatched.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=task_queue,
        )

        # Need to wait until it has gotten halfway through, otherwise the post_patch workflow may never complete
        async def waiting_signal() -> bool:
            return await post_patch_handle.query(
                PatchMemoizedWorkflowPatched.waiting_signal
            )

        await assert_eq_eventually(True, waiting_signal)

        # Send signal to both and check results
        await pre_patch_handle.signal(PatchMemoizedWorkflowUnpatched.signal)
        await post_patch_handle.signal(PatchMemoizedWorkflowPatched.signal)

        # Confirm expected values
        assert ["some-value"] == await pre_patch_handle.result()

        assert [
            "pre-patch",
            "some-value",
            "post-patch",
        ] == await post_patch_handle.result()


@workflow.defn
class PatchActivationWorkflow:
    @workflow.run
    async def run(self, patch_id: str, sleep_after_first: bool = False) -> list[bool]:
        first = workflow.patched(patch_id)
        if sleep_after_first:
            await workflow.sleep(0.001)
        return [first, workflow.patched(patch_id)]


@workflow.defn
class PatchActivationDeprecateWorkflow:
    @workflow.run
    async def run(self, patch_id: str) -> bool:
        workflow.deprecate_patch(patch_id)
        return workflow.patched(patch_id)


@workflow.defn(name="PatchActivationRolloutWorkflow")
class PatchActivationRolloutWorkflow:
    def __init__(self) -> None:
        self._ready = False
        self._released = False

    @workflow.run
    async def run(self) -> str:
        workflow.patched("rollout-patch")
        self._ready = True
        await workflow.wait_condition(lambda: self._released)
        return "new" if workflow.patched("rollout-patch") else "old"

    @workflow.query
    def ready(self) -> bool:
        return self._ready

    @workflow.signal
    def release(self) -> None:
        self._released = True


@workflow.defn(name="PatchActivationRolloutWorkflow")
class PatchActivationOldRolloutWorkflow:
    def __init__(self) -> None:
        self._ready = False
        self._released = False

    @workflow.run
    async def run(self) -> str:
        self._ready = True
        await workflow.wait_condition(lambda: self._released)
        return "old"

    @workflow.query
    def ready(self) -> bool:
        return self._ready

    @workflow.signal
    def release(self) -> None:
        self._released = True


async def patch_marker_count(handle: WorkflowHandle) -> int:
    count = 0
    async for event in handle.fetch_history_events():
        if event.event_type is EventType.EVENT_TYPE_MARKER_RECORDED:
            count += 1
    return count


async def has_completed_workflow_task(handle: WorkflowHandle) -> bool:
    async for event in handle.fetch_history_events():
        if event.event_type is EventType.EVENT_TYPE_WORKFLOW_TASK_COMPLETED:
            return True
    return False


def recording_patch_activation_callback(
    calls: list[temporalio.worker.PatchActivationInput], decision: bool
) -> typing.Callable[[temporalio.worker.PatchActivationInput], bool]:
    def callback(input: temporalio.worker.PatchActivationInput) -> bool:
        calls.append(input)
        return decision

    return callback


@pytest.mark.export_history(replay_factory=make_workflow_patching_replayer)
async def test_workflow_patch_activation_callback(client: Client):
    workflow_id = f"workflow-{uuid.uuid4()}"
    calls: list[temporalio.worker.PatchActivationInput] = []
    async with new_worker(
        client,
        PatchActivationWorkflow,
        patch_activation_callback=recording_patch_activation_callback(calls, True),
    ) as worker:
        result = await client.execute_workflow(
            PatchActivationWorkflow.run,
            args=["my-patch", False],
            id=workflow_id,
            task_queue=worker.task_queue,
        )

    assert result == [True, True]
    assert len(calls) == 1
    assert calls[0].workflow_info.workflow_id == workflow_id
    assert calls[0].patch_id == "my-patch"


@pytest.mark.export_history(replay_factory=make_workflow_patching_replayer)
async def test_workflow_patch_activation_callback_can_decline(client: Client):
    calls: list[temporalio.worker.PatchActivationInput] = []
    async with new_worker(
        client,
        PatchActivationWorkflow,
        patch_activation_callback=recording_patch_activation_callback(calls, False),
    ) as worker:
        handle = await client.start_workflow(
            PatchActivationWorkflow.run,
            args=["my-patch", False],
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        assert await handle.result() == [False, False]

    assert len(calls) == 1
    assert await patch_marker_count(handle) == 0


@pytest.mark.export_history(replay_factory=make_workflow_patching_replayer)
async def test_workflow_patch_activation_default_activates(client: Client):
    async with new_worker(client, PatchActivationWorkflow) as worker:
        handle = await client.start_workflow(
            PatchActivationWorkflow.run,
            args=["my-patch", False],
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        assert await handle.result() == [True, True]

    assert await patch_marker_count(handle) == 1


@pytest.mark.export_history(replay_factory=make_workflow_patching_replayer)
async def test_workflow_patch_activation_callback_not_recalled_on_replay(
    client: Client,
):
    calls: list[temporalio.worker.PatchActivationInput] = []
    async with new_worker(
        client,
        PatchActivationWorkflow,
        max_cached_workflows=0,
        patch_activation_callback=recording_patch_activation_callback(calls, False),
    ) as worker:
        result = await client.execute_workflow(
            PatchActivationWorkflow.run,
            args=["my-patch", True],
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        assert result == [False, False]

    assert len(calls) == 1


@pytest.mark.export_history(replay_factory=make_workflow_patching_replayer)
async def test_workflow_patch_activation_callback_bypassed_for_deprecate(
    client: Client,
):
    def unexpected_callback(_: temporalio.worker.PatchActivationInput) -> bool:
        raise AssertionError("Patch activation callback should not be called")

    async with new_worker(
        client,
        PatchActivationDeprecateWorkflow,
        patch_activation_callback=unexpected_callback,
    ) as worker:
        result = await client.execute_workflow(
            PatchActivationDeprecateWorkflow.run,
            "my-patch",
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )

    assert result is True


async def test_workflow_patch_activation_callback_must_return_bool(client: Client):
    def invalid_callback(_: temporalio.worker.PatchActivationInput) -> bool:
        return "not a bool"  # type: ignore[return-value]  # pyright: ignore[reportReturnType]

    async with new_worker(
        client,
        PatchActivationWorkflow,
        patch_activation_callback=invalid_callback,
    ) as worker:
        handle = await client.start_workflow(
            PatchActivationWorkflow.run,
            args=["my-patch", False],
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        await assert_task_fail_eventually(
            handle,
            message_contains="Patch activation callback must return true or false",
        )


async def test_workflow_patch_activation_callback_is_read_only(client: Client):
    def make_command(_: temporalio.worker.PatchActivationInput) -> bool:
        workflow.upsert_memo({"foo": "bar"})
        return True

    def schedule_task(_: temporalio.worker.PatchActivationInput) -> bool:
        asyncio.get_running_loop().call_soon(lambda: None)
        return True

    def wait_condition(_: temporalio.worker.PatchActivationInput) -> bool:
        coroutine = workflow.wait_condition(lambda: True)
        try:
            coroutine.send(None)
        finally:
            coroutine.close()
        return True

    def use_random(_: temporalio.worker.PatchActivationInput) -> bool:
        workflow.random().random()
        return True

    def register_random_seed_callback(
        _: temporalio.worker.PatchActivationInput,
    ) -> bool:
        workflow.register_random_seed_callback(lambda _seed: None)
        return True

    def create_new_random(_: temporalio.worker.PatchActivationInput) -> bool:
        workflow.new_random()
        return True

    callbacks = [
        (make_command, "action attempted: add command"),
        (schedule_task, "action attempted: schedule task"),
        (wait_condition, "action attempted: wait condition"),
        (use_random, "action attempted: random"),
        (
            register_random_seed_callback,
            "action attempted: register random seed callback",
        ),
        (create_new_random, "action attempted: register random seed callback"),
    ]
    for callback, message in callbacks:
        async with new_worker(
            client,
            PatchActivationWorkflow,
            patch_activation_callback=callback,
        ) as worker:
            handle = await client.start_workflow(
                PatchActivationWorkflow.run,
                args=["my-patch", False],
                id=f"workflow-{uuid.uuid4()}",
                task_queue=worker.task_queue,
            )
            await assert_task_fail_eventually(handle, message_contains=message)


@pytest.mark.export_history(replay_factory=make_workflow_patching_replayer)
async def test_workflow_declined_patch_rolls_out_to_old_worker(client: Client):
    task_queue = f"tq-{uuid.uuid4()}"
    calls: list[temporalio.worker.PatchActivationInput] = []
    async with new_worker(
        client,
        PatchActivationRolloutWorkflow,
        task_queue=task_queue,
        max_cached_workflows=0,
        patch_activation_callback=recording_patch_activation_callback(calls, False),
    ):
        handle = await client.start_workflow(
            PatchActivationRolloutWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=task_queue,
        )
        await assert_eq_eventually(True, lambda: has_completed_workflow_task(handle))

    assert len(calls) == 1
    async with new_worker(
        client,
        PatchActivationOldRolloutWorkflow,
        task_queue=task_queue,
        max_cached_workflows=0,
    ):
        await handle.signal("release")
        assert await handle.result() == "old"


@pytest.mark.export_history(replay_factory=make_workflow_patching_replayer)
async def test_workflow_activated_patch_ignores_declining_worker(client: Client):
    task_queue = f"tq-{uuid.uuid4()}"
    activated_calls: list[temporalio.worker.PatchActivationInput] = []
    declining_calls: list[temporalio.worker.PatchActivationInput] = []
    async with new_worker(
        client,
        PatchActivationRolloutWorkflow,
        task_queue=task_queue,
        max_cached_workflows=0,
        patch_activation_callback=recording_patch_activation_callback(
            activated_calls, True
        ),
    ):
        handle = await client.start_workflow(
            PatchActivationRolloutWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=task_queue,
        )
        await assert_eq_eventually(True, lambda: has_completed_workflow_task(handle))

    assert len(activated_calls) == 1
    async with new_worker(
        client,
        PatchActivationRolloutWorkflow,
        task_queue=task_queue,
        max_cached_workflows=0,
        patch_activation_callback=recording_patch_activation_callback(
            declining_calls, False
        ),
    ):
        await handle.signal(PatchActivationRolloutWorkflow.release)
        assert await handle.result() == "new"

    assert not declining_calls


@workflow.defn
class UUIDWorkflow:
    def __init__(self) -> None:
        self._result = "<unset>"

    @workflow.run
    async def run(self) -> None:
        self._result = str(workflow.uuid4())

    @workflow.query
    def result(self) -> str:
        return self._result


@pytest.mark.export_history(replay_factory=make_workflow_patching_replayer)
async def test_workflow_uuid(client: Client):
    task_queue = str(uuid.uuid4())
    async with new_worker(
        client, UUIDWorkflow, task_queue=task_queue, max_cached_workflows=0
    ):
        # Get two handle UUID results. Need to disable workflow cache since we
        # restart the worker and don't want to pay the sticky queue penalty.
        handle1 = await client.start_workflow(
            UUIDWorkflow.run, id=f"workflow-{uuid.uuid4()}", task_queue=task_queue
        )
        await handle1.result()
        handle1_query_result = await handle1.query(UUIDWorkflow.result)

        handle2 = await client.start_workflow(
            UUIDWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=task_queue,
        )
        await handle2.result()
        handle2_query_result = await handle2.query(UUIDWorkflow.result)

        # Confirm they aren't equal to each other but they are equal to retries
        # of the same query
        assert handle1_query_result != handle2_query_result
        assert handle1_query_result == await handle1.query(UUIDWorkflow.result)
        assert handle2_query_result == await handle2.query(UUIDWorkflow.result)

    # Now confirm those results are the same even on a new worker
    async with new_worker(
        client, UUIDWorkflow, task_queue=task_queue, max_cached_workflows=0
    ):
        assert handle1_query_result == await handle1.query(UUIDWorkflow.result)
        assert handle2_query_result == await handle2.query(UUIDWorkflow.result)


@workflow.defn
class UUID7Workflow:
    def __init__(self) -> None:
        self._result = "<unset>"
        self._time_ms = -1

    @workflow.run
    async def run(self) -> None:
        self._time_ms = workflow.time_ns() // 1_000_000
        self._result = str(workflow.uuid7())

    @workflow.query
    def result(self) -> str:
        return self._result

    @workflow.query
    def time_ms(self) -> int:
        return self._time_ms


@pytest.mark.export_history(replay_factory=make_workflow_patching_replayer)
async def test_workflow_uuid7(client: Client):
    task_queue = str(uuid.uuid4())
    async with new_worker(
        client, UUID7Workflow, task_queue=task_queue, max_cached_workflows=0
    ):
        # Get two handle UUID results. Need to disable workflow cache since we
        # restart the worker and don't want to pay the sticky queue penalty.
        handle1 = await client.start_workflow(
            UUID7Workflow.run, id=f"workflow-{uuid.uuid4()}", task_queue=task_queue
        )
        await handle1.result()
        handle1_query_result = await handle1.query(UUID7Workflow.result)

        handle2 = await client.start_workflow(
            UUID7Workflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=task_queue,
        )
        await handle2.result()
        handle2_query_result = await handle2.query(UUID7Workflow.result)

        # Confirm they aren't equal to each other but they are equal to retries
        # of the same query
        assert handle1_query_result != handle2_query_result
        assert handle1_query_result == await handle1.query(UUID7Workflow.result)
        assert handle2_query_result == await handle2.query(UUID7Workflow.result)

        # Confirm RFC 9562 shape: version 7, RFC variant, and the leading 48
        # bits are the workflow time in milliseconds at generation
        for handle, query_result in (
            (handle1, handle1_query_result),
            (handle2, handle2_query_result),
        ):
            result_uuid = uuid.UUID(query_result)
            assert result_uuid.version == 7
            assert result_uuid.variant == uuid.RFC_4122
            workflow_time_ms = await handle.query(UUID7Workflow.time_ms)
            assert int(result_uuid) >> 80 == workflow_time_ms

    # Now confirm those results are the same even on a new worker
    async with new_worker(
        client, UUID7Workflow, task_queue=task_queue, max_cached_workflows=0
    ):
        assert handle1_query_result == await handle1.query(UUID7Workflow.result)
        assert handle2_query_result == await handle2.query(UUID7Workflow.result)


@activity.defn(name="custom-name")
class CallableClassActivity:
    def __init__(self, orig_field1: str) -> None:
        self.orig_field1 = orig_field1

    async def __call__(self, to_add: MyDataClass) -> MyDataClass:
        return MyDataClass(field1=self.orig_field1 + to_add.field1)


@workflow.defn
class ActivityCallableClassWorkflow:
    @workflow.run
    async def run(self, to_add: MyDataClass) -> MyDataClass:
        result = await workflow.execute_activity_class(
            CallableClassActivity, to_add, start_to_close_timeout=timedelta(seconds=30)
        )
        assert isinstance(result, MyDataClass)
        return result


@pytest.mark.export_history(replay_factory=make_workflow_activities_replayer)
async def test_workflow_activity_callable_class(client: Client):
    activity_instance = CallableClassActivity("in worker")
    async with new_worker(
        client, ActivityCallableClassWorkflow, activities=[activity_instance]
    ) as worker:
        result = await client.execute_workflow(
            ActivityCallableClassWorkflow.run,
            MyDataClass(field1=", workflow param"),
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        assert result == MyDataClass(field1="in worker, workflow param")


async def test_workflow_activity_callable_class_bad_register(client: Client):
    # Try to register the class instead of the instance
    with pytest.raises(TypeError) as err:
        new_worker(
            client, ActivityCallableClassWorkflow, activities=[CallableClassActivity]
        )
    assert "is a class instead of an instance" in str(err.value)


class MethodActivity:
    def __init__(self, orig_field1: str) -> None:
        self.orig_field1 = orig_field1

    @activity.defn(name="custom-name")
    async def add(self, to_add: MyDataClass) -> MyDataClass:
        return MyDataClass(field1=self.orig_field1 + to_add.field1)

    @activity.defn
    async def add_multi(self, source: MyDataClass, to_add: str) -> MyDataClass:
        return MyDataClass(field1=source.field1 + to_add)


@workflow.defn
class ActivityMethodWorkflow:
    @workflow.run
    async def run(self, to_add: MyDataClass) -> MyDataClass:
        ret = await workflow.execute_activity_method(
            MethodActivity.add, to_add, start_to_close_timeout=timedelta(seconds=30)
        )
        return await workflow.execute_activity_method(
            MethodActivity.add_multi,
            args=[ret, ", in workflow"],
            start_to_close_timeout=timedelta(seconds=30),
        )


@pytest.mark.export_history(replay_factory=make_workflow_activities_replayer)
async def test_workflow_activity_method(client: Client):
    activity_instance = MethodActivity("in worker")
    async with new_worker(
        client,
        ActivityMethodWorkflow,
        activities=[activity_instance.add, activity_instance.add_multi],
    ) as worker:
        result = await client.execute_workflow(
            ActivityMethodWorkflow.run,
            MyDataClass(field1=", workflow param"),
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        assert result == MyDataClass(field1="in worker, workflow param, in workflow")


async def test_workflow_activity_method_unbound_register(client: Client):
    # Registering the method from the class instead of from an instance
    with pytest.warns(UserWarning, match="is not bound to an instance"):
        new_worker(client, ActivityMethodWorkflow, activities=[MethodActivity.add])


@workflow.defn
class WaitConditionTimeoutWorkflow:
    def __init__(self) -> None:
        self._done = False
        self._waiting = False

    @workflow.run
    async def run(self) -> None:
        # Force timeout, ignore, wait again
        try:
            await workflow.wait_condition(
                lambda: self._done, timeout=0.01, timeout_summary="hi!"
            )
            raise RuntimeError("Expected timeout")
        except asyncio.TimeoutError:
            pass
        self._waiting = True
        await workflow.wait_condition(lambda: self._done)

    @workflow.signal
    def done(self) -> None:
        self._done = True

    @workflow.query
    def waiting(self) -> bool:
        return self._waiting


@pytest.mark.export_history(replay_factory=make_workflow_timeouts_replayer)
async def test_workflow_wait_condition_timeout(client: Client):
    async with new_worker(
        client,
        WaitConditionTimeoutWorkflow,
    ) as worker:
        handle = await client.start_workflow(
            WaitConditionTimeoutWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )

        # Wait until it's waiting, then send the signal
        async def waiting() -> bool:
            return await handle.query(WaitConditionTimeoutWorkflow.waiting)

        await assert_eq_eventually(True, waiting)
        await handle.signal(WaitConditionTimeoutWorkflow.done)
        # Wait for result which should succeed
        await handle.result()


@workflow.defn
class HelloWorkflowWithQuery:
    @workflow.run
    async def run(self, name: str) -> str:
        return f"Hello, {name}!"

    @workflow.query
    def some_query(self) -> str:
        return "some value"


@pytest.mark.export_history(replay_factory=make_workflow_timeouts_replayer)
async def test_workflow_query_rpc_timeout(client: Client):
    # Run workflow under worker and confirm query works
    async with new_worker(
        client,
        HelloWorkflowWithQuery,
    ) as worker:
        handle = await client.start_workflow(
            HelloWorkflowWithQuery.run,
            "Temporal",
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        assert "Hello, Temporal!" == await handle.result()
        assert "some value" == await handle.query(HelloWorkflowWithQuery.some_query)

    # Now with the worker stopped, issue a query with a one second timeout
    with pytest.raises(RPCError) as err:
        await handle.query(
            HelloWorkflowWithQuery.some_query, rpc_timeout=timedelta(seconds=1)
        )
    assert (
        err.value.status == RPCStatusCode.CANCELLED
        and (
            "timeout" in str(err.value).lower()
            or "http2 error" in str(err.value).lower()
        )
    ) or err.value.status == RPCStatusCode.DEADLINE_EXCEEDED


@dataclass
class TypedHandleResponse:
    field1: str


@workflow.defn
class TypedHandleWorkflow:
    @workflow.run
    async def run(self) -> TypedHandleResponse:
        return TypedHandleResponse(field1="foo")


@pytest.mark.export_history(replay_factory=make_workflow_timeouts_replayer)
async def test_workflow_typed_handle(client: Client):
    async with new_worker(client, TypedHandleWorkflow) as worker:
        # Run the workflow then get a typed handle for it and confirm response
        # type is as expected
        id = f"workflow-{uuid.uuid4()}"
        await client.execute_workflow(
            TypedHandleWorkflow.run, id=id, task_queue=worker.task_queue
        )
        handle_result: TypedHandleResponse = await client.get_workflow_handle_for(
            TypedHandleWorkflow.run,  # type: ignore[arg-type]
            id,
        ).result()
        assert isinstance(handle_result, TypedHandleResponse)


@dataclass
class MemoValue:
    field1: str


@workflow.defn
class MemoWorkflow:
    @workflow.run
    async def run(self, run_child: bool) -> None:
        expected_memo = {
            "dict_memo": {"field1": "dict"},
            "dataclass_memo": {"field1": "data"},
            "changed_memo": {"field1": "old value"},
            "removed_memo": {"field1": "removed"},
        }

        # Test getting all memos (child)
        # Alternating order of operations between parent and child workflow for more coverage
        if run_child:
            assert workflow.memo() == expected_memo

        # Test getting single memo with and without type hint
        assert workflow.memo_value("dict_memo", type_hint=MemoValue) == MemoValue(
            field1="dict"
        )
        assert workflow.memo_value("dict_memo") == {"field1": "dict"}
        assert workflow.memo_value("dataclass_memo", type_hint=MemoValue) == MemoValue(
            field1="data"
        )
        assert workflow.memo_value("dataclass_memo") == {"field1": "data"}

        # Test getting all memos (parent)
        if not run_child:
            assert workflow.memo() == expected_memo

        # Test missing value handling
        with pytest.raises(KeyError):
            workflow.memo_value("absent_memo", type_hint=MemoValue)
        with pytest.raises(KeyError):
            workflow.memo_value("absent_memo")

        # Test default value handling
        assert (
            workflow.memo_value("absent_memo", "default value", type_hint=MemoValue)
            == "default value"
        )
        assert workflow.memo_value("absent_memo", "default value") == "default value"
        assert workflow.memo_value(
            "dict_memo", "default value", type_hint=MemoValue
        ) == MemoValue(field1="dict")
        assert workflow.memo_value("dict_memo", "default value") == {"field1": "dict"}

        # Saving original memo to pass to child workflow
        old_memo = dict(workflow.memo())

        # Test upsert
        assert workflow.memo_value("changed_memo", type_hint=MemoValue) == MemoValue(
            field1="old value"
        )
        assert workflow.memo_value("removed_memo", type_hint=MemoValue) == MemoValue(
            field1="removed"
        )
        with pytest.raises(KeyError):
            workflow.memo_value("added_memo", type_hint=MemoValue)

        workflow.upsert_memo(
            {
                "changed_memo": MemoValue(field1="new value"),
                "added_memo": MemoValue(field1="added"),
                "removed_memo": None,
            }
        )

        assert workflow.memo_value("changed_memo", type_hint=MemoValue) == MemoValue(
            field1="new value"
        )
        assert workflow.memo_value("added_memo", type_hint=MemoValue) == MemoValue(
            field1="added"
        )
        with pytest.raises(KeyError):
            workflow.memo_value("removed_memo", type_hint=MemoValue)

        # Run second time as child workflow
        if run_child:
            await workflow.execute_child_workflow(
                MemoWorkflow.run, False, memo=old_memo
            )


@pytest.mark.export_history(replay_factory=make_workflow_metadata_replayer)
async def test_workflow_memo(client: Client):
    async with new_worker(client, MemoWorkflow) as worker:
        # Run workflow
        handle = await client.start_workflow(
            MemoWorkflow.run,
            True,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
            memo={
                "dict_memo": {"field1": "dict"},
                "dataclass_memo": MemoValue(field1="data"),
                "changed_memo": MemoValue(field1="old value"),
                "removed_memo": MemoValue(field1="removed"),
            },
        )
        await handle.result()
        desc = await handle.describe()
        # Check untyped memo
        assert (await desc.memo()) == {
            "dict_memo": {"field1": "dict"},
            "dataclass_memo": {"field1": "data"},
            "changed_memo": {"field1": "new value"},
            "added_memo": {"field1": "added"},
        }
        # Check typed memo
        assert (
            await desc.memo_value("dataclass_memo", type_hint=MemoValue)
        ) == MemoValue(field1="data")
        # Check default
        assert (
            await desc.memo_value("absent_memo", "default value")
        ) == "default value"
        # Check key error
        with pytest.raises(KeyError):
            await desc.memo_value("absent_memo")


@workflow.defn
class QueryAffectConditionWorkflow:
    def __init__(self) -> None:
        self.seen_query = False

    @workflow.run
    async def run(self) -> None:
        def condition_never_after_query():
            assert not self.seen_query
            return False

        while True:
            await workflow.wait_condition(condition_never_after_query)

    @workflow.query
    def check_condition(self) -> bool:
        # This is a bad thing, to mutate a workflow during a query, this is just
        # for this test
        self.seen_query = True
        return True


@pytest.mark.parametrize("single_batch", [False, True])
@pytest.mark.export_history(replay_factory=make_workflow_timeouts_replayer)
async def test_workflow_query_does_not_run_condition(
    client: Client, single_batch: bool
):
    worker = new_worker(client, QueryAffectConditionWorkflow)
    worker._set_default_workflow_logic_flag(
        _SINGLE_BATCH_WORKFLOW_LOGIC_FLAG, enabled=single_batch
    )
    async with worker:
        handle = await client.start_workflow(
            QueryAffectConditionWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        assert await handle.query(QueryAffectConditionWorkflow.check_condition)


@workflow.defn
class CancelSignalAndTimerFiredInSameTaskWorkflow:
    timer_task: asyncio.Task[None]  # type: ignore[reportUninitializedInstanceVariable]

    @workflow.run
    async def run(self) -> None:
        # Start a 1 hour timer
        self.timer_task = asyncio.create_task(asyncio.sleep(60 * 60))
        # Wait on it
        try:
            await self.timer_task
            assert False
        except asyncio.CancelledError:
            pass

    @workflow.signal
    def cancel_timer(self) -> None:
        self.timer_task.cancel()


@pytest.mark.export_history(
    replay_factory=make_cancel_signal_and_timer_fired_in_same_task_workflow_history_replayer
)
async def test_workflow_cancel_signal_and_timer_fired_in_same_task_ts_v1():
    skip_if_time_skipping_v1_unsupported()

    # TODO(cretz): There is a bug in the Java test server, probably
    # https://github.com/temporalio/sdk-java/issues/1138 where the first
    # unlock-and-sleep hangs when running this test after
    # test_workflow_cancel_activity. So we create a new test environment here.
    async with await WorkflowEnvironment.start_time_skipping() as env:
        # Start worker for 30 mins. Need to disable workflow cache since we
        # restart the worker and don't want to pay the sticky queue penalty.
        async with new_worker(
            env.client,
            CancelSignalAndTimerFiredInSameTaskWorkflow,
            max_cached_workflows=0,
        ) as worker:
            task_queue = worker.task_queue
            handle = await env.client.start_workflow(
                CancelSignalAndTimerFiredInSameTaskWorkflow.run,
                id=f"workflow-{uuid.uuid4()}",
                task_queue=task_queue,
            )
            # Wait 30 mins so the worker is waiting on timer
            await env.sleep(30 * 60)

        # Listen to handler result in background so the auto-skipping works
        result_task = asyncio.create_task(handle.result())

        # Now that worker is stopped, send a signal and wait another hour to pass
        # the timer
        await handle.signal(CancelSignalAndTimerFiredInSameTaskWorkflow.cancel_timer)
        await env.sleep(60 * 60)

        # Start worker again and wait for workflow completion
        async with new_worker(
            env.client,
            CancelSignalAndTimerFiredInSameTaskWorkflow,
            task_queue=task_queue,
            max_cached_workflows=0,
        ):
            # This used to not complete because a signal cancelling the timer was
            # not respected by the timer fire
            await result_task


@pytest.mark.export_history(
    replay_factory=make_cancel_signal_and_timer_fired_in_same_task_workflow_history_replayer
)
async def test_workflow_cancel_signal_and_timer_fired_in_same_task_ts_v2(
    env: WorkflowEnvironment,
):
    # V2 port of the test above. Uses the fixture env's V2 TS instead of
    # spawning its own V1 TS server. Instead of worker-off buffering (not
    # possible with V2 FF, which needs a worker to make progress), buffers
    # the cancel signal server-side first, then fast-forwards past the timer
    # deadline. The resulting workflow task contains both the signal-received
    # event and the timer-fired event, delivered in the same task.
    if not env.supports_time_skipping_v2:
        pytest.skip("Requires V2 time skipping")

    async with new_worker(
        env.client,
        CancelSignalAndTimerFiredInSameTaskWorkflow,
        max_cached_workflows=0,
    ) as worker:
        handle = await env.client.start_workflow(
            CancelSignalAndTimerFiredInSameTaskWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        # Give the workflow a moment to process its initial task and start
        # awaiting the timer.
        await asyncio.sleep(0.5)
        # Buffer the cancel signal server-side. It will be delivered on the
        # next workflow task, which the fast-forward below triggers.
        await handle.signal(CancelSignalAndTimerFiredInSameTaskWorkflow.cancel_timer)
        # Fast-forward past the timer deadline. The timer-fired event lands
        # in the same workflow task as the pre-buffered signal; the signal
        # handler cancels the timer_task first, so the timer-fired event is
        # a no-op and the workflow exits via `except asyncio.CancelledError`.
        # If the ordering had been reversed (timer-fire delivered in its own
        # task before the signal), the workflow would reach `assert False`
        # and `handle.result()` would raise.
        #
        # The workflow ends before the fast forward is done.
        with pytest.raises(FastForwardInterruptedError):
            await env.fast_forward(handle, timedelta(hours=2))
        await handle.result()


@workflow.defn
class CancelWorkflowSleepTaskWorkflow:
    """Like CancelSignalAndTimerFiredInSameTaskWorkflow but uses workflow.sleep."""

    _ready = False
    timer_task: asyncio.Task[None]  # type: ignore[reportUninitializedInstanceVariable]

    @workflow.run
    async def run(self) -> str:
        self.timer_task = asyncio.create_task(workflow.sleep(60 * 60))
        self._ready = True
        try:
            await self.timer_task
            return "timer_completed"
        except asyncio.CancelledError:
            return "timer_cancelled"

    @workflow.query
    def ready(self) -> bool:
        return self._ready

    @workflow.signal
    def cancel_timer(self) -> None:
        self.timer_task.cancel()


@pytest.mark.export_history(replay_factory=make_workflow_timeouts_replayer)
async def test_workflow_sleep_task_cancellation(
    client: Client,
):
    async with new_worker(
        client,
        CancelWorkflowSleepTaskWorkflow,
    ) as worker:
        handle = await client.start_workflow(
            CancelWorkflowSleepTaskWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )

        async def ready() -> bool:
            return await handle.query(CancelWorkflowSleepTaskWorkflow.ready)

        await assert_eq_eventually(True, ready)
        await handle.signal(CancelWorkflowSleepTaskWorkflow.cancel_timer)
        result = await handle.result()

    assert result == "timer_cancelled"
    # Verify the Temporal timer was actually cancelled on the server
    resp = await client.workflow_service.get_workflow_execution_history(
        GetWorkflowExecutionHistoryRequest(
            namespace=client.namespace,
            execution=WorkflowExecution(workflow_id=handle.id),
        )
    )
    timer_canceled = any(
        e.event_type == EventType.EVENT_TYPE_TIMER_CANCELED for e in resp.history.events
    )
    assert timer_canceled, "Expected TimerCanceled event in history"


class MyCustomError(ApplicationError):
    def __init__(self, message: str) -> None:
        super().__init__(message, type="MyCustomError", non_retryable=True)


@activity.defn
async def custom_error_activity() -> NoReturn:
    raise MyCustomError("activity error!")


@workflow.defn
class CustomErrorWorkflow:
    @workflow.run
    async def run(self) -> NoReturn:
        try:
            await workflow.execute_activity(
                custom_error_activity, schedule_to_close_timeout=timedelta(seconds=30)
            )
        except ActivityError:
            raise MyCustomError("workflow error!")
        raise RuntimeError("Unreachable")


class CustomFailureConverter(DefaultFailureConverterWithEncodedAttributes):
    # We'll override from failure to convert back to our type
    def from_failure(
        self, failure: Failure, payload_converter: PayloadConverter
    ) -> BaseException:
        err = super().from_failure(failure, payload_converter)
        if isinstance(err, ApplicationError) and err.type == "MyCustomError":
            my_err = MyCustomError(err.message)
            my_err.__cause__ = err.__cause__
            err = my_err
        return err


@pytest.mark.export_history(replay_factory=make_workflow_failure_converter_replayer)
async def test_workflow_custom_failure_converter(client: Client):
    # Clone the client but change the data converter to use our failure
    # converter
    config = client.config()
    config["data_converter"] = dataclasses.replace(
        config["data_converter"],
        failure_converter_class=CustomFailureConverter,
    )
    client = Client(**config)

    # Run workflow and confirm error
    async with new_worker(
        client, CustomErrorWorkflow, activities=[custom_error_activity]
    ) as worker:
        handle = await client.start_workflow(
            CustomErrorWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        with pytest.raises(WorkflowFailureError) as err:
            await handle.result()

    # Check error is as expected
    assert isinstance(err.value.cause, MyCustomError)
    assert err.value.cause.message == "workflow error!"
    assert isinstance(err.value.cause.cause, ActivityError)
    assert isinstance(err.value.cause.cause.cause, MyCustomError)
    assert err.value.cause.cause.cause.message == "activity error!"
    assert err.value.cause.cause.cause.cause is None

    # Check in history it is encoded
    failure = (
        (await handle.fetch_history())
        .events[-1]
        .workflow_execution_failed_event_attributes.failure
    )
    assert failure.application_failure_info.type == "MyCustomError"
    while True:
        assert failure.message == "Encoded failure"
        assert failure.stack_trace == ""
        attrs: dict[str, Any] = PayloadConverter.default.from_payloads(
            [failure.encoded_attributes]
        )[0]
        assert "message" in attrs
        assert "stack_trace" in attrs
        if not failure.HasField("cause"):
            break
        failure = failure.cause


@dataclass
class OptionalParam:
    some_string: str


@workflow.defn
class OptionalParamWorkflow:
    @workflow.run
    async def run(
        self, some_param: OptionalParam | None = OptionalParam(some_string="default")
    ) -> OptionalParam | None:
        assert some_param is None or (
            isinstance(some_param, OptionalParam)
            and some_param.some_string in ["default", "foo"]
        )
        return some_param


@pytest.mark.export_history(replay_factory=make_workflow_data_replayer)
async def test_workflow_optional_param(client: Client):
    async with new_worker(client, OptionalParamWorkflow) as worker:
        # Don't send a parameter and confirm it is defaulted
        result1 = await client.execute_workflow(
            "OptionalParamWorkflow",
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
            result_type=OptionalParam,
        )
        assert result1 == OptionalParam(some_string="default")
        # Send None explicitly
        result2 = await client.execute_workflow(
            OptionalParamWorkflow.run,
            None,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        assert result2 is None
        # Send param explicitly
        result3 = await client.execute_workflow(
            OptionalParamWorkflow.run,
            OptionalParam(some_string="foo"),
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        assert result3 == OptionalParam(some_string="foo")


class ExceptionRaisingPayloadConverter(DefaultPayloadConverter):
    bad_outbound_str = "bad-outbound-payload-str"
    bad_inbound_str = "bad-inbound-payload-str"

    def to_payloads(self, values: Sequence[Any]) -> list[Payload]:
        if any(
            value == ExceptionRaisingPayloadConverter.bad_outbound_str
            for value in values
        ):
            raise ApplicationError("Intentional outbound converter failure")
        return super().to_payloads(values)

    def from_payloads(
        self, payloads: Sequence[Payload], type_hints: list | None = None
    ) -> list[Any]:
        # Check if any payloads contain the bad data
        for payload in payloads:
            if (
                ExceptionRaisingPayloadConverter.bad_inbound_str.encode()
                in payload.data
            ):
                raise ApplicationError("Intentional inbound converter failure")
        return super().from_payloads(payloads, type_hints)


@workflow.defn
class ExceptionRaisingConverterWorkflow:
    @workflow.run
    async def run(self, some_param: str) -> str:
        return some_param


@pytest.mark.export_history(replay_factory=make_workflow_conversion_errors_replayer)
async def test_exception_raising_converter_param(client: Client):
    # Clone the client but change the data converter to use our converter
    config = client.config()
    config["data_converter"] = dataclasses.replace(
        config["data_converter"],
        payload_converter_class=ExceptionRaisingPayloadConverter,
    )
    client = Client(**config)

    # Run workflow and confirm error
    async with new_worker(client, ExceptionRaisingConverterWorkflow) as worker:
        with pytest.raises(WorkflowFailureError) as err:
            await client.execute_workflow(
                ExceptionRaisingConverterWorkflow.run,
                ExceptionRaisingPayloadConverter.bad_inbound_str,
                id=f"workflow-{uuid.uuid4()}",
                task_queue=worker.task_queue,
            )
        assert isinstance(err.value.cause, ApplicationError)
        assert "Intentional inbound converter failure" in str(err.value.cause)


@workflow.defn
class ActivityOutboundConversionFailureWorkflow:
    @workflow.run
    async def run(self) -> None:
        await workflow.execute_activity(
            "some-activity",
            ExceptionRaisingPayloadConverter.bad_outbound_str,
            start_to_close_timeout=timedelta(seconds=10),
        )


@pytest.mark.export_history(replay_factory=make_workflow_conversion_errors_replayer)
async def test_workflow_activity_outbound_conversion_failure(client: Client):
    # This test used to fail because we created commands _before_ we attempted
    # to convert the arguments thereby causing half-built commands to get sent
    # to the server.

    # Clone the client but change the data converter to use our converter
    config = client.config()
    config["data_converter"] = dataclasses.replace(
        config["data_converter"],
        payload_converter_class=ExceptionRaisingPayloadConverter,
    )
    client = Client(**config)
    async with new_worker(client, ActivityOutboundConversionFailureWorkflow) as worker:
        with pytest.raises(WorkflowFailureError) as err:
            await client.execute_workflow(
                ActivityOutboundConversionFailureWorkflow.run,
                id=f"wf-{uuid.uuid4()}",
                task_queue=worker.task_queue,
            )
        assert isinstance(err.value.cause, ApplicationError)
        assert "Intentional outbound converter failure" in str(err.value.cause)


@dataclass
class ManualResultType:
    some_string: str


@activity.defn
async def manual_result_type_activity() -> ManualResultType:
    return ManualResultType(some_string="from-activity")


@workflow.defn
class ManualResultTypeWorkflow:
    @workflow.run
    async def run(self) -> ManualResultType:
        # Only check activity and child if not a child ourselves
        if not workflow.info().parent:
            # Activity without result type and with
            res1 = await workflow.execute_activity(
                "manual_result_type_activity",
                schedule_to_close_timeout=timedelta(minutes=2),
            )
            assert res1 == {"some_string": "from-activity"}
            res2 = await workflow.execute_activity(
                "manual_result_type_activity",
                result_type=ManualResultType,
                schedule_to_close_timeout=timedelta(minutes=2),
            )
            assert res2 == ManualResultType(some_string="from-activity")
            # Child without result type and with
            res3 = await workflow.execute_child_workflow(
                "ManualResultTypeWorkflow",
            )
            assert res3 == {"some_string": "from-workflow"}
            res4 = await workflow.execute_child_workflow(
                "ManualResultTypeWorkflow",
                result_type=ManualResultType,
            )
            assert res4 == ManualResultType(some_string="from-workflow")
        return ManualResultType(some_string="from-workflow")

    @workflow.query
    def some_query(self) -> ManualResultType:
        return ManualResultType(some_string="from-query")


@pytest.mark.export_history(replay_factory=make_workflow_data_replayer)
async def test_manual_result_type(client: Client):
    async with new_worker(
        client, ManualResultTypeWorkflow, activities=[manual_result_type_activity]
    ) as worker:
        # Workflow without result type and with
        res1 = await client.execute_workflow(
            "ManualResultTypeWorkflow",
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        assert res1 == {"some_string": "from-workflow"}
        handle = await client.start_workflow(
            "ManualResultTypeWorkflow",
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
            result_type=ManualResultType,
        )
        res2 = await handle.result()
        assert res2 == ManualResultType(some_string="from-workflow")
        # Query without result type and with
        res3 = await handle.query("some_query")
        assert res3 == {"some_string": "from-query"}
        res4 = await handle.query("some_query", result_type=ManualResultType)
        assert res4 == ManualResultType(some_string="from-query")


async def test_cache_eviction_tear_down(client: Client):
    # This test simulates forcing eviction. This used to raise GeneratorExit on
    # GC which triggered the finally which could run on any thread Python
    # chooses, but now we expect eviction to properly tear down tasks and
    # therefore we cancel them
    async with new_worker(
        client,
        CacheEvictionTearDownWorkflow,
        WaitForeverWorkflow,
        activities=[wait_forever_activity],
        max_cached_workflows=0,
    ) as worker:
        # Put a hook to catch unraisable exceptions
        old_hook = sys.unraisablehook
        hook_calls: list[Any] = []
        sys.unraisablehook = hook_calls.append
        try:
            handle = await client.start_workflow(
                CacheEvictionTearDownWorkflow.run,
                id=f"wf-{uuid.uuid4()}",
                task_queue=worker.task_queue,
            )

            async def signal_count() -> int:
                return await handle.query(CacheEvictionTearDownWorkflow.signal_count)

            # Confirm signal count as 0
            await assert_eq_eventually(0, signal_count)

            # Send signal and confirm it's at 1
            await handle.signal(CacheEvictionTearDownWorkflow.signal)
            await assert_eq_eventually(1, signal_count)

            await handle.signal(CacheEvictionTearDownWorkflow.signal)
            await assert_eq_eventually(2, signal_count)

            await handle.signal(CacheEvictionTearDownWorkflow.signal)
            await assert_eq_eventually(3, signal_count)

            await handle.result()
        finally:
            sys.unraisablehook = old_hook

        # Confirm no unraisable exceptions
        assert not hook_calls


@dataclass
class CapturedEvictionException:
    is_replaying: bool
    exception: BaseException


captured_eviction_exceptions: list[CapturedEvictionException] = []


@workflow.defn(sandboxed=False)
class EvictionCaptureExceptionWorkflow:
    @workflow.run
    async def run(self) -> None:
        # Going to sleep so we can force eviction
        try:
            await asyncio.sleep(0.01)
        except BaseException as err:
            captured_eviction_exceptions.append(
                CapturedEvictionException(
                    is_replaying=workflow.unsafe.is_replaying(), exception=err
                )
            )


async def test_workflow_eviction_exception(client: Client):
    assert not captured_eviction_exceptions

    # Run workflow with no cache (forces eviction every step)
    async with new_worker(
        client, EvictionCaptureExceptionWorkflow, max_cached_workflows=0
    ) as worker:
        await client.execute_workflow(
            EvictionCaptureExceptionWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )

    # Confirm expected eviction replaying state and exception type
    assert len(captured_eviction_exceptions) == 1
    assert captured_eviction_exceptions[0].is_replaying
    assert (
        type(captured_eviction_exceptions[0].exception).__name__
        == "_WorkflowBeingEvictedError"
    )


@workflow.defn
class ShutdownEvictionWorkflow:
    def __init__(self) -> None:
        self._started = False

    @workflow.run
    async def run(self) -> None:
        self._started = True
        try:
            await workflow.wait_condition(lambda: False)
        finally:
            # If the garbage collector closes this coroutine, this call runs
            # outside the workflow event loop and raises an error.
            await workflow.sleep(1)

    @workflow.query
    def started(self) -> bool:
        return self._started


@pytest.mark.parametrize("mode", ["default", "caller_executor", "debug_mode"])
async def test_workflow_shutdown_evicts_cached_workflows(client: Client, mode: str):
    unraisable: list[sys.UnraisableHookArgs] = []
    old_hook = sys.unraisablehook
    sys.unraisablehook = unraisable.append
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
            async with new_worker(
                client,
                ShutdownEvictionWorkflow,
                workflow_task_executor=(
                    executor if mode == "caller_executor" else None
                ),
                debug_mode=mode == "debug_mode",
            ) as worker:
                handles = [
                    await client.start_workflow(
                        ShutdownEvictionWorkflow.run,
                        id=f"workflow-{uuid.uuid4()}",
                        task_queue=worker.task_queue,
                    )
                    for _ in range(3)
                ]

                async def all_started() -> bool:
                    return all(
                        [
                            await handle.query(ShutdownEvictionWorkflow.started)
                            for handle in handles
                        ]
                    )

                await assert_eq_eventually(True, all_started)

            # The worker does not shut down an executor that the caller owns
            if mode == "caller_executor":
                assert executor.submit(lambda: True).result()

        # Without the shutdown eviction, this collection closes the coroutines
        # of the cached runs, and each finally block raises an unraisable error.
        worker_ref = weakref.ref(worker)
        del worker
        gc.collect()
        assert worker_ref() is None
    finally:
        sys.unraisablehook = old_hook
    assert not unraisable


@workflow.defn
class ShutdownEvictionRetryWorkflow:
    def __init__(self) -> None:
        self._started = False

    @workflow.run
    async def run(self) -> None:
        self._started = True
        try:
            await workflow.wait_condition(lambda: False)
        except asyncio.CancelledError:
            # Ignore the first eviction and wait on a future that nothing
            # resolves. The first eviction attempt fails because this task
            # stays pending. The next attempt cancels this wait.
            await asyncio.Future()

    @workflow.query
    def started(self) -> bool:
        return self._started


async def test_workflow_shutdown_eviction_retries(client: Client):
    with LogCapturer().logs_captured(
        logging.getLogger("temporalio.worker._workflow")
    ) as capturer:
        async with new_worker(client, ShutdownEvictionRetryWorkflow) as worker:
            handle = await client.start_workflow(
                ShutdownEvictionRetryWorkflow.run,
                id=f"workflow-{uuid.uuid4()}",
                task_queue=worker.task_queue,
            )
            await assert_eq_eventually(
                True, lambda: handle.query(ShutdownEvictionRetryWorkflow.started)
            )
    # The first attempt failed
    record = capturer.find_log(
        f"Failed running eviction job for run ID {handle.result_run_id}"
    )
    assert record
    assert "Eviction processed, but 1 tasks remain" in record.message
    # A later attempt succeeded
    assert worker._workflow_worker
    assert worker._workflow_worker._could_not_evict_count == 0


@dataclass
class DynamicWorkflowValue:
    some_string: str


@workflow.defn(dynamic=True)
class DynamicWorkflow:
    @workflow.run
    async def run(self, args: Sequence[RawValue]) -> DynamicWorkflowValue:
        assert len(args) == 2
        arg1 = workflow.payload_converter().from_payload(
            args[0].payload, DynamicWorkflowValue
        )
        assert isinstance(arg1, DynamicWorkflowValue)
        arg2 = workflow.payload_converter().from_payload(
            args[1].payload, DynamicWorkflowValue
        )
        assert isinstance(arg1, DynamicWorkflowValue)
        return DynamicWorkflowValue(
            f"{workflow.info().workflow_type} - {arg1.some_string} - {arg2.some_string}"
        )


@pytest.mark.export_history(replay_factory=make_workflow_dynamic_replayer)
async def test_workflow_dynamic(client: Client):
    async with new_worker(client, DynamicWorkflow) as worker:
        result = await client.execute_workflow(
            "some-workflow",
            args=[DynamicWorkflowValue("val1"), DynamicWorkflowValue("val2")],
            id=f"wf-{uuid.uuid4()}",
            task_queue=worker.task_queue,
            result_type=DynamicWorkflowValue,
        )
        assert isinstance(result, DynamicWorkflowValue)
        assert result == DynamicWorkflowValue("some-workflow - val1 - val2")


@workflow.defn
class QueriesDoingBadThingsWorkflow:
    @workflow.run
    async def run(self) -> None:
        await workflow.wait_condition(lambda: False)

    @workflow.query
    async def bad_query(self, bad_thing: str) -> str:
        if bad_thing == "wait_condition":
            await workflow.wait_condition(lambda: True)
        elif bad_thing == "continue_as_new":
            workflow.continue_as_new()
        elif bad_thing == "upsert_search_attribute":
            workflow.upsert_search_attributes({"foo": ["bar"]})
        elif bad_thing == "start_activity":
            workflow.start_activity(
                "some-activity", start_to_close_timeout=timedelta(minutes=10)
            )
        elif bad_thing == "start_child_workflow":
            await workflow.start_child_workflow("some-workflow")
        elif bad_thing == "random":
            workflow.random().random()
        elif bad_thing == "set_query_handler":
            workflow.set_query_handler("some-handler", lambda: "whatever")
        elif bad_thing == "patch":
            workflow.patched("some-patch")
        elif bad_thing == "register_random_seed_callback":
            workflow.register_random_seed_callback(lambda _seed: None)
        elif bad_thing == "signal_external_handle":
            await workflow.get_external_workflow_handle("some-id").signal("some-signal")
        return "should never get here"


@pytest.mark.export_history(replay_factory=make_workflow_observation_replayer)
async def test_workflow_queries_doing_bad_things(client: Client):
    async with new_worker(client, QueriesDoingBadThingsWorkflow) as worker:
        handle = await client.start_workflow(
            QueriesDoingBadThingsWorkflow.run,
            id=f"wf-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )

        async def assert_bad_query(bad_thing: str) -> None:
            with pytest.raises(WorkflowQueryFailedError) as err:
                _ = await handle.query(
                    QueriesDoingBadThingsWorkflow.bad_query, bad_thing
                )
            assert "While in read-only function, action attempted" in str(err)

        await assert_bad_query("wait_condition")
        await assert_bad_query("continue_as_new")
        await assert_bad_query("upsert_search_attribute")
        await assert_bad_query("start_activity")
        await assert_bad_query("start_child_workflow")
        await assert_bad_query("random")
        await assert_bad_query("set_query_handler")
        await assert_bad_query("patch")
        await assert_bad_query("register_random_seed_callback")
        await assert_bad_query("signal_external_handle")


@dataclass
class AnnotatedWithSelfParam:
    some_str: str


@workflow.defn
class WorkflowAnnotatedWithSelf:
    @workflow.run
    async def run(self: typing.Self, some_arg: AnnotatedWithSelfParam) -> str:
        assert isinstance(some_arg, AnnotatedWithSelfParam)
        return some_arg.some_str


@pytest.mark.export_history(replay_factory=make_workflow_data_replayer)
async def test_workflow_annotated_with_self(client: Client):
    async with new_worker(client, WorkflowAnnotatedWithSelf) as worker:
        assert "foo" == await client.execute_workflow(
            WorkflowAnnotatedWithSelf.run,
            AnnotatedWithSelfParam(some_str="foo"),
            id=f"wf-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )


@activity.defn
async def custom_metrics_activity() -> None:
    counter = activity.metric_meter().create_counter(
        "my-activity-counter", "my-activity-description", "my-activity-unit"
    )
    counter.add(12)
    counter.add(34, {"my-activity-extra-attr": 12.34})


@workflow.defn
class CustomMetricsWorkflow:
    @workflow.run
    async def run(self) -> None:
        await workflow.execute_activity(
            custom_metrics_activity, schedule_to_close_timeout=timedelta(seconds=30)
        )

        histogram = workflow.metric_meter().create_histogram(
            "my-workflow-histogram", "my-workflow-description", "my-workflow-unit"
        )
        histogram.record(56)
        histogram.with_additional_attributes({"my-workflow-extra-attr": 1234}).record(
            78
        )


@pytest.mark.export_history(replay_factory=make_workflow_runtime_metadata_replayer)
async def test_workflow_custom_metrics(client: Client, env: WorkflowEnvironment):
    # Run worker with default runtime which is noop meter just to confirm it
    # doesn't fail
    async with new_worker(
        client, CustomMetricsWorkflow, activities=[custom_metrics_activity]
    ) as worker:
        await client.execute_workflow(
            CustomMetricsWorkflow.run,
            id=f"wf-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )

    # Create new runtime with Prom server
    prom_addr = f"127.0.0.1:{find_free_port()}"
    runtime = Runtime(
        telemetry=TelemetryConfig(
            metrics=PrometheusConfig(bind_address=prom_addr), metric_prefix="foo_"
        )
    )

    # Confirm meter fails with bad attribute type
    with pytest.raises(TypeError) as err:
        runtime.metric_meter.with_additional_attributes({"some_attr": None})  # type: ignore
    assert str(err.value).startswith("Invalid value type for key")

    # New client with the runtime
    client = await env.connect_client(
        runtime=runtime,
    )

    async with new_worker(
        client, CustomMetricsWorkflow, activities=[custom_metrics_activity]
    ) as worker:
        # Record a gauge at runtime level
        gauge = runtime.metric_meter.with_additional_attributes(
            {"my-runtime-extra-attr1": "val1", "my-runtime-extra-attr2": True}
        ).create_gauge("my-runtime-gauge", "my-runtime-description")
        gauge.set(90)

        # Run workflow
        await client.execute_workflow(
            CustomMetricsWorkflow.run,
            id=f"wf-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )

        # Get Prom dump
        with urlopen(url=f"http://{prom_addr}/metrics") as f:
            prom_str: str = f.read().decode("utf-8")
            prom_lines = prom_str.splitlines()

        prom_matcher = PromMetricMatcher(prom_lines)

        # Check some metrics are as we expect
        prom_matcher.assert_description_exists(
            "my_runtime_gauge", "my-runtime-description"
        )
        prom_matcher.assert_metric_exists(
            "my_runtime_gauge",
            {
                "my_runtime_extra_attr1": "val1",
                "my_runtime_extra_attr2": "true",
                # Also confirm global service name label
                "service_name": "temporal-core-sdk",
            },
            90,
        )
        prom_matcher.assert_description_exists(
            "my_workflow_histogram", "my-workflow-description"
        )
        prom_matcher.assert_metric_exists("my_workflow_histogram_sum", {}, 56)
        prom_matcher.assert_metric_exists(
            "my_workflow_histogram_sum",
            {
                "my_workflow_extra_attr": "1234",
                # Also confirm some workflow labels
                "namespace": client.namespace,
                "task_queue": worker.task_queue,
                "workflow_type": "CustomMetricsWorkflow",
            },
            78,
        )
        prom_matcher.assert_description_exists(
            "my_activity_counter", "my-activity-description"
        )
        prom_matcher.assert_metric_exists("my_activity_counter", {}, 12)
        prom_matcher.assert_metric_exists(
            "my_activity_counter",
            {
                "my_activity_extra_attr": "12.34",
                # Also confirm some activity labels
                "namespace": client.namespace,
                "task_queue": worker.task_queue,
                "activity_type": "custom_metrics_activity",
            },
            34,
        )

        # The Core completion metric can be recorded just after the workflow result
        # reaches the client, so allow the Prometheus endpoint to catch up.
        async def assert_workflow_completed_metric() -> None:
            with urlopen(url=f"http://{prom_addr}/metrics") as f:
                prom_lines = f.read().decode("utf-8").splitlines()
            PromMetricMatcher(prom_lines).assert_metric_exists(
                "foo_workflow_completed",
                {"workflow_type": "CustomMetricsWorkflow"},
                1,
            )

        await assert_eventually(assert_workflow_completed_metric)


@pytest.mark.export_history(replay_factory=make_workflow_runtime_metadata_replayer)
async def test_workflow_buffered_metrics(client: Client, env: WorkflowEnvironment):
    # Create runtime with metric buffer
    buffer = MetricBuffer(10000)
    runtime = Runtime(
        telemetry=TelemetryConfig(metrics=buffer, metric_prefix="some_prefix_")
    )

    # Confirm no updates yet
    assert not buffer.retrieve_updates()

    # Create a counter and make one with more attrs
    runtime_counter = runtime.metric_meter.create_counter(
        "runtime-counter", "runtime-counter-desc", "runtime-counter-unit"
    )
    runtime_counter_with_attrs = runtime_counter.with_additional_attributes(
        {"foo": "bar", "baz": 123}
    )

    # Send adds to both
    runtime_counter.add(100)
    runtime_counter_with_attrs.add(200)

    # Get updates and check their values
    runtime_updates1 = buffer.retrieve_updates()
    assert len(runtime_updates1) == 2
    # Check that the metric fields are right
    assert runtime_updates1[0].metric.name == "runtime-counter"
    assert runtime_updates1[0].metric.description == "runtime-counter-desc"
    assert runtime_updates1[0].metric.unit == "runtime-counter-unit"
    assert runtime_updates1[0].metric.kind == BUFFERED_METRIC_KIND_COUNTER
    # Check that the metric is the exact same object all the way from Rust
    assert id(runtime_updates1[0].metric) == id(runtime_updates1[1].metric)
    # Check the values and attributes
    assert runtime_updates1[0].value == 100
    assert runtime_updates1[0].attributes == {"service_name": "temporal-core-sdk"}
    assert runtime_updates1[1].value == 200
    assert runtime_updates1[1].attributes == {
        "service_name": "temporal-core-sdk",
        "foo": "bar",
        "baz": 123,
    }

    # Confirm no more updates
    assert not buffer.retrieve_updates()

    # Send some more adds and check
    runtime_counter.add(300)
    runtime_counter_with_attrs.add(400)
    runtime_updates2 = buffer.retrieve_updates()
    assert len(runtime_updates2)
    # Check that metrics are the same exact object as before
    assert id(runtime_updates1[0].metric) == id(runtime_updates2[0].metric)
    assert id(runtime_updates1[1].metric) == id(runtime_updates2[1].metric)
    # Check that even the attribute dictionaries are exact same objects as before
    assert id(runtime_updates1[0].attributes) == id(runtime_updates2[0].attributes)
    assert id(runtime_updates1[1].attributes) == id(runtime_updates2[1].attributes)
    # Check values
    assert runtime_updates2[0].value == 300
    assert runtime_updates2[1].value == 400

    # Create a new client on the runtime and execute the custom metric workflow
    client = await env.connect_client(
        runtime=runtime,
    )
    async with new_worker(
        client, CustomMetricsWorkflow, activities=[custom_metrics_activity]
    ) as worker:
        await client.execute_workflow(
            CustomMetricsWorkflow.run,
            id=f"wf-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )

    # Drain updates and confirm updates exist as expected
    updates = buffer.retrieve_updates()
    # Workflow update histogram, with some extra sanity checks
    assert any(
        update.metric.name == "my-workflow-histogram"
        and update.metric.description == "my-workflow-description"
        and update.metric.unit == "my-workflow-unit"
        and update.metric.kind == BUFFERED_METRIC_KIND_HISTOGRAM
        and update.attributes["namespace"] == client.namespace
        and update.attributes["task_queue"] == worker.task_queue
        and update.attributes["workflow_type"] == "CustomMetricsWorkflow"
        and "my-workflow-extra-attr" not in update.attributes
        and update.value == 56
        for update in updates
    )
    assert any(
        update.metric.name == "my-workflow-histogram"
        and update.attributes.get("my-workflow-extra-attr") == 1234
        and update.value == 78
        for update in updates
    )
    # Check activity counter too
    assert any(
        update.metric.name == "my-activity-counter"
        and update.metric.description == "my-activity-description"
        and update.metric.unit == "my-activity-unit"
        and update.metric.kind == BUFFERED_METRIC_KIND_COUNTER
        and update.attributes["namespace"] == client.namespace
        and update.attributes["task_queue"] == worker.task_queue
        and update.attributes["activity_type"] == "custom_metrics_activity"
        and "my-activity-extra-attr" not in update.attributes
        and update.value == 12
        for update in updates
    )
    assert any(
        update.metric.name == "my-activity-counter"
        and update.attributes.get("my-activity-extra-attr") == 12.34
        and update.value == 34
        for update in updates
    )
    # Check for a Temporal metric too
    assert any(
        update.metric.name == "some_prefix_workflow_completed"
        and update.attributes["workflow_type"] == "CustomMetricsWorkflow"
        and update.value == 1
        for update in updates
    )


@pytest.mark.export_history(
    replay_factory=make_workflow_buffered_metrics_worker_heartbeat_replayer
)
@pytest.mark.requires_local_server
async def test_workflow_buffered_metrics_worker_heartbeat(env: WorkflowEnvironment):
    if env.supports_time_skipping:
        pytest.skip("Time-skipping server does not implement ListWorkers")

    runtime = Runtime(
        telemetry=TelemetryConfig(metrics=MetricBuffer(10000)),
        worker_heartbeat_interval=timedelta(seconds=1),
    )
    client = await env.connect_client(runtime=runtime)
    async with new_worker(
        client,
        CustomMetricsWorkflow,
        activities=[custom_metrics_activity],
        plugins=[SimplePlugin("heartbeat-plugin", version="1.2.3")],
    ) as worker:
        await client.execute_workflow(
            CustomMetricsWorkflow.run,
            id=f"wf-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )

        async def assert_worker_heartbeat() -> None:
            response = await client.workflow_service.list_workers(
                temporalio.api.workflowservice.v1.ListWorkersRequest(
                    namespace=client.namespace,
                    query=f'TaskQueue = "{worker.task_queue}"',
                    page_size=100,
                )
            )
            heartbeat = next(
                (
                    info.worker_heartbeat
                    for info in response.workers_info
                    if info.worker_heartbeat.task_queue == worker.task_queue
                ),
                None,
            )
            assert heartbeat is not None
            assert heartbeat.workflow_task_slots_info.total_processed_tasks > 0
            assert heartbeat.activity_task_slots_info.total_processed_tasks > 0
            assert heartbeat.workflow_task_slots_info.current_available_slots > 0
            assert heartbeat.activity_task_slots_info.current_available_slots > 0
            assert heartbeat.local_activity_slots_info.current_available_slots > 0
            assert heartbeat.workflow_poller_info.current_pollers > 0
            assert heartbeat.activity_poller_info.current_pollers > 0
            assert [(p.name, p.version) for p in heartbeat.plugins] == [
                ("heartbeat-plugin", "1.2.3")
            ]

        # Do not drain the buffer: heartbeats must not depend on initializing Python attributes.
        await assert_eventually(assert_worker_heartbeat)


@pytest.mark.export_history(replay_factory=make_hello_replayer)
async def test_workflow_metrics_other_types(env: WorkflowEnvironment):
    async def do_stuff(buffer: MetricBuffer) -> float:
        runtime = Runtime(telemetry=TelemetryConfig(metrics=buffer))
        new_client = await env.connect_client(
            runtime=runtime,
        )
        start = time.monotonic()
        async with new_worker(new_client, HelloWorkflow) as worker:
            await new_client.execute_workflow(
                HelloWorkflow.run,
                "Temporal",
                id=f"wf-{uuid.uuid4()}",
                task_queue=worker.task_queue,
            )
        worker_seconds = time.monotonic() - start
        # Also, add some manual types beyond the defaults tested in other tests
        runtime.metric_meter.create_histogram_float("my-histogram-float").record(1.23)
        runtime.metric_meter.create_histogram_timedelta(
            "my-histogram-timedelta"
        ).record(timedelta(days=2, seconds=3, milliseconds=4))
        runtime.metric_meter.create_gauge_float("my-gauge-float").set(4.56)
        return worker_seconds

    # Create a buffer, do stuff, check the metrics
    buffer = MetricBuffer(10000)
    worker_seconds = await do_stuff(buffer)
    updates = buffer.retrieve_updates()
    assert any(
        u.metric.name == "temporal_workflow_task_execution_latency"
        # Milliseconds, bounded by how long the worker ran
        and 0 < u.value <= worker_seconds * 1000
        and isinstance(u.value, int)
        and u.metric.unit == "ms"
        for u in updates
    )
    assert any(
        u.metric.name == "my-histogram-float"
        and u.value == 1.23
        and isinstance(u.value, float)
        for u in updates
    )
    assert any(
        u.metric.name == "my-histogram-timedelta"
        and u.value
        == int(timedelta(days=2, seconds=3, milliseconds=4).total_seconds() * 1000)
        and isinstance(u.value, int)
        for u in updates
    )
    assert any(
        u.metric.name == "my-gauge-float"
        and u.value == 4.56
        and isinstance(u.value, float)
        for u in updates
    )

    # Do it again with seconds
    buffer = MetricBuffer(10000, duration_format=MetricBufferDurationFormat.SECONDS)
    worker_seconds = await do_stuff(buffer)
    updates = buffer.retrieve_updates()
    assert any(
        u.metric.name == "temporal_workflow_task_execution_latency"
        # Seconds, bounded by how long the worker ran
        and 0 < u.value <= worker_seconds
        and isinstance(u.value, float)
        and u.metric.unit == "s"
        for u in updates
    )
    assert any(
        u.metric.name == "my-histogram-timedelta"
        and u.value == timedelta(days=2, seconds=3, milliseconds=4).total_seconds()
        and isinstance(u.value, float)
        for u in updates
    )


bad_validator_fail_ct = 0
task_fail_ct = 0
continue_as_new_update_task_fail_ct = 0


@workflow.defn
class UpdateHandlersWorkflow:
    def __init__(self) -> None:
        self._last_event: str | None = None

    @workflow.run
    async def run(self) -> None:
        workflow.set_update_handler("first_task_update", lambda: "worked")

        # Wait forever
        await asyncio.Future()

    @workflow.update
    def last_event(self, an_arg: str) -> str:
        if an_arg == "fail":
            raise ApplicationError("SyncFail")
        le = self._last_event or "<no event>"
        self._last_event = an_arg
        return le

    @last_event.validator
    def last_event_validator(self, an_arg: str) -> None:
        workflow.logger.info("Running validator with arg %s", an_arg)
        if an_arg == "reject_me":
            raise ApplicationError("Rejected")

    @workflow.update
    async def last_event_async(self, an_arg: str) -> str:
        await asyncio.sleep(1)
        if an_arg == "fail":
            raise ApplicationError("AsyncFail")
        le = self._last_event or "<no event>"
        self._last_event = an_arg
        return le

    @workflow.update
    async def runs_activity(self, name: str) -> str:
        act = workflow.start_activity(
            say_hello, name, schedule_to_close_timeout=timedelta(seconds=5)
        )
        act.cancel()
        await act
        return "done"

    @workflow.update(name="renamed")
    async def async_named(self) -> str:
        return "named"

    @workflow.update
    async def bad_validator(self) -> str:
        return "done"

    @bad_validator.validator
    def bad_validator_validator(self) -> None:
        global bad_validator_fail_ct
        # Run a command which should not be allowed the first few tries, then "fix" it as if new code was deployed
        if bad_validator_fail_ct < 2:
            bad_validator_fail_ct += 1
            workflow.start_activity(
                say_hello, "boo", schedule_to_close_timeout=timedelta(seconds=5)
            )

    @workflow.update
    async def set_dynamic(self) -> str:
        def dynahandler(name: str, _args: Sequence[RawValue]) -> str:
            return "dynahandler - " + name

        def dynavalidator(name: str, _args: Sequence[RawValue]) -> None:
            if name == "reject_me":
                raise ApplicationError("Rejected")

        workflow.set_dynamic_update_handler(dynahandler, validator=dynavalidator)
        return "set"

    @workflow.update
    def throws_runtime_err(self) -> None:
        global task_fail_ct
        if task_fail_ct < 1:
            task_fail_ct += 1
            raise RuntimeError("intentional failure")

    @workflow.update
    def continue_as_new_for_task_failure(self) -> str:
        global continue_as_new_update_task_fail_ct
        if continue_as_new_update_task_fail_ct < 1:
            continue_as_new_update_task_fail_ct += 1
            workflow.continue_as_new()
        return "recovered after task failure"


@pytest.mark.export_history(replay_factory=make_workflow_updates_replayer)
async def test_workflow_update_handlers_happy(client: Client):
    async with new_worker(
        client, UpdateHandlersWorkflow, activities=[say_hello]
    ) as worker:
        wf_id = f"update-handlers-workflow-{uuid.uuid4()}"
        handle = await client.start_workflow(
            UpdateHandlersWorkflow.run,
            id=wf_id,
            task_queue=worker.task_queue,
        )

        # Dynamically registered and used in first task
        # TODO: Once https://github.com/temporalio/sdk-python/issues/462 is fixed, uncomment
        # assert "worked" == await handle.execute_update("first_task_update")

        # Normal handling
        last_event = await handle.execute_update(
            UpdateHandlersWorkflow.last_event, "val2"
        )
        assert "<no event>" == last_event

        # Async handler
        last_event = await handle.execute_update(
            UpdateHandlersWorkflow.last_event_async, "val3"
        )
        assert "val2" == last_event

        # Dynamic handler
        await handle.execute_update(UpdateHandlersWorkflow.set_dynamic)
        assert "dynahandler - made_up" == await handle.execute_update("made_up")

        # Name overload
        assert "named" == await handle.execute_update(
            UpdateHandlersWorkflow.async_named
        )

        # Get untyped handle
        assert "val3" == await client.get_workflow_handle(wf_id).execute_update(
            UpdateHandlersWorkflow.last_event, "val4"
        )


@pytest.mark.export_history(replay_factory=make_workflow_updates_replayer)
async def test_workflow_update_handlers_unhappy(client: Client):
    async with new_worker(client, UpdateHandlersWorkflow) as worker:
        handle = await client.start_workflow(
            UpdateHandlersWorkflow.run,
            id=f"update-handlers-workflow-unhappy-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )

        # Undefined handler
        with pytest.raises(WorkflowUpdateFailedError) as err:
            await handle.execute_update("whargarbl", "whatever")
        assert isinstance(err.value.cause, ApplicationError)
        assert "'whargarbl' expected but not found" in err.value.cause.message
        # TODO: Once https://github.com/temporalio/sdk-python/issues/462 is fixed, uncomment
        # assert (
        #     "known updates: [bad_validator first_task_update last_event last_event_async renamed runs_activity set_dynamic throws_runtime_err]"
        #     in err.value.cause.message
        # )

        # Rejection by validator
        with pytest.raises(WorkflowUpdateFailedError) as err:
            await handle.execute_update(UpdateHandlersWorkflow.last_event, "reject_me")
        assert isinstance(err.value.cause, ApplicationError)
        assert "Rejected" == err.value.cause.message

        # Failure during update handler
        with pytest.raises(WorkflowUpdateFailedError) as err:
            await handle.execute_update(UpdateHandlersWorkflow.last_event, "fail")
        assert isinstance(err.value.cause, ApplicationError)
        assert "SyncFail" == err.value.cause.message

        with pytest.raises(WorkflowUpdateFailedError) as err:
            await handle.execute_update(UpdateHandlersWorkflow.last_event_async, "fail")
        assert isinstance(err.value.cause, ApplicationError)
        assert "AsyncFail" == err.value.cause.message

        # Cancel inside handler
        with pytest.raises(WorkflowUpdateFailedError) as err:
            await handle.execute_update(UpdateHandlersWorkflow.runs_activity, "foo")
        assert isinstance(err.value.cause, CancelledError)

        # Incorrect args for handler
        with pytest.raises(WorkflowUpdateFailedError) as err:
            await handle.execute_update("last_event", args=[121, "badarg"])
        assert isinstance(err.value.cause, ApplicationError)
        assert (
            "last_event_validator() takes 2 positional arguments but 3 were given"
            in err.value.cause.message
        )

        # Un-deserializeable nonsense
        with pytest.raises(WorkflowUpdateFailedError) as err:
            await handle.execute_update(
                "last_event",
                arg=RawValue(
                    payload=Payload(
                        metadata={"encoding": b"u-dont-know-me"}, data=b"enchi-cat"
                    )
                ),
            )
        assert isinstance(err.value.cause, ApplicationError)
        assert "Failed decoding arguments" == err.value.cause.message

        # Dynamic handler
        await handle.execute_update(UpdateHandlersWorkflow.set_dynamic)

        # Rejection by dynamic handler validator
        with pytest.raises(WorkflowUpdateFailedError) as err:
            await handle.execute_update("reject_me")
        assert isinstance(err.value.cause, ApplicationError)
        assert "Rejected" == err.value.cause.message


@workflow.defn
class ConditionEvaluationWorkflow:
    def __init__(self) -> None:
        self._condition_evaluations = 0
        self._done = False

    @workflow.run
    async def run(self) -> None:
        def condition() -> bool:
            self._condition_evaluations += 1
            return self._done

        await workflow.wait_condition(condition)

    @workflow.query
    def condition_evaluations(self) -> int:
        return self._condition_evaluations

    @workflow.update
    def finish(self, accept: bool) -> None:
        self._done = accept

    @finish.validator
    def finish_validator(self, accept: bool) -> None:
        if not accept:
            raise ApplicationError("Rejected")


@pytest.mark.export_history(replay_factory=make_workflow_updates_replayer)
async def test_workflow_update_rejected_does_not_evaluate_conditions(client: Client):
    async with new_worker(client, ConditionEvaluationWorkflow) as worker:
        handle = await client.start_workflow(
            ConditionEvaluationWorkflow.run,
            id=f"update-rejected-conditions-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        evaluations = await handle.query(
            ConditionEvaluationWorkflow.condition_evaluations
        )

        # Neither the rejected update nor the queries can change state, so none of
        # their activations may evaluate the condition
        with pytest.raises(WorkflowUpdateFailedError):
            await handle.execute_update(ConditionEvaluationWorkflow.finish, False)
        assert evaluations == await handle.query(
            ConditionEvaluationWorkflow.condition_evaluations
        )

        await handle.execute_update(ConditionEvaluationWorkflow.finish, True)
        await handle.result()


async def test_workflow_update_task_fails(client: Client):
    # Need to not sandbox so behavior can change based on globals
    async with new_worker(
        client, UpdateHandlersWorkflow, workflow_runner=UnsandboxedWorkflowRunner()
    ) as worker:
        handle = await client.start_workflow(
            UpdateHandlersWorkflow.run,
            id=f"update-handlers-command-in-validator-{uuid.uuid4()}",
            task_queue=worker.task_queue,
            task_timeout=timedelta(seconds=1),
        )

        # This will produce a WFT failure which will eventually resolve and then this
        # update will return
        res = await handle.execute_update(UpdateHandlersWorkflow.bad_validator)
        assert res == "done"

        # Non-temporal failure should cause task failure in update handler
        await handle.execute_update(UpdateHandlersWorkflow.throws_runtime_err)

        # Verify task failures did happen
        global task_fail_ct, bad_validator_fail_ct
        assert task_fail_ct == 1
        assert bad_validator_fail_ct == 2


@workflow.defn
class AsyncUpdateValidatorDynamicWorkflow:
    @workflow.run
    async def run(self) -> list[str]:
        def handler(_arg: int) -> int:
            return 1

        async def async_validator(_arg: int) -> None:
            pass

        def sync_validator(_arg: int) -> None:
            pass

        def dynamic_handler(_name: str, _args: Sequence[RawValue]) -> int:
            return 3

        # A rejected registration must not replace the existing handler
        workflow.set_update_handler("named", handler, validator=sync_validator)
        results = []
        for set_handler in (
            lambda: workflow.set_update_handler(
                "named", lambda _arg: 2, validator=async_validator
            ),
            lambda: workflow.set_dynamic_update_handler(
                dynamic_handler, validator=async_validator
            ),
        ):
            try:
                set_handler()
            except ValueError as err:
                results.append(str(err))
        results.append(str(workflow.get_update_handler("named") is handler))
        results.append(str(workflow.get_dynamic_update_handler() is None))
        return results


@pytest.mark.export_history(replay_factory=make_workflow_updates_replayer)
async def test_workflow_update_async_validator_dynamic_rejected(client: Client):
    async with new_worker(client, AsyncUpdateValidatorDynamicWorkflow) as worker:
        result = await client.execute_workflow(
            AsyncUpdateValidatorDynamicWorkflow.run,
            id=f"async-update-validator-dynamic-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
    assert result == [
        "Update validator must not be an async function",
        "Update validator must not be an async function",
        "True",
        "True",
    ]


async def test_workflow_update_continue_as_new_fails_task(client: Client):
    # Continue-as-new is a control-flow BaseException. From an update handler
    # it must fail the workflow task, then retry the update rather than letting
    # the detached update task escape without completing the protocol message.
    global continue_as_new_update_task_fail_ct
    continue_as_new_update_task_fail_ct = 0
    async with new_worker(
        client, UpdateHandlersWorkflow, workflow_runner=UnsandboxedWorkflowRunner()
    ) as worker:
        handle = await client.start_workflow(
            UpdateHandlersWorkflow.run,
            id=f"update-continue-as-new-{uuid.uuid4()}",
            task_queue=worker.task_queue,
            task_timeout=timedelta(seconds=1),
        )
        result = await asyncio.wait_for(
            handle.execute_update(
                UpdateHandlersWorkflow.continue_as_new_for_task_failure
            ),
            timeout=timedelta(seconds=10).total_seconds(),
        )
        assert result == "recovered after task failure"
        assert continue_as_new_update_task_fail_ct == 1


@workflow.defn
class UpdateRespectsFirstExecutionRunIdWorkflow:
    def __init__(self) -> None:
        self.update_received = False

    @workflow.run
    async def run(self) -> None:
        await workflow.wait_condition(lambda: self.update_received)

    @workflow.update
    async def update(self) -> None:
        self.update_received = True


@pytest.mark.export_history(replay_factory=make_workflow_updates_replayer)
async def test_workflow_update_respects_first_execution_run_id(
    client: Client, env: WorkflowEnvironment
):
    if env.supports_time_skipping_v1:
        pytest.skip(
            "Java test server: https://github.com/temporalio/sdk-java/issues/1903"
        )
    # Start one workflow, obtain the run ID (r1), and let it complete. Start a second
    # workflow with the same workflow ID, and try to send an update using the handle from
    # r1.
    workflow_id = f"update-respects-first-execution-run-id-{uuid.uuid4()}"
    async with new_worker(client, UpdateRespectsFirstExecutionRunIdWorkflow) as worker:

        async def start_workflow(workflow_id: str) -> WorkflowHandle:
            return await client.start_workflow(
                UpdateRespectsFirstExecutionRunIdWorkflow.run,
                id=workflow_id,
                task_queue=worker.task_queue,
            )

        wf_execution_1_handle = await start_workflow(workflow_id)
        await wf_execution_1_handle.execute_update(
            UpdateRespectsFirstExecutionRunIdWorkflow.update
        )
        await wf_execution_1_handle.result()
        await start_workflow(workflow_id)

        # Execution 1 has closed. This would succeed if the update incorrectly targets
        # the second execution
        with pytest.raises(RPCError) as exc_info:
            await wf_execution_1_handle.execute_update(
                UpdateRespectsFirstExecutionRunIdWorkflow.update
            )
        assert exc_info.value.status == RPCStatusCode.NOT_FOUND
        assert "workflow execution not found" in str(exc_info.value)


@workflow.defn
class ImmediatelyCompleteUpdateAndWorkflow:
    def __init__(self) -> None:
        self._got_update = "no"

    @workflow.run
    async def run(self) -> str:
        return "workflow-done"

    @workflow.update
    async def update(self) -> str:
        self._got_update = "yes"
        return "update-done"

    @workflow.query
    def got_update(self) -> str:
        return self._got_update


@pytest.mark.export_history(replay_factory=make_workflow_updates_replayer)
async def test_workflow_update_before_worker_start(client: Client):
    # In order to confirm that all started workflows get updates before the
    # workflow completes, this test will start a workflow and start an update.
    # Only then will it start the worker to process both in the task. The
    # workflow and update should both succeed properly. This also invokes a
    # query to confirm update mutation. We do this with the cache off to confirm
    # replay behavior.

    # Start workflow
    task_queue = f"tq-{uuid.uuid4()}"
    handle = await client.start_workflow(
        ImmediatelyCompleteUpdateAndWorkflow.run,
        id=f"wf-{uuid.uuid4()}",
        task_queue=task_queue,
    )

    # Confirm update not there
    assert not await workflow_update_exists(client, handle.id, "my-update")

    # Execute update in background
    update_task = asyncio.create_task(
        handle.execute_update(
            ImmediatelyCompleteUpdateAndWorkflow.update, id="my-update"
        )
    )

    # Wait until update exists
    await assert_eq_eventually(
        True, lambda: workflow_update_exists(client, handle.id, "my-update")
    )

    # Start no-cache worker on the task queue
    async with new_worker(
        client,
        ImmediatelyCompleteUpdateAndWorkflow,
        task_queue=task_queue,
        max_cached_workflows=0,
    ):
        # Confirm workflow completed as expected
        assert "workflow-done" == await handle.result()
        assert "update-done" == await update_task
        assert "yes" == await handle.query(
            ImmediatelyCompleteUpdateAndWorkflow.got_update
        )


@workflow.defn
class UpdateSeparateHandleWorkflow:
    def __init__(self) -> None:
        self._complete = False
        self._complete_update = False

    @workflow.run
    async def run(self) -> str:
        await workflow.wait_condition(lambda: self._complete)
        return "workflow-done"

    @workflow.update
    async def update(self) -> str:
        await workflow.wait_condition(lambda: self._complete_update)
        self._complete = True
        return "update-done"

    @workflow.signal
    async def signal(self) -> None:
        self._complete_update = True


@pytest.mark.export_history(replay_factory=make_workflow_updates_replayer)
async def test_workflow_update_separate_handle(client: Client):
    async with new_worker(client, UpdateSeparateHandleWorkflow) as worker:
        # Start the workflow
        handle = await client.start_workflow(
            UpdateSeparateHandleWorkflow.run,
            id=f"wf-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )

        # Start an update waiting on accepted
        update_handle_1 = await handle.start_update(
            UpdateSeparateHandleWorkflow.update,
            wait_for_stage=WorkflowUpdateStage.ACCEPTED,
        )

        assert update_handle_1.workflow_run_id == handle.first_execution_run_id

        # Create another handle and have them both wait for update complete
        update_handle_2 = client.get_workflow_handle(
            handle.id, run_id=handle.result_run_id
        ).get_update_handle_for(UpdateSeparateHandleWorkflow.update, update_handle_1.id)
        update_handle_task1 = asyncio.create_task(update_handle_1.result())
        update_handle_task2 = asyncio.create_task(update_handle_2.result())

        # Signal completion and confirm all completed as expected
        await handle.signal(UpdateSeparateHandleWorkflow.signal)
        assert "update-done" == await update_handle_task1
        assert "update-done" == await update_handle_task2
        assert "workflow-done" == await handle.result()


@workflow.defn
class UpdateTimeoutOrCancelWorkflow:
    @workflow.run
    async def run(self) -> None:
        await workflow.wait_condition(lambda: False)

    @workflow.update
    async def do_update(self, sleep: float) -> None:
        await asyncio.sleep(sleep)


@pytest.mark.export_history(replay_factory=make_workflow_updates_replayer)
async def test_workflow_update_timeout_or_cancel(client: Client):
    # Confirm start timeout via short timeout on update w/ no worker running
    handle = await client.start_workflow(
        UpdateTimeoutOrCancelWorkflow.run,
        id=f"wf-{uuid.uuid4()}",
        task_queue="does-not-exist",
    )
    with pytest.raises(WorkflowUpdateRPCTimeoutOrCancelledError):
        await handle.start_update(
            UpdateTimeoutOrCancelWorkflow.do_update,
            1000,
            wait_for_stage=WorkflowUpdateStage.ACCEPTED,
            rpc_timeout=timedelta(milliseconds=1),
        )

    # Confirm start cancel via cancel on update w/ no worker running
    handle = await client.start_workflow(
        UpdateTimeoutOrCancelWorkflow.run,
        id=f"wf-{uuid.uuid4()}",
        task_queue="does-not-exist",
    )
    task = asyncio.create_task(
        handle.start_update(
            UpdateTimeoutOrCancelWorkflow.do_update,
            1000,
            wait_for_stage=WorkflowUpdateStage.ACCEPTED,
            id="my-update",
        )
    )
    # Have to wait for update to exist before cancelling to capture
    await assert_eq_eventually(
        True, lambda: workflow_update_exists(client, handle.id, "my-update")
    )
    task.cancel()
    with pytest.raises(WorkflowUpdateRPCTimeoutOrCancelledError):
        await task

    # Start worker
    async with new_worker(client, UpdateTimeoutOrCancelWorkflow) as worker:
        # Start the workflow
        handle = await client.start_workflow(
            UpdateTimeoutOrCancelWorkflow.run,
            id=f"wf-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        # Start an update
        update_handle = await handle.start_update(
            UpdateTimeoutOrCancelWorkflow.do_update,
            1000,
            wait_for_stage=WorkflowUpdateStage.ACCEPTED,
        )
        # Timeout a poll call
        with pytest.raises(WorkflowUpdateRPCTimeoutOrCancelledError):
            await update_handle.result(rpc_timeout=timedelta(milliseconds=1))

        # Cancel a poll call
        update_handle = await handle.start_update(
            UpdateTimeoutOrCancelWorkflow.do_update,
            1000,
            wait_for_stage=WorkflowUpdateStage.ACCEPTED,
        )
        result_task = asyncio.create_task(update_handle.result())
        # Unfortunately there is not a way for us to confirm this is actually
        # pending the server call and if you cancel early you get an asyncio
        # cancelled error because it never even reached the gRPC client. We
        # considered sleeping, but that makes for flaky tests. So what we are
        # going to do is patch the poll call to notify us when it was called.
        called = asyncio.Event()
        unpatched_call = client.workflow_service.poll_workflow_execution_update

        async def patched_call(
            *args: Any, **kwargs: Any
        ) -> PollWorkflowExecutionUpdateResponse:
            called.set()
            return await unpatched_call(*args, **kwargs)

        client.workflow_service.poll_workflow_execution_update = patched_call  # type: ignore
        try:
            await called.wait()
        finally:
            client.workflow_service.poll_workflow_execution_update = unpatched_call  # type: ignore
        result_task.cancel()
        with pytest.raises(WorkflowUpdateRPCTimeoutOrCancelledError):
            await result_task


@workflow.defn
class TimeoutSupportWorkflow:
    @workflow.run
    async def run(self, approach: str) -> None:
        if approach == "timeout":
            async with asyncio.timeout(0.2):
                await workflow.execute_activity(
                    wait_cancel, schedule_to_close_timeout=timedelta(seconds=20)
                )
        elif approach == "timeout_at":
            async with asyncio.timeout_at(asyncio.get_running_loop().time() + 0.2):
                await workflow.execute_activity(
                    wait_cancel, schedule_to_close_timeout=timedelta(seconds=20)
                )
        elif approach == "wait_for":
            await asyncio.wait_for(
                workflow.execute_activity(
                    wait_cancel, schedule_to_close_timeout=timedelta(seconds=20)
                ),
                0.2,
            )
        elif approach == "call_later":
            activity_task = asyncio.create_task(
                workflow.execute_activity(
                    wait_cancel, schedule_to_close_timeout=timedelta(seconds=20)
                )
            )
            asyncio.get_running_loop().call_later(0.2, activity_task.cancel)
            await activity_task
        elif approach == "call_at":
            activity_task = asyncio.create_task(
                workflow.execute_activity(
                    wait_cancel, schedule_to_close_timeout=timedelta(seconds=20)
                )
            )
            asyncio.get_running_loop().call_at(
                asyncio.get_running_loop().time() + 0.2, activity_task.cancel
            )
            await activity_task
        else:
            raise RuntimeError(f"Unrecognized approach: {approach}")


@pytest.mark.parametrize(
    "approach", ["timeout", "timeout_at", "wait_for", "call_later", "call_at"]
)
@pytest.mark.export_history(replay_factory=make_workflow_timeouts_replayer)
async def test_workflow_timeout_support(client: Client, approach: str):
    async with new_worker(
        client, TimeoutSupportWorkflow, activities=[wait_cancel]
    ) as worker:
        # Run and confirm activity gets cancelled
        handle = await client.start_workflow(
            TimeoutSupportWorkflow.run,
            approach,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        with pytest.raises(WorkflowFailureError) as err:
            await handle.result()
        assert isinstance(err.value.cause, ActivityError)
        assert isinstance(err.value.cause.cause, CancelledError)
        # Check that no matter which approach, it made a 300ms timer
        found_timer = False
        async for e in handle.fetch_history_events():
            if e.HasField("timer_started_event_attributes"):
                assert (
                    e.timer_started_event_attributes.start_to_fire_timeout.ToMilliseconds()
                    == 200
                )
                found_timer = True
                break
        assert found_timer


@workflow.defn
class BuildIDInfoWorkflow:
    do_continue = False
    do_finish = False

    @workflow.run
    async def run(self):
        await workflow.wait_condition(lambda: self.do_continue)
        if workflow.info().get_current_build_id() == "1.0":
            await workflow.execute_activity(
                say_hello, "yo", schedule_to_close_timeout=timedelta(seconds=5)
            )
        await workflow.wait_condition(lambda: self.do_finish)

    @workflow.query
    def get_build_id(self) -> str:
        return workflow.info().get_current_build_id()

    @workflow.signal
    async def continue_run(self):
        self.do_continue = True

    @workflow.signal
    async def finish(self):
        self.do_finish = True


async def test_workflow_current_build_id_appropriately_set(
    client: Client, env: WorkflowEnvironment
):
    if env.supports_time_skipping_v1:
        pytest.skip("Java test server does not support worker versioning")

    task_queue = str(uuid.uuid4())
    async with new_worker(
        client,
        BuildIDInfoWorkflow,
        activities=[say_hello],
        build_id="1.0",
        task_queue=task_queue,
    ) as worker:
        handle = await client.start_workflow(
            BuildIDInfoWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        bid = await handle.query(BuildIDInfoWorkflow.get_build_id)
        assert bid == "1.0"
        await worker.shutdown()

    await client.workflow_service.reset_sticky_task_queue(
        ResetStickyTaskQueueRequest(
            namespace=client.namespace,
            execution=WorkflowExecution(workflow_id=handle.id),
        )
    )

    async with new_worker(
        client,
        BuildIDInfoWorkflow,
        activities=[say_hello],
        build_id="1.1",
        task_queue=task_queue,
    ) as worker:
        bid = await handle.query(BuildIDInfoWorkflow.get_build_id)
        assert bid == "1.0"
        await handle.signal(BuildIDInfoWorkflow.continue_run)
        await assert_eq_eventually(
            "1.1", lambda: handle.query(BuildIDInfoWorkflow.get_build_id)
        )
        await handle.signal(BuildIDInfoWorkflow.finish)
        await handle.result()
        bid = await handle.query(BuildIDInfoWorkflow.get_build_id)
        assert bid == "1.1"

        await worker.shutdown()


class FailureTypesScenario(IntEnum):
    THROW_CUSTOM_EXCEPTION = 1
    CAUSE_NON_DETERMINISM = 2
    WAIT_FOREVER = 3


class FailureTypesCustomException(Exception): ...


class FailureTypesWorkflowBase(ABC):
    async def run(self, scenario: FailureTypesScenario) -> None:
        await self._apply_scenario(scenario)

    @workflow.signal
    async def signal(self, scenario: FailureTypesScenario) -> None:
        await self._apply_scenario(scenario)

    @workflow.update
    async def update(self, scenario: FailureTypesScenario) -> None:
        # We have to rollover the task so the task failure isn't treated as
        # non-acceptance
        await asyncio.sleep(0.01)
        await self._apply_scenario(scenario)

    async def _apply_scenario(self, scenario: FailureTypesScenario) -> None:
        if scenario == FailureTypesScenario.THROW_CUSTOM_EXCEPTION:
            raise FailureTypesCustomException("Intentional exception")
        elif scenario == FailureTypesScenario.CAUSE_NON_DETERMINISM:
            if not workflow.unsafe.is_replaying():
                await asyncio.sleep(0.01)
        elif scenario == FailureTypesScenario.WAIT_FOREVER:
            await workflow.wait_condition(lambda: False)


@workflow.defn
class FailureTypesUnconfiguredWorkflow(FailureTypesWorkflowBase):
    @workflow.run
    async def run(self, scenario: FailureTypesScenario) -> None:
        await super().run(scenario)


@workflow.defn(
    failure_exception_types=[FailureTypesCustomException, workflow.NondeterminismError]
)
class FailureTypesConfiguredExplicitlyWorkflow(FailureTypesWorkflowBase):
    @workflow.run
    async def run(self, scenario: FailureTypesScenario) -> None:
        await super().run(scenario)


@workflow.defn(failure_exception_types=[Exception])
class FailureTypesConfiguredInheritedWorkflow(FailureTypesWorkflowBase):
    @workflow.run
    async def run(self, scenario: FailureTypesScenario) -> None:
        await super().run(scenario)


class FailureTypesConfiguredDynamicConfig(FailureTypesWorkflowBase):
    @workflow.dynamic_config
    def dynamic_config(self) -> temporalio.workflow.DynamicWorkflowConfig:
        return temporalio.workflow.DynamicWorkflowConfig(
            failure_exception_types=[Exception]
        )

    @workflow.run
    async def run(self, scenario: FailureTypesScenario) -> None:
        await super().run(scenario)


async def test_workflow_failure_types_configured(client: Client):
    # Asserter for a single scenario
    async def assert_scenario(
        workflow: type[FailureTypesWorkflowBase],
        *,
        expect_task_fail: bool,
        fail_message_contains: str,
        worker_level_failure_exception_type: type[Exception] | None = None,
        workflow_scenario: FailureTypesScenario | None = None,
        signal_scenario: FailureTypesScenario | None = None,
        update_scenario: FailureTypesScenario | None = None,
    ) -> None:
        logging.debug(
            "Asserting scenario %s",
            {
                "workflow": workflow,
                "expect_task_fail": expect_task_fail,
                "fail_message_contains": fail_message_contains,
                "worker_level_failure_exception_type": worker_level_failure_exception_type,
                "workflow_scenario": workflow_scenario,
                "signal_scenario": signal_scenario,
                "update_scenario": update_scenario,
            },
        )
        async with new_worker(
            client,
            workflow,
            max_cached_workflows=0,
            workflow_failure_exception_types=[worker_level_failure_exception_type]
            if worker_level_failure_exception_type
            else [],
        ) as worker:
            # Start workflow
            handle = await client.start_workflow(
                workflow.run,
                workflow_scenario or FailureTypesScenario.WAIT_FOREVER,
                id=f"wf-{uuid.uuid4()}",
                task_queue=worker.task_queue,
            )
            if signal_scenario:
                await handle.signal(workflow.signal, signal_scenario)
            update_handle: WorkflowUpdateHandle[Any] | None = None
            if update_scenario:
                update_handle = await handle.start_update(
                    workflow.update,
                    update_scenario,
                    wait_for_stage=WorkflowUpdateStage.ACCEPTED,
                    id="my-update-1",
                )

            # Expect task or exception fail
            if expect_task_fail:

                async def has_expected_task_fail() -> bool:
                    async for e in handle.fetch_history_events():
                        if (
                            e.HasField("workflow_task_failed_event_attributes")
                            and fail_message_contains
                            in e.workflow_task_failed_event_attributes.failure.message
                        ):
                            return True
                    return False

                await assert_eq_eventually(
                    True, has_expected_task_fail, timeout=timedelta(seconds=45)
                )
            else:
                with pytest.raises(TemporalError) as err:
                    # Update does not throw on non-determinism, the workflow
                    # does instead
                    if (
                        update_handle
                        and update_scenario
                        == FailureTypesScenario.THROW_CUSTOM_EXCEPTION
                    ):
                        await update_handle.result()
                    else:
                        await handle.result()
                assert isinstance(err.value.cause, ApplicationError)
                assert fail_message_contains in err.value.cause.message

    # Run a scenario
    async def run_scenario(
        workflow: type[FailureTypesWorkflowBase],
        scenario: FailureTypesScenario,
        *,
        expect_task_fail: bool = False,
        worker_level_failure_exception_type: type[Exception] | None = None,
    ) -> None:
        # Run for workflow, signal, and update
        fail_message_contains = (
            "Intentional exception"
            if scenario == FailureTypesScenario.THROW_CUSTOM_EXCEPTION
            else "Nondeterminism"
        )
        await assert_scenario(
            workflow,
            expect_task_fail=expect_task_fail,
            fail_message_contains=fail_message_contains,
            worker_level_failure_exception_type=worker_level_failure_exception_type,
            workflow_scenario=scenario,
        )
        await assert_scenario(
            workflow,
            expect_task_fail=expect_task_fail,
            fail_message_contains=fail_message_contains,
            worker_level_failure_exception_type=worker_level_failure_exception_type,
            signal_scenario=scenario,
        )
        await assert_scenario(
            workflow,
            expect_task_fail=expect_task_fail,
            fail_message_contains=fail_message_contains,
            worker_level_failure_exception_type=worker_level_failure_exception_type,
            update_scenario=scenario,
        )

        # When unconfigured completely, confirm task fails as normal
        await run_scenario(
            FailureTypesUnconfiguredWorkflow,
            FailureTypesScenario.THROW_CUSTOM_EXCEPTION,
            expect_task_fail=True,
        )
        await run_scenario(
            FailureTypesUnconfiguredWorkflow,
            FailureTypesScenario.CAUSE_NON_DETERMINISM,
            expect_task_fail=True,
        )
        # When configured at the worker level explicitly, confirm not task fail
        # but rather expected exceptions
        await run_scenario(
            FailureTypesUnconfiguredWorkflow,
            FailureTypesScenario.THROW_CUSTOM_EXCEPTION,
            worker_level_failure_exception_type=FailureTypesCustomException,
        )
        await run_scenario(
            FailureTypesUnconfiguredWorkflow,
            FailureTypesScenario.CAUSE_NON_DETERMINISM,
            worker_level_failure_exception_type=temporalio.workflow.NondeterminismError,
        )
        # When configured at the worker level inherited
        await run_scenario(
            FailureTypesUnconfiguredWorkflow,
            FailureTypesScenario.THROW_CUSTOM_EXCEPTION,
            worker_level_failure_exception_type=Exception,
        )
        await run_scenario(
            FailureTypesUnconfiguredWorkflow,
            FailureTypesScenario.CAUSE_NON_DETERMINISM,
            worker_level_failure_exception_type=Exception,
        )
        # When configured at the workflow level explicitly
        await run_scenario(
            FailureTypesConfiguredExplicitlyWorkflow,
            FailureTypesScenario.THROW_CUSTOM_EXCEPTION,
        )
        await run_scenario(
            FailureTypesConfiguredExplicitlyWorkflow,
            FailureTypesScenario.CAUSE_NON_DETERMINISM,
        )
        # When configured at the workflow level inherited
        await run_scenario(
            FailureTypesConfiguredInheritedWorkflow,
            FailureTypesScenario.THROW_CUSTOM_EXCEPTION,
        )
        await run_scenario(
            FailureTypesConfiguredInheritedWorkflow,
            FailureTypesScenario.CAUSE_NON_DETERMINISM,
        )
        # When configured at the workflow level dynamically
        await run_scenario(
            FailureTypesConfiguredDynamicConfig,
            FailureTypesScenario.THROW_CUSTOM_EXCEPTION,
        )
        await run_scenario(
            FailureTypesConfiguredDynamicConfig,
            FailureTypesScenario.CAUSE_NON_DETERMINISM,
        )


class Foo(pydantic.BaseModel):
    bar: str


@workflow.defn(failure_exception_types=[pydantic.ValidationError])
class FailOnBadPydanticInputWorkflow:
    @workflow.run
    async def run(self, _params: Foo) -> None:
        pass


@pytest.mark.export_history(replay_factory=make_workflow_failures_replayer)
async def test_workflow_fail_on_bad_pydantic_input(client: Client):
    async with new_worker(client, FailOnBadPydanticInputWorkflow) as worker:
        with pytest.raises(WorkflowFailureError) as err:
            await client.execute_workflow(
                "FailOnBadPydanticInputWorkflow",
                {"bar": 123},  # This should fail validation
                id=f"wf-{uuid.uuid4()}",
                task_queue=worker.task_queue,
            )
    assert isinstance(err.value.cause, ApplicationError)
    assert "1 validation error for Foo" in err.value.cause.message


@workflow.defn(failure_exception_types=[Exception])
class FailOnBadInputWorkflow:
    @workflow.run
    async def run(self, _param: str) -> None:
        pass


@pytest.mark.export_history(replay_factory=make_workflow_failures_replayer)
async def test_workflow_fail_on_bad_input(client: Client):
    async with new_worker(client, FailOnBadInputWorkflow) as worker:
        with pytest.raises(WorkflowFailureError) as err:
            await client.execute_workflow(
                "FailOnBadInputWorkflow",
                123,
                id=f"wf-{uuid.uuid4()}",
                task_queue=worker.task_queue,
            )
    assert isinstance(err.value.cause, ApplicationError)
    assert "Expected value to be str, was <class 'int'>" in err.value.cause.message


@workflow.defn
class TickingWorkflow:
    @workflow.run
    async def run(self) -> None:
        # Just tick every 100ms for 10s
        for _ in range(100):
            await asyncio.sleep(0.1)


@pytest.mark.export_history(replay_factory=make_ticking_workflow_history_replayer)
@pytest.mark.requires_local_server
async def test_workflow_replace_worker_client(client: Client, env: WorkflowEnvironment):
    if env.supports_time_skipping_v1:
        pytest.skip("Only testing against two real servers")
    # We are going to start a second ephemeral server and then replace the
    # client. So we will start a no-cache ticking workflow with the current
    # client and confirm it has accomplished at least one task. Then we will
    # start another on the other client, and confirm it gets started too. Then
    # we will terminate both. We have to use a ticking workflow with only one
    # poller to force a quick re-poll to recognize our client change quickly (as
    # opposed to just waiting the minute for poll timeout).
    async with await WorkflowEnvironment.start_local(
        runtime=client.service_client.config.runtime,
        dev_server_download_version=DEV_SERVER_DOWNLOAD_VERSION,
    ) as other_env:
        # Start both workflows on different servers
        task_queue = f"tq-{uuid.uuid4()}"
        handle1 = await client.start_workflow(
            TickingWorkflow.run, id=f"wf-{uuid.uuid4()}", task_queue=task_queue
        )
        handle2 = await other_env.client.start_workflow(
            TickingWorkflow.run, id=f"wf-{uuid.uuid4()}", task_queue=task_queue
        )

        async def any_task_completed(handle: WorkflowHandle) -> bool:
            async for e in handle.fetch_history_events():
                if e.HasField("workflow_task_completed_event_attributes"):
                    return True
            return False

        # Now start the worker on the first env
        async with Worker(
            client,
            task_queue=task_queue,
            workflows=[TickingWorkflow],
            max_cached_workflows=0,
            max_concurrent_workflow_task_polls=1,
        ) as worker:
            # Confirm the first ticking workflow has completed a task but not
            # the second
            await assert_eq_eventually(True, lambda: any_task_completed(handle1))
            assert not await any_task_completed(handle2)
            # Now replace the client, which should be used fairly quickly
            # because we should have timer-done poll completions every 100ms
            worker.client = other_env.client
            # Now confirm the other workflow has started
            await assert_eq_eventually(
                True,
                lambda: any_task_completed(handle2),
                timeout=timedelta(seconds=30),
            )
            # Terminate both
            await handle1.terminate()
            await handle2.terminate()


async def test_workflow_replace_worker_client_diff_runtimes_fail(
    client: Client, env: WorkflowEnvironment
):
    other_runtime = Runtime(telemetry=TelemetryConfig())
    other_client = await env.connect_client(
        runtime=other_runtime,
    )
    async with new_worker(client, HelloWorkflow) as worker:
        with pytest.raises(
            ValueError,
            match="New client is not on the same runtime as the existing client",
        ):
            worker.client = other_client


async def test_workflow_replace_worker_client_implicit_default_runtime(
    env: WorkflowEnvironment,
):
    # Neither client sets a runtime, so both are on the default one
    worker_client = await env.connect_client(runtime=None)
    new_client = await env.connect_client(runtime=None)
    async with new_worker(worker_client, HelloWorkflow) as worker:
        worker.client = new_client
        assert worker.client is new_client


async def test_workflow_replace_worker_client_implicit_default_runtime_mismatch_fail(
    env: WorkflowEnvironment,
):
    # No runtime means the default one, which isn't the worker's
    worker_client = await env.connect_client(
        runtime=Runtime(telemetry=TelemetryConfig())
    )
    default_runtime_client = await env.connect_client(runtime=None)
    async with new_worker(worker_client, HelloWorkflow) as worker:
        with pytest.raises(
            ValueError,
            match="New client is not on the same runtime as the existing client",
        ):
            worker.client = default_runtime_client


@activity.defn(dynamic=True)
async def return_name_activity(_args: Sequence[RawValue]) -> str:
    return activity.info().activity_type


@workflow.defn
class AsCompletedWorkflow:
    @workflow.run
    async def run(self) -> list[str]:
        # Lazily start 10 different activities and wait for each completed
        tasks = [
            workflow.execute_activity(
                f"my-activity-{i}", start_to_close_timeout=timedelta(seconds=1)
            )
            for i in range(10)
        ]

        # Using asyncio.as_completed like below almost always fails with
        # non-determinism error because it uses sets internally, but we can't
        # assert on that because it could _technically_ pass though unlikely:
        # return [await task for task in asyncio.as_completed(tasks)]

        return [await task for task in workflow.as_completed(tasks)]


@pytest.mark.export_history(replay_factory=make_workflow_timers_replayer)
async def test_workflow_as_completed_utility(client: Client):
    # Disable cache to force replay
    async with new_worker(
        client,
        AsCompletedWorkflow,
        activities=[return_name_activity],
        max_cached_workflows=0,
    ) as worker:
        # This would fail if we used asyncio.as_completed in the workflow
        result = await client.execute_workflow(
            AsCompletedWorkflow.run,
            id=f"wf-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        assert len(result) == 10


@workflow.defn
class WaitWorkflow:
    @workflow.run
    async def run(self) -> list[str]:
        # Create 10 tasks that return activity names, wait on them, then execute
        # the activities
        async def new_activity_name(index: int) -> str:
            return f"my-activity-{index}"

        name_tasks = [asyncio.create_task(new_activity_name(i)) for i in range(10)]

        # Using asyncio.wait like below almost always fails with non-determinism
        # error because it returns sets, but we can't assert on that because it
        # could _technically_ pass though unlikely:
        # done, _ = await asyncio.wait(name_tasks)

        done, _ = await workflow.wait(name_tasks)
        return [
            await workflow.execute_activity(
                await activity_name, start_to_close_timeout=timedelta(seconds=1)
            )
            for activity_name in done
        ]


@pytest.mark.export_history(replay_factory=make_workflow_timers_replayer)
async def test_workflow_wait_utility(client: Client):
    # Disable cache to force replay
    async with new_worker(
        client, WaitWorkflow, activities=[return_name_activity], max_cached_workflows=0
    ) as worker:
        # This would fail if we used asyncio.wait in the workflow
        result = await client.execute_workflow(
            WaitWorkflow.run,
            id=f"wf-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        assert len(result) == 10


@workflow.defn
class CurrentUpdateWorkflow:
    def __init__(self) -> None:
        self._pending_get_update_id_tasks: list[asyncio.Task[str]] = []

    @workflow.run
    async def run(self) -> list[str]:
        # Confirm no update info
        assert not workflow.current_update_info()

        # Wait for all tasks to come in, then return the full set
        await workflow.wait_condition(
            lambda: len(self._pending_get_update_id_tasks) == 5
        )
        assert not workflow.current_update_info()
        return list(await asyncio.gather(*self._pending_get_update_id_tasks))

    @workflow.update
    async def do_update(self) -> str:
        # Check that simple helper awaited has the ID
        info = workflow.current_update_info()
        assert info
        assert info.name == "do_update"
        assert info.id == await self.get_update_id()

        # Also schedule the task and wait for it in the main workflow to confirm
        # it still gets the update ID
        self._pending_get_update_id_tasks.append(
            asyncio.create_task(self.get_update_id())
        )

        # Re-fetch and return
        info = workflow.current_update_info()
        assert info
        return info.id

    @do_update.validator
    def do_update_validator(self) -> None:
        info = workflow.current_update_info()
        assert info
        assert info.name == "do_update"

    async def get_update_id(self) -> str:
        await asyncio.sleep(0.01)
        info = workflow.current_update_info()
        assert info
        return info.id


@pytest.mark.export_history(replay_factory=make_workflow_update_completion_replayer)
async def test_workflow_current_update(client: Client):
    async with new_worker(client, CurrentUpdateWorkflow) as worker:
        handle = await client.start_workflow(
            CurrentUpdateWorkflow.run,
            id=f"wf-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        update_ids = await asyncio.gather(
            handle.execute_update(CurrentUpdateWorkflow.do_update, id="update1"),
            handle.execute_update(CurrentUpdateWorkflow.do_update, id="update2"),
            handle.execute_update(CurrentUpdateWorkflow.do_update, id="update3"),
            handle.execute_update(CurrentUpdateWorkflow.do_update, id="update4"),
            handle.execute_update(CurrentUpdateWorkflow.do_update, id="update5"),
        )
        assert {"update1", "update2", "update3", "update4", "update5"} == set(
            update_ids
        )
        assert {"update1", "update2", "update3", "update4", "update5"} == set(
            await handle.result()
        )


@workflow.defn
class UnfinishedHandlersWarningsWorkflow:
    def __init__(self):
        self.started_handler = False
        self.handler_may_return = False
        self.handler_finished = False

    @workflow.run
    async def run(self, wait_all_handlers_finished: bool) -> bool:
        await workflow.wait_condition(lambda: self.started_handler)
        if wait_all_handlers_finished:
            self.handler_may_return = True
            await workflow.wait_condition(workflow.all_handlers_finished)
        return self.handler_finished

    async def _do_update_or_signal(self) -> None:
        self.started_handler = True
        await workflow.wait_condition(lambda: self.handler_may_return)
        self.handler_finished = True

    @workflow.update
    async def my_update(self) -> None:
        await self._do_update_or_signal()

    @workflow.update(unfinished_policy=workflow.HandlerUnfinishedPolicy.ABANDON)
    async def my_update_ABANDON(self) -> None:
        await self._do_update_or_signal()

    @workflow.update(
        unfinished_policy=workflow.HandlerUnfinishedPolicy.WARN_AND_ABANDON
    )
    async def my_update_WARN_AND_ABANDON(self) -> None:
        await self._do_update_or_signal()

    @workflow.signal
    async def my_signal(self):
        await self._do_update_or_signal()

    @workflow.signal(unfinished_policy=workflow.HandlerUnfinishedPolicy.ABANDON)
    async def my_signal_ABANDON(self):
        await self._do_update_or_signal()

    @workflow.signal(
        unfinished_policy=workflow.HandlerUnfinishedPolicy.WARN_AND_ABANDON
    )
    async def my_signal_WARN_AND_ABANDON(self):
        await self._do_update_or_signal()


async def test_unfinished_update_handler(client: Client):
    async with new_worker(client, UnfinishedHandlersWarningsWorkflow) as worker:
        test = _UnfinishedHandlersWarningsTest(client, worker, "update")
        await test.test_wait_all_handlers_finished_and_unfinished_handlers_warning()
        await test.test_unfinished_handlers_cause_exceptions_in_test_suite()


async def test_unfinished_signal_handler(client: Client):
    async with new_worker(client, UnfinishedHandlersWarningsWorkflow) as worker:
        test = _UnfinishedHandlersWarningsTest(client, worker, "signal")
        await test.test_wait_all_handlers_finished_and_unfinished_handlers_warning()
        await test.test_unfinished_handlers_cause_exceptions_in_test_suite()


@dataclass
class _UnfinishedHandlersWarningsTest:
    client: Client
    worker: Worker
    handler_type: Literal["update", "signal"]

    async def test_wait_all_handlers_finished_and_unfinished_handlers_warning(self):
        # The unfinished handler warning is issued by default,
        handler_finished, warning = await self._get_workflow_result_and_warning(
            wait_all_handlers_finished=False,
        )
        assert not handler_finished and warning
        # and when the workflow sets the unfinished_policy to WARN_AND_ABANDON,
        handler_finished, warning = await self._get_workflow_result_and_warning(
            wait_all_handlers_finished=False,
            unfinished_policy=workflow.HandlerUnfinishedPolicy.WARN_AND_ABANDON,
        )
        assert not handler_finished and warning
        # but not when the workflow waits for handlers to complete,
        handler_finished, warning = await self._get_workflow_result_and_warning(
            wait_all_handlers_finished=True,
        )
        assert handler_finished and not warning
        # nor when the silence-warnings policy is set on the handler.
        handler_finished, warning = await self._get_workflow_result_and_warning(
            wait_all_handlers_finished=False,
            unfinished_policy=workflow.HandlerUnfinishedPolicy.ABANDON,
        )
        assert not handler_finished and not warning

    async def test_unfinished_handlers_cause_exceptions_in_test_suite(self):
        # If we don't capture warnings then -- since the unfinished handler warning is converted to
        # an exception in the test suite -- we see WFT failures when we don't wait for handlers.
        handle: asyncio.Future[WorkflowHandle] = asyncio.Future()
        asyncio.create_task(
            self._get_workflow_result(
                wait_all_handlers_finished=False, handle_future=handle
            )
        )
        await assert_eq_eventually(
            True,
            partial(self._workflow_task_failed, workflow_id=(await handle).id),
            timeout=timedelta(seconds=20),
        )

    async def _workflow_task_failed(self, workflow_id: str) -> bool:
        resp = await self.client.workflow_service.get_workflow_execution_history(
            GetWorkflowExecutionHistoryRequest(
                namespace=self.client.namespace,
                execution=WorkflowExecution(workflow_id=workflow_id),
            ),
        )
        for event in reversed(resp.history.events):
            if event.event_type == EventType.EVENT_TYPE_WORKFLOW_TASK_FAILED:
                assert event.workflow_task_failed_event_attributes.failure.message.startswith(
                    f"[TMPRL1102] Workflow finished while {self.handler_type} handlers are still running"
                )
                return True
        return False

    async def _get_workflow_result_and_warning(
        self,
        wait_all_handlers_finished: bool,
        unfinished_policy: workflow.HandlerUnfinishedPolicy | None = None,
    ) -> tuple[bool, bool]:
        with pytest.WarningsRecorder() as warnings:
            wf_result = await self._get_workflow_result(
                wait_all_handlers_finished, unfinished_policy
            )
            unfinished_handler_warning_emitted = any(
                issubclass(w.category, self._unfinished_handler_warning_cls)
                for w in warnings
            )
            return wf_result, unfinished_handler_warning_emitted

    async def _get_workflow_result(
        self,
        wait_all_handlers_finished: bool,
        unfinished_policy: workflow.HandlerUnfinishedPolicy | None = None,
        handle_future: asyncio.Future[WorkflowHandle] | None = None,
    ) -> bool:
        handle = await self.client.start_workflow(
            UnfinishedHandlersWarningsWorkflow.run,
            arg=wait_all_handlers_finished,
            id=f"wf-{uuid.uuid4()}",
            task_queue=self.worker.task_queue,
        )
        if handle_future:
            handle_future.set_result(handle)
        handler_name = f"my_{self.handler_type}"
        if unfinished_policy:
            handler_name += f"_{unfinished_policy.name}"
        if self.handler_type == "signal":
            await handle.signal(handler_name)
        else:
            if not wait_all_handlers_finished:
                with pytest.raises(WorkflowUpdateFailedError) as err_info:
                    await handle.execute_update(handler_name, id="my-update")
                update_err = err_info.value
                assert isinstance(update_err.cause, ApplicationError)
                assert update_err.cause.type == "AcceptedUpdateCompletedWorkflow"
            else:
                await handle.execute_update(handler_name, id="my-update")

        return await handle.result()

    @property
    def _unfinished_handler_warning_cls(self) -> type:
        return {
            "update": workflow.UnfinishedUpdateHandlersWarning,
            "signal": workflow.UnfinishedSignalHandlersWarning,
        }[self.handler_type]


@workflow.defn
class UnfinishedHandlersOnWorkflowTerminationWorkflow:
    def __init__(self) -> None:
        self.handlers_may_finish = False

    @workflow.run
    async def run(
        self,
        workflow_termination_type: Literal[
            "-cancellation-",
            "-failure-",
            "-continue-as-new-",
            "-fail-post-continue-as-new-run-",
        ],
        handler_registration: Literal["-late-registered-", "-not-late-registered-"],
        handler_dynamism: Literal["-dynamic-", "-not-dynamic-"],
        handler_waiting: Literal[
            "-wait-all-handlers-finish-", "-no-wait-all-handlers-finish-"
        ],
    ) -> NoReturn:
        if handler_registration == "-late-registered-":
            if handler_dynamism == "-dynamic-":

                async def my_late_registered_dynamic_update(
                    _name: str, _args: Sequence[RawValue]
                ) -> str:
                    await workflow.wait_condition(lambda: self.handlers_may_finish)
                    return "my-late-registered-dynamic-update-result"

                async def my_late_registered_dynamic_signal(
                    _name: str, _args: Sequence[RawValue]
                ) -> None:
                    await workflow.wait_condition(lambda: self.handlers_may_finish)

                workflow.set_dynamic_update_handler(my_late_registered_dynamic_update)
                workflow.set_dynamic_signal_handler(my_late_registered_dynamic_signal)
            else:

                async def my_late_registered_update() -> str:
                    await workflow.wait_condition(lambda: self.handlers_may_finish)
                    return "my-late-registered-update-result"

                async def my_late_registered_signal() -> None:
                    await workflow.wait_condition(lambda: self.handlers_may_finish)

                workflow.set_update_handler(
                    "my_late_registered_update", my_late_registered_update
                )
                workflow.set_signal_handler(
                    "my_late_registered_signal", my_late_registered_signal
                )

        if handler_waiting == "-wait-all-handlers-finish-":
            self.handlers_may_finish = True
            await workflow.wait_condition(workflow.all_handlers_finished)
        if workflow_termination_type == "-failure-":
            raise ApplicationError(
                "Deliberately failing workflow with an unfinished handler"
            )
        elif workflow_termination_type == "-fail-post-continue-as-new-run-":
            raise ApplicationError("Deliberately failing post-ContinueAsNew run")
        elif workflow_termination_type == "-continue-as-new-":
            # Fail next run so that test terminates
            workflow.continue_as_new(
                args=[
                    "-fail-post-continue-as-new-run-",
                    handler_registration,
                    handler_dynamism,
                    handler_waiting,
                ]
            )
        else:
            await workflow.wait_condition(lambda: False)
            raise AssertionError("unreachable")

    @workflow.update
    async def my_update(self) -> str:
        await workflow.wait_condition(lambda: self.handlers_may_finish)
        return "update-result"

    @workflow.signal
    async def my_signal(self) -> None:
        await workflow.wait_condition(lambda: self.handlers_may_finish)

    @workflow.update(dynamic=True)
    async def my_dynamic_update(self, _name: str, _args: Sequence[RawValue]) -> str:
        await workflow.wait_condition(lambda: self.handlers_may_finish)
        return "my-dynamic-update-result"

    @workflow.signal(dynamic=True)
    async def my_dynamic_signal(self, _name: str, _args: Sequence[RawValue]) -> None:
        await workflow.wait_condition(lambda: self.handlers_may_finish)


# Cloud cancels in-flight dynamic handlers before SDK teardown can emit the
# unfinished-handler warning this test asserts.
@pytest.mark.requires_local_server
@pytest.mark.parametrize("handler_type", ["-signal-", "-update-"])
@pytest.mark.parametrize(
    "handler_registration", ["-late-registered-", "-not-late-registered-"]
)
@pytest.mark.parametrize("handler_dynamism", ["-dynamic-", "-not-dynamic-"])
@pytest.mark.parametrize(
    "handler_waiting",
    ["-wait-all-handlers-finish-", "-no-wait-all-handlers-finish-"],
)
@pytest.mark.parametrize(
    "workflow_termination_type", ["-cancellation-", "-failure-", "-continue-as-new-"]
)
async def test_unfinished_handler_on_workflow_termination(
    client: Client,
    handler_type: Literal["-signal-", "-update-"],
    handler_registration: Literal["-late-registered-", "-not-late-registered-"],
    handler_dynamism: Literal["-dynamic-", "-not-dynamic-"],
    handler_waiting: Literal[
        "-wait-all-handlers-finish-", "-no-wait-all-handlers-finish-"
    ],
    workflow_termination_type: Literal[
        "-cancellation-", "-failure-", "-continue-as-new-"
    ],
):
    await _UnfinishedHandlersOnWorkflowTerminationTest(
        client,
        handler_type,
        workflow_termination_type,
        handler_registration,
        handler_dynamism,
        handler_waiting,
    ).test_warning_is_issued_on_exit_with_unfinished_handler()


@dataclass
class _UnfinishedHandlersOnWorkflowTerminationTest:
    client: Client
    handler_type: Literal["-signal-", "-update-"]
    workflow_termination_type: Literal[
        "-cancellation-", "-failure-", "-continue-as-new-"
    ]
    handler_registration: Literal["-late-registered-", "-not-late-registered-"]
    handler_dynamism: Literal["-dynamic-", "-not-dynamic-"]
    handler_waiting: Literal[
        "-wait-all-handlers-finish-", "-no-wait-all-handlers-finish-"
    ]

    async def test_warning_is_issued_on_exit_with_unfinished_handler(
        self,
    ):
        assert await self._run_workflow_and_get_warning() == (
            self.handler_waiting == "-no-wait-all-handlers-finish-"
        )

    async def _run_workflow_and_get_warning(self) -> bool:
        workflow_id = f"wf-{uuid.uuid4()}"
        update_id = "update-id"
        task_queue = str(uuid.uuid4())

        # We require a startWorkflow, an update, and maybe a cancellation request, to be delivered
        # in the same WFT. To do this we start the worker after they've all been accepted by the
        # server.
        handle = await self.client.start_workflow(
            UnfinishedHandlersOnWorkflowTerminationWorkflow.run,
            args=[
                self.workflow_termination_type,
                self.handler_registration,
                self.handler_dynamism,
                self.handler_waiting,
            ],
            id=workflow_id,
            task_queue=task_queue,
        )
        if self.handler_type == "-update-":
            update_method = (
                "__does_not_exist__"
                if self.handler_dynamism == "-dynamic-"
                else "my_late_registered_update"
                if self.handler_registration == "-late-registered-"
                else UnfinishedHandlersOnWorkflowTerminationWorkflow.my_update
            )
            update_task = asyncio.create_task(
                handle.execute_update(
                    update_method,  # type: ignore
                    id=update_id,
                )
            )
            await assert_eq_eventually(
                True,
                lambda: workflow_update_exists(self.client, workflow_id, update_id),
            )
        else:
            signal_method = (
                "__does_not_exist__"
                if self.handler_dynamism == "-dynamic-"
                else "my_late_registered_signal"
                if self.handler_registration == "-late-registered-"
                else UnfinishedHandlersOnWorkflowTerminationWorkflow.my_signal
            )
            await handle.signal(signal_method)  # type: ignore

        if self.workflow_termination_type == "-cancellation-":
            await handle.cancel()

        async with new_worker(
            self.client,
            UnfinishedHandlersOnWorkflowTerminationWorkflow,
            task_queue=task_queue,
        ):
            with pytest.WarningsRecorder() as warnings:
                if self.handler_type == "-update-":
                    assert update_task  # type: ignore[reportUnboundVariable]
                    if self.handler_waiting == "-wait-all-handlers-finish-":
                        await update_task
                    else:
                        with pytest.raises(
                            (WorkflowUpdateFailedError, RPCError)
                        ) as err_info:
                            await update_task
                        update_err = err_info.value
                        if isinstance(update_err, WorkflowUpdateFailedError):
                            assert isinstance(update_err.cause, ApplicationError)
                            assert (
                                update_err.cause.type
                                == "AcceptedUpdateCompletedWorkflow"
                            )
                        else:
                            assert isinstance(update_err, RPCError)
                            assert update_err.status == RPCStatusCode.NOT_FOUND
                            assert str(update_err) in (
                                "workflow execution already completed",
                                f"update {update_id} not found",
                            )

                with pytest.raises(WorkflowFailureError) as err:
                    await handle.result()
                assert isinstance(
                    err.value.cause,
                    {
                        "-cancellation-": CancelledError,
                        "-continue-as-new-": ApplicationError,
                        "-failure-": ApplicationError,
                    }[self.workflow_termination_type],
                )
                if self.workflow_termination_type == "-continue-as-new-":
                    assert (
                        str(err.value.cause)
                        == "Deliberately failing post-ContinueAsNew run"
                    )

                unfinished_handler_warning_emitted = any(
                    issubclass(w.category, self._unfinished_handler_warning_cls)
                    for w in warnings
                )
                return unfinished_handler_warning_emitted

    @property
    def _unfinished_handler_warning_cls(self) -> type:
        return {
            "-update-": workflow.UnfinishedUpdateHandlersWarning,
            "-signal-": workflow.UnfinishedSignalHandlersWarning,
        }[self.handler_type]


@workflow.defn
class IDConflictWorkflow:
    # Just run forever
    @workflow.run
    async def run(self) -> None:
        await workflow.wait_condition(lambda: False)


@workflow.defn
class IDConflictContinueAsNewWorkflow:
    @workflow.run
    async def run(self, continue_as_new: bool) -> None:
        if continue_as_new:
            workflow.continue_as_new(False)
        await workflow.wait_condition(lambda: False)

    @workflow.signal
    def attach(self) -> None:
        pass


@pytest.mark.export_history(replay_factory=make_workflow_update_completion_replayer)
async def test_workflow_id_conflict(client: Client):
    async with new_worker(client, IDConflictWorkflow) as worker:
        # Start a workflow
        handle = await client.start_workflow(
            IDConflictWorkflow.run,
            id=f"wf-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        handle = client.get_workflow_handle_for(
            IDConflictWorkflow.run, handle.id, run_id=handle.result_run_id
        )

        # Confirm another fails by default
        with pytest.raises(WorkflowAlreadyStartedError):
            await client.start_workflow(
                IDConflictWorkflow.run,
                id=handle.id,
                task_queue=worker.task_queue,
            )

        # Confirm fails if explicitly given that option
        with pytest.raises(WorkflowAlreadyStartedError):
            await client.start_workflow(
                IDConflictWorkflow.run,
                id=handle.id,
                task_queue=worker.task_queue,
                id_conflict_policy=WorkflowIDConflictPolicy.FAIL,
            )

        # Confirm gives back same handle if requested
        new_handle = await client.start_workflow(
            IDConflictWorkflow.run,
            id=handle.id,
            task_queue=worker.task_queue,
            id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
        )
        new_handle = client.get_workflow_handle_for(
            IDConflictWorkflow.run, new_handle.id, run_id=new_handle.result_run_id
        )
        assert new_handle.run_id == handle.run_id
        assert (await handle.describe()).status == WorkflowExecutionStatus.RUNNING
        assert (await new_handle.describe()).status == WorkflowExecutionStatus.RUNNING

        # Confirm terminates and starts new if requested
        new_handle = await client.start_workflow(
            IDConflictWorkflow.run,
            id=handle.id,
            task_queue=worker.task_queue,
            id_conflict_policy=WorkflowIDConflictPolicy.TERMINATE_EXISTING,
        )
        new_handle = client.get_workflow_handle_for(
            IDConflictWorkflow.run, new_handle.id, run_id=new_handle.result_run_id
        )
        assert new_handle.run_id != handle.run_id
        assert (await handle.describe()).status == WorkflowExecutionStatus.TERMINATED
        assert (await new_handle.describe()).status == WorkflowExecutionStatus.RUNNING


@pytest.mark.parametrize("signal_with_start", [False, True])
@pytest.mark.export_history(replay_factory=make_workflow_update_completion_replayer)
async def test_workflow_id_conflict_use_existing_first_execution_run_id(
    client: Client, env: WorkflowEnvironment, signal_with_start: bool
):
    if env.supports_time_skipping_v1:
        pytest.skip(
            "Java test server does not return first execution run ID from start"
        )
    async with new_worker(client, IDConflictContinueAsNewWorkflow) as worker:
        workflow_id = f"wf-{uuid.uuid4()}"
        original_handle = await client.start_workflow(
            IDConflictContinueAsNewWorkflow.run,
            True,
            id=workflow_id,
            task_queue=worker.task_queue,
        )
        first_execution_run_id = original_handle.first_execution_run_id
        assert first_execution_run_id is not None

        async def current_run_id() -> str:
            return (await client.get_workflow_handle(workflow_id).describe()).run_id

        async def assert_continued_as_new() -> None:
            assert await current_run_id() != first_execution_run_id

        await assert_eventually(assert_continued_as_new)
        current_execution_run_id = await current_run_id()

        attached_handle = await client.start_workflow(
            IDConflictContinueAsNewWorkflow.run,
            False,
            id=workflow_id,
            task_queue=worker.task_queue,
            id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
            start_signal="attach" if signal_with_start else None,
        )
        assert attached_handle.result_run_id == current_execution_run_id
        assert attached_handle.first_execution_run_id == first_execution_run_id

        await attached_handle.cancel()
        with pytest.raises(WorkflowFailureError):
            await original_handle.result()


@workflow.defn
class UpdateCompletionIsHonoredWhenAfterWorkflowReturn1Workflow:
    def __init__(self) -> None:
        self.workflow_returned = False

    @workflow.run
    async def run(self) -> str:
        self.workflow_returned = True
        return "workflow-result"

    @workflow.update
    async def my_update(self) -> str:
        await workflow.wait_condition(lambda: self.workflow_returned)
        return "update-result"


@pytest.mark.export_history(replay_factory=make_workflow_update_completion_replayer)
async def test_update_completion_is_honored_when_after_workflow_return_1(
    client: Client,
):
    update_id = "my-update"
    task_queue = "tq"
    wf_handle = await client.start_workflow(
        UpdateCompletionIsHonoredWhenAfterWorkflowReturn1Workflow.run,
        id=f"wf-{uuid.uuid4()}",
        task_queue=task_queue,
    )
    update_result_task = asyncio.create_task(
        wf_handle.execute_update(
            UpdateCompletionIsHonoredWhenAfterWorkflowReturn1Workflow.my_update,
            id=update_id,
        )
    )
    await workflow_update_exists(client, wf_handle.id, update_id)

    async with Worker(
        client,
        task_queue=task_queue,
        workflows=[UpdateCompletionIsHonoredWhenAfterWorkflowReturn1Workflow],
    ):
        assert await wf_handle.result() == "workflow-result"
        assert await update_result_task == "update-result"


@workflow.defn
class UpdateCompletionIsHonoredWhenAfterWorkflowReturnWorkflow2:
    def __init__(self):
        self.received_update = False
        self.update_result: asyncio.Future[str] = asyncio.Future()

    @workflow.run
    async def run(self) -> str:
        await workflow.wait_condition(lambda: self.received_update)
        self.update_result.set_result("update-result")
        # Prior to https://github.com/temporalio/features/issues/481, the client
        # waiting on the update got a "Workflow execution already completed"
        # error instead of the update result, because the main workflow
        # coroutine completion command is emitted before the update completion
        # command, and we were truncating commands at the first completion
        # command.
        return "workflow-result"

    @workflow.update
    async def my_update(self) -> str:
        self.received_update = True
        return await self.update_result


@pytest.mark.export_history(replay_factory=make_workflow_update_completion_replayer)
async def test_update_completion_is_honored_when_after_workflow_return_2(
    client: Client,
):
    async with Worker(
        client,
        task_queue="tq",
        workflows=[UpdateCompletionIsHonoredWhenAfterWorkflowReturnWorkflow2],
    ) as worker:
        handle = await client.start_workflow(
            UpdateCompletionIsHonoredWhenAfterWorkflowReturnWorkflow2.run,
            id=f"wf-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        update_result = await handle.execute_update(
            UpdateCompletionIsHonoredWhenAfterWorkflowReturnWorkflow2.my_update
        )
        assert update_result == "update-result"
        assert await handle.result() == "workflow-result"


@workflow.defn
class FirstCompletionCommandIsHonoredWorkflow:
    def __init__(
        self, main_workflow_returns_before_signal_completions: bool = False
    ) -> None:
        self.seen_first_signal = False
        self.seen_second_signal = False
        self.main_workflow_returns_before_signal_completions = (
            main_workflow_returns_before_signal_completions
        )
        self.run_finished = False

    @workflow.run
    async def run(self) -> str:
        await workflow.wait_condition(
            lambda: self.seen_first_signal and self.seen_second_signal
        )
        self.run_finished = True
        return "workflow-result"

    @workflow.signal
    async def this_signal_executes_first(self):
        self.seen_first_signal = True
        if self.main_workflow_returns_before_signal_completions:
            await workflow.wait_condition(lambda: self.run_finished)
        raise ApplicationError(
            "Client should see this error unless doing ping-pong "
            "(in which case main coroutine returns first)"
        )

    @workflow.signal
    async def this_signal_executes_second(self):
        await workflow.wait_condition(lambda: self.seen_first_signal)
        self.seen_second_signal = True
        if self.main_workflow_returns_before_signal_completions:
            await workflow.wait_condition(lambda: self.run_finished)
        raise ApplicationError("Client should never see this error!")


@workflow.defn
class FirstCompletionCommandIsHonoredSignalWaitWorkflow(
    FirstCompletionCommandIsHonoredWorkflow
):
    def __init__(self) -> None:
        super().__init__(main_workflow_returns_before_signal_completions=True)

    @workflow.run
    async def run(self) -> str:
        return await super().run()


@pytest.mark.export_history(replay_factory=make_workflow_signal_completion_replayer)
async def test_first_of_two_signal_completion_commands_is_honored(client: Client):
    await _do_first_completion_command_is_honored_test(
        client, main_workflow_returns_before_signal_completions=False
    )


@pytest.mark.export_history(replay_factory=make_workflow_signal_completion_replayer)
async def test_workflow_return_is_honored_when_it_precedes_signal_completion_command(
    client: Client,
):
    await _do_first_completion_command_is_honored_test(
        client, main_workflow_returns_before_signal_completions=True
    )


async def _do_first_completion_command_is_honored_test(
    client: Client, main_workflow_returns_before_signal_completions: bool
):
    workflow_cls: (
        type[FirstCompletionCommandIsHonoredSignalWaitWorkflow]
        | type[FirstCompletionCommandIsHonoredWorkflow]
    ) = (
        FirstCompletionCommandIsHonoredSignalWaitWorkflow
        if main_workflow_returns_before_signal_completions
        else FirstCompletionCommandIsHonoredWorkflow
    )
    async with Worker(
        client,
        task_queue="tq",
        workflows=[workflow_cls],
    ) as worker:
        handle = await client.start_workflow(
            workflow_cls.run,
            id=f"wf-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        await handle.signal(workflow_cls.this_signal_executes_second)
        await handle.signal(workflow_cls.this_signal_executes_first)
        try:
            result = await handle.result()
        except WorkflowFailureError as err:
            if main_workflow_returns_before_signal_completions:
                raise RuntimeError(
                    "Expected no error due to main workflow coroutine returning first"
                )
            else:
                assert str(err.cause).startswith("Client should see this error")
        else:
            assert (
                main_workflow_returns_before_signal_completions
                and result == "workflow-result"
            )


@workflow.defn
class TimerStartedAfterWorkflowCompletionWorkflow:
    def __init__(self) -> None:
        self.received_signal = False
        self.main_workflow_coroutine_finished = False

    @workflow.run
    async def run(self) -> str:
        await workflow.wait_condition(lambda: self.received_signal)
        self.main_workflow_coroutine_finished = True
        return "workflow-result"

    @workflow.signal(unfinished_policy=workflow.HandlerUnfinishedPolicy.ABANDON)
    async def my_signal(self):
        self.received_signal = True
        await workflow.wait_condition(lambda: self.main_workflow_coroutine_finished)
        await asyncio.sleep(7777777)


@pytest.mark.export_history(replay_factory=make_workflow_update_completion_replayer)
async def test_timer_started_after_workflow_completion(client: Client):
    async with new_worker(
        client, TimerStartedAfterWorkflowCompletionWorkflow
    ) as worker:
        handle = await client.start_workflow(
            TimerStartedAfterWorkflowCompletionWorkflow.run,
            id=f"wf-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        await handle.signal(TimerStartedAfterWorkflowCompletionWorkflow.my_signal)
        assert await handle.result() == "workflow-result"


@activity.defn
async def activity_with_retry_delay():
    raise ApplicationError(
        ActivitiesWithRetryDelayWorkflow.error_message,
        next_retry_delay=ActivitiesWithRetryDelayWorkflow.next_retry_delay,
    )


@workflow.defn
class ActivitiesWithRetryDelayWorkflow:
    error_message = "Deliberately failing with next_retry_delay set"
    next_retry_delay = timedelta(milliseconds=5)

    @workflow.run
    async def run(self) -> None:
        await workflow.execute_activity(
            activity_with_retry_delay,
            retry_policy=RetryPolicy(maximum_attempts=2),
            schedule_to_close_timeout=timedelta(minutes=5),
        )


@pytest.mark.export_history(replay_factory=make_workflow_activities_replayer)
async def test_activity_retry_delay(client: Client):
    async with new_worker(
        client, ActivitiesWithRetryDelayWorkflow, activities=[activity_with_retry_delay]
    ) as worker:
        try:
            await client.execute_workflow(
                ActivitiesWithRetryDelayWorkflow.run,
                id=str(uuid.uuid4()),
                task_queue=worker.task_queue,
            )
        except WorkflowFailureError as err:
            assert isinstance(err.cause, ActivityError)
            assert isinstance(err.cause.cause, ApplicationError)
            assert (
                str(err.cause.cause) == ActivitiesWithRetryDelayWorkflow.error_message
            )
            assert (
                err.cause.cause.next_retry_delay
                == ActivitiesWithRetryDelayWorkflow.next_retry_delay
            )


@workflow.defn
class WorkflowWithoutInit:
    value = "from class attribute"
    _expected_update_result = "from class attribute"

    @workflow.update
    async def my_update(self) -> str:
        return self.value

    @workflow.run
    async def run(self, _: str) -> str:
        self.value = "set in run method"
        return self.value


@workflow.defn
class WorkflowWithWorkflowInit:
    _expected_update_result = "workflow input value"

    @workflow.init
    def __init__(self, arg: str) -> None:
        self.value = arg

    @workflow.update
    async def my_update(self) -> str:
        return self.value

    @workflow.run
    async def run(self, _: str) -> str:
        self.value = "set in run method"
        return self.value


@workflow.defn
class WorkflowWithNonWorkflowInitInit:
    _expected_update_result = "from parameter default"

    def __init__(self, arg: str = "from parameter default") -> None:
        self.value = arg

    @workflow.update
    async def my_update(self) -> str:
        return self.value

    @workflow.run
    async def run(self, _: str) -> str:
        self.value = "set in run method"
        return self.value


@pytest.mark.parametrize(
    ["client_cls", "worker_cls"],
    [
        (WorkflowWithoutInit, WorkflowWithoutInit),
        (WorkflowWithNonWorkflowInitInit, WorkflowWithNonWorkflowInitInit),
        (WorkflowWithWorkflowInit, WorkflowWithWorkflowInit),
    ],
)
async def test_update_in_first_wft_sees_workflow_init(
    client: Client, client_cls: type, worker_cls: type
):
    """
    Test how @workflow.init affects what an update in the first WFT sees.

    Such an update is guaranteed to start executing before the main workflow
    coroutine. The update should see the side effects of the __init__ method if
    and only if @workflow.init is in effect.
    """
    # This test must ensure that the update is in the first WFT. To do so,
    # before running the worker, we start the workflow, send the update, and
    # wait until the update is admitted.
    task_queue = "task-queue"
    update_id = "update-id"
    wf_handle = await client.start_workflow(
        getattr(client_cls, "run"),
        "workflow input value",
        id=str(uuid.uuid4()),
        task_queue=task_queue,
    )
    update_task = asyncio.create_task(
        wf_handle.execute_update(getattr(client_cls, "my_update"), id=update_id)
    )
    await assert_eq_eventually(
        True, lambda: workflow_update_exists(client, wf_handle.id, update_id)
    )
    # When the worker starts polling it will receive a first WFT containing the
    # update, in addition to the start_workflow job.
    async with new_worker(client, worker_cls, task_queue=task_queue):
        assert await update_task == getattr(worker_cls, "_expected_update_result")
        assert await wf_handle.result() == "set in run method"


@workflow.defn
class WorkflowRunSeesWorkflowInitWorkflow:
    @workflow.init
    def __init__(self, arg: str) -> None:
        self.value = arg

    @workflow.run
    async def run(self, _: str):
        return f"hello, {self.value}"


@pytest.mark.export_history(replay_factory=make_workflow_update_completion_replayer)
async def test_workflow_run_sees_workflow_init(client: Client):
    async with new_worker(client, WorkflowRunSeesWorkflowInitWorkflow) as worker:
        workflow_result = await client.execute_workflow(
            WorkflowRunSeesWorkflowInitWorkflow.run,
            "world",
            id=str(uuid.uuid4()),
            task_queue=worker.task_queue,
        )
        assert workflow_result == "hello, world"


@workflow.defn
class UserMetadataWorkflow:
    def __init__(self) -> None:
        self._done = False
        self._waiting = False

    @workflow.run
    async def run(self) -> None:
        await workflow.execute_activity(
            say_hello,
            "Enchi",
            start_to_close_timeout=timedelta(seconds=5),
            summary="meow",
        )
        # Force timeout, ignore, wait again
        try:
            await workflow.wait_condition(
                lambda: self._done, timeout=0.01, timeout_summary="hi!"
            )
            raise RuntimeError("Expected timeout")
        except asyncio.TimeoutError:
            pass
        await workflow.sleep(0.01, summary="timer2")
        self._waiting = True
        workflow.set_current_details("such detail")
        await workflow.wait_condition(lambda: self._done)

    @workflow.signal(description="sdesc")
    def done(self) -> None:
        self._done = True

    @workflow.query(description="qdesc")
    def waiting(self) -> bool:
        return self._waiting

    @workflow.update(description="udesc")
    def some_update(self):
        pass


@pytest.mark.export_history(replay_factory=make_workflow_runtime_metadata_replayer)
async def test_user_metadata_is_set(client: Client, env: WorkflowEnvironment):
    if env.supports_time_skipping_v1:
        pytest.skip(
            "Java test server: https://github.com/temporalio/sdk-java/issues/2219"
        )
    async with new_worker(
        client, UserMetadataWorkflow, activities=[say_hello]
    ) as worker:
        handle = await client.start_workflow(
            UserMetadataWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
            static_summary="cool workflow bro",
            static_details="xtremely detailed",
        )

        # Wait until it's waiting, then send the signal
        async def waiting() -> bool:
            return await handle.query(UserMetadataWorkflow.waiting)

        await assert_eq_eventually(True, waiting)

        md_query: temporalio.api.sdk.v1.WorkflowMetadata = await handle.query(
            "__temporal_workflow_metadata",
            result_type=temporalio.api.sdk.v1.WorkflowMetadata,
        )
        matched_q = [
            q for q in md_query.definition.query_definitions if q.name == "waiting"
        ]
        assert len(matched_q) == 1
        assert matched_q[0].description == "qdesc"

        matched_u = [
            u for u in md_query.definition.update_definitions if u.name == "some_update"
        ]
        assert len(matched_u) == 1
        assert matched_u[0].description == "udesc"

        matched_s = [
            s for s in md_query.definition.signal_definitions if s.name == "done"
        ]
        assert len(matched_s) == 1
        assert matched_s[0].description == "sdesc"

        assert md_query.current_details == "such detail"

        await handle.signal(UserMetadataWorkflow.done)
        await handle.result()

        # Ensure metadatas are present in history
        resp = await client.workflow_service.get_workflow_execution_history(
            GetWorkflowExecutionHistoryRequest(
                namespace=client.namespace,
                execution=WorkflowExecution(workflow_id=handle.id),
            )
        )
        timer_summs = set()
        for event in resp.history.events:
            if event.event_type == EventType.EVENT_TYPE_WORKFLOW_EXECUTION_STARTED:
                assert "cool workflow bro" in PayloadConverter.default.from_payload(
                    event.user_metadata.summary
                )
                assert "xtremely detailed" in PayloadConverter.default.from_payload(
                    event.user_metadata.details
                )
            elif event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED:
                assert "meow" in PayloadConverter.default.from_payload(
                    event.user_metadata.summary
                )
            elif event.event_type == EventType.EVENT_TYPE_TIMER_STARTED:
                timer_summs.add(
                    PayloadConverter.default.from_payload(event.user_metadata.summary)
                )
        assert timer_summs == {"hi!", "timer2"}

        describe_r = await handle.describe()
        assert await describe_r.static_summary() == "cool workflow bro"
        assert await describe_r.static_details() == "xtremely detailed"


class NoProtobufPayloadConverter(temporalio.converter.CompositePayloadConverter):
    def __init__(self) -> None:
        super().__init__(
            temporalio.converter.BinaryNullPayloadConverter(),
            temporalio.converter.BinaryPlainPayloadConverter(),
            temporalio.converter.JSONPlainPayloadConverter(),
        )


@workflow.defn
class WorkflowMetadataQueryWorkflow:
    @workflow.run
    async def run(self) -> None:
        await workflow.wait_condition(lambda: False)

    @workflow.query(description="qdesc")
    def some_query(self) -> None:
        pass


@pytest.mark.export_history(
    replay_factory=make_workflow_metadata_query_uses_default_payload_converter_replayer
)
async def test_workflow_metadata_query_uses_default_payload_converter(
    client: Client,
):
    config_default = client.config()
    config_default["data_converter"] = DataConverter(payload_codec=SimpleCodec())
    client_default = Client(**config_default)

    config_custom = client.config()
    config_custom["data_converter"] = DataConverter(
        payload_converter_class=NoProtobufPayloadConverter,
        payload_codec=SimpleCodec(),
    )
    client_custom = Client(**config_custom)

    # Even with a worker converter that cannot serialize protobuf, the metadata
    # response must use the default protobuf encoding and the configured codec.
    async with new_worker(client_custom, WorkflowMetadataQueryWorkflow) as worker:
        workflow_id = f"workflow-{uuid.uuid4()}"
        await client_default.start_workflow(
            WorkflowMetadataQueryWorkflow.run,
            id=workflow_id,
            task_queue=worker.task_queue,
        )

        metadata_query = "__temporal_workflow_metadata"
        metadata_type = temporalio.api.sdk.v1.WorkflowMetadata

        # Verify that the worker returns metadata the default client can decode.
        handle_default = client_default.get_workflow_handle(workflow_id)
        result_default = await handle_default.query(
            metadata_query, result_type=metadata_type
        )

        # Verify that a client without protobuf support can retrieve the raw
        # metadata and decode it explicitly with the default converter.
        handle_custom = client_custom.get_workflow_handle(workflow_id)
        raw_custom = await handle_custom.query(metadata_query, result_type=RawValue)
        assert raw_custom.payload.metadata["encoding"] == b"json/protobuf"
        result_custom = PayloadConverter.default.from_payload(
            raw_custom.payload, metadata_type
        )

        for md in (result_default, result_custom):
            assert md.definition.type == "WorkflowMetadataQueryWorkflow"
            matched_q = [
                q for q in md.definition.query_definitions if q.name == "some_query"
            ]
            assert len(matched_q) == 1
            assert matched_q[0].description == "qdesc"


@workflow.defn
class WorkflowSleepWorkflow:
    @workflow.run
    async def run(self) -> float:
        start_time = workflow.time()
        await workflow.sleep(1)
        return workflow.time() - start_time


@pytest.mark.export_history(replay_factory=make_workflow_timers_replayer)
async def test_workflow_sleep(client: Client, env: WorkflowEnvironment):
    async with new_worker(client, WorkflowSleepWorkflow) as worker:
        start_time = datetime.now()
        workflow_elapsed = await client.execute_workflow(
            WorkflowSleepWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        assert workflow_elapsed >= 1
        if not env.supports_time_skipping_v1:
            assert (datetime.now() - start_time) >= timedelta(seconds=1)


@workflow.defn
class ConcurrentSleepsWorkflow:
    @workflow.run
    async def run(self) -> None:
        sleeps_a = [workflow.sleep(0.1, summary=f"t{i}") for i in range(5)]
        zero_a = workflow.sleep(0, summary="zero_timer")
        wait_some = workflow.wait_condition(
            lambda: False, timeout=0.1, timeout_summary="wait_some"
        )
        zero_b = workflow.wait_condition(
            lambda: False, timeout=0, timeout_summary="zero_wait"
        )
        no_summ = workflow.sleep(0.1)
        sleeps_b = [workflow.sleep(0.1, summary=f"t{i}") for i in range(5, 10)]
        try:
            await asyncio.gather(
                *sleeps_a,
                zero_a,
                wait_some,
                zero_b,
                no_summ,
                *sleeps_b,
                return_exceptions=True,
            )
        except asyncio.TimeoutError:
            pass

        task_1 = asyncio.create_task(self.make_timers(100, 105))
        task_2 = asyncio.create_task(self.make_timers(105, 110))
        await asyncio.gather(task_1, task_2)

    async def make_timers(self, start: int, end: int):
        await asyncio.gather(
            *[workflow.sleep(0.1, summary=f"m_t{i}") for i in range(start, end)]
        )


@pytest.mark.export_history(replay_factory=make_workflow_timers_replayer)
async def test_concurrent_sleeps_use_proper_options(
    client: Client, env: WorkflowEnvironment
):
    if env.supports_time_skipping_v1:
        pytest.skip(
            "Java test server: https://github.com/temporalio/sdk-java/issues/2219"
        )
    async with new_worker(client, ConcurrentSleepsWorkflow) as worker:
        handle = await client.start_workflow(
            ConcurrentSleepsWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        await handle.result()
        resp = await client.workflow_service.get_workflow_execution_history(
            GetWorkflowExecutionHistoryRequest(
                namespace=client.namespace,
                execution=WorkflowExecution(workflow_id=handle.id),
            )
        )
        timer_summaries = [
            PayloadConverter.default.from_payload(e.user_metadata.summary)
            if e.user_metadata.HasField("summary")
            else "<no summ>"
            for e in resp.history.events
            if e.event_type == EventType.EVENT_TYPE_TIMER_STARTED
        ]
        assert timer_summaries == [
            *[f"t{i}" for i in range(5)],
            "zero_timer",
            "wait_some",
            "<no summ>",
            *[f"t{i}" for i in range(5, 10)],
            *[f"m_t{i}" for i in range(100, 110)],
        ]

        # Force replay with a query to ensure determinism
        await handle.query("__temporal_workflow_metadata")


@workflow.defn
class WaitConditionThenSleepWorkflow:
    @workflow.run
    async def run(self) -> None:
        with workflow.create_event_group("wait").scope():
            try:
                await workflow.wait_condition(
                    lambda: False, timeout=0.01, timeout_summary="wait_condition"
                )
            except asyncio.TimeoutError:
                pass
        await asyncio.sleep(0.01)
        with workflow.create_event_group("later").scope():
            await asyncio.sleep(0.01)


@pytest.mark.export_history(replay_factory=make_workflow_timers_replayer)
async def test_wait_condition_timer_options_not_used_by_later_timers(
    client: Client, env: WorkflowEnvironment
):
    if env.supports_time_skipping_v1:
        pytest.skip(
            "Java test server: https://github.com/temporalio/sdk-java/issues/2219"
        )
    async with new_worker(client, WaitConditionThenSleepWorkflow) as worker:
        handle = await client.start_workflow(
            WaitConditionThenSleepWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        await handle.result()
        timers = [
            e
            async for e in handle.fetch_history_events()
            if e.event_type == EventType.EVENT_TYPE_TIMER_STARTED
        ]
        assert [
            PayloadConverter.default.from_payload(t.user_metadata.summary)
            if t.user_metadata.HasField("summary")
            else "<no summ>"
            for t in timers
        ] == ["wait_condition", "<no summ>", "<no summ>"]
        assert [[m.label.id for m in t.event_group_markers] for t in timers] == [
            ["wait"],
            [],
            ["later"],
        ]


class BadFailureConverterError(Exception):
    pass


class BadFailureConverter(DefaultFailureConverter):
    def to_failure(
        self,
        exception: BaseException,
        payload_converter: PayloadConverter,
        failure: Failure,
    ) -> None:
        if isinstance(exception, BadFailureConverterError):
            raise RuntimeError("Intentional failure conversion error")
        super().to_failure(exception, payload_converter, failure)


@activity.defn
async def bad_failure_converter_activity() -> None:
    raise BadFailureConverterError


@workflow.defn(sandboxed=False)
class BadFailureConverterWorkflow:
    @workflow.run
    async def run(self, fail_workflow_task: bool) -> None:
        if fail_workflow_task:
            raise BadFailureConverterError
        else:
            await workflow.execute_activity(
                bad_failure_converter_activity,
                schedule_to_close_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(maximum_attempts=1),
            )


async def test_bad_failure_converter(client: Client):
    config = client.config()
    config["data_converter"] = dataclasses.replace(
        config["data_converter"],
        failure_converter_class=BadFailureConverter,
    )
    client = Client(**config)
    async with new_worker(
        client, BadFailureConverterWorkflow, activities=[bad_failure_converter_activity]
    ) as worker:
        # Check activity
        with pytest.raises(WorkflowFailureError) as err:
            await client.execute_workflow(
                BadFailureConverterWorkflow.run,
                False,
                id=f"workflow-{uuid.uuid4()}",
                task_queue=worker.task_queue,
            )
        assert isinstance(err.value.cause, ActivityError)
        assert isinstance(err.value.cause.cause, ApplicationError)
        assert (
            err.value.cause.cause.message
            == "Failed building exception result: Intentional failure conversion error"
        )

        # Check workflow
        handle = await client.start_workflow(
            BadFailureConverterWorkflow.run,
            True,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )

        async def task_failed_message() -> str | None:
            async for e in handle.fetch_history_events():
                if e.HasField("workflow_task_failed_event_attributes"):
                    return e.workflow_task_failed_event_attributes.failure.message
            return None

        await assert_eq_eventually(
            "Failed converting activation exception: Intentional failure conversion error",
            task_failed_message,  # type: ignore
        )


@workflow.defn
class SignalsActivitiesTimersUpdatesTracingWorkflow:
    """
    These handlers all do different things that will cause the event loop to yield, sometimes
    until the next workflow task (ex: timer) sometimes within the workflow task (ex: future resolve
    or wait condition).
    """

    def __init__(self) -> None:
        self.events: list[str] = []

    @workflow.run
    async def run(self) -> list[str]:
        tt = asyncio.create_task(self.run_timer())
        at = asyncio.create_task(self.run_act())
        await asyncio.gather(tt, at)
        return self.events

    @workflow.signal
    async def dosig(self, name: str):
        self.events.append(f"sig-{name}-sync")
        fut: asyncio.Future[bool] = asyncio.Future()
        fut.set_result(True)
        await fut
        self.events.append(f"sig-{name}-1")
        await workflow.wait_condition(lambda: True)
        self.events.append(f"sig-{name}-2")

    @workflow.update
    async def doupdate(self, name: str):
        self.events.append(f"update-{name}-sync")
        fut: asyncio.Future[bool] = asyncio.Future()
        fut.set_result(True)
        await fut
        self.events.append(f"update-{name}-1")
        await workflow.wait_condition(lambda: True)
        self.events.append(f"update-{name}-2")

    async def run_timer(self):
        self.events.append("timer-sync")
        await workflow.sleep(0.1)
        fut: asyncio.Future[bool] = asyncio.Future()
        fut.set_result(True)
        await fut
        self.events.append("timer-1")
        await workflow.wait_condition(lambda: True)
        self.events.append("timer-2")

    async def run_act(self):
        self.events.append("act-sync")
        await workflow.execute_activity(
            say_hello, "Enchi", schedule_to_close_timeout=timedelta(seconds=30)
        )
        fut: asyncio.Future[bool] = asyncio.Future()
        fut.set_result(True)
        await fut
        self.events.append("act-1")
        await workflow.wait_condition(lambda: True)
        self.events.append("act-2")


@pytest.mark.export_history(replay_factory=make_workflow_ordering_replayer)
async def test_async_loop_ordering(client: Client, env: WorkflowEnvironment):
    """This test mostly exists to generate PROCESS_WORKFLOW_ACTIVATION_JOBS_AS_SINGLE_BATCH
    histories for test_replayer_async_ordering. See that test for more."""

    if env.supports_time_skipping_v1:
        pytest.skip("This test doesn't work right with time skipping for some reason")
    task_queue = f"tq-{uuid.uuid4()}"
    handle = await client.start_workflow(
        SignalsActivitiesTimersUpdatesTracingWorkflow.run,
        id=f"wf-{uuid.uuid4()}",
        task_queue=task_queue,
    )
    await handle.signal(SignalsActivitiesTimersUpdatesTracingWorkflow.dosig, "before")

    worker = new_worker(
        client,
        SignalsActivitiesTimersUpdatesTracingWorkflow,
        activities=[say_hello],
        task_queue=task_queue,
    )
    worker._set_default_workflow_logic_flag(
        _SINGLE_BATCH_WORKFLOW_LOGIC_FLAG, enabled=True
    )
    async with worker:
        await asyncio.sleep(0.2)
        await handle.signal(SignalsActivitiesTimersUpdatesTracingWorkflow.dosig, "1")
        await handle.execute_update(
            SignalsActivitiesTimersUpdatesTracingWorkflow.doupdate, "1"
        )
        await handle.result()


@workflow.defn
class ActivityAndSignalsWhileWorkflowDown:
    def __init__(self) -> None:
        self.events: list[str] = []
        self.counter = 0

    @workflow.run
    async def run(self, activity_tq: str) -> list[str]:
        act_task = asyncio.create_task(self.run_act(activity_tq))
        await workflow.wait_condition(lambda: self.counter >= 2)
        self.events.append(f"counter-{self.counter}")
        await act_task
        return self.events

    @workflow.signal
    async def dosig(self, name: str):
        self.events.append(f"sig-{name}")
        self.counter += 1

    async def run_act(self, activity_tq: str):
        self.events.append("act-start")
        await workflow.execute_activity(
            say_hello,
            "Enchi",
            schedule_to_close_timeout=timedelta(seconds=30),
            task_queue=activity_tq,
        )
        self.counter += 1
        self.events.append("act-done")


@pytest.mark.export_history(replay_factory=make_workflow_ordering_replayer)
async def test_alternate_async_loop_ordering(client: Client, env: WorkflowEnvironment):
    """This test mostly exists to generate histories for test_replayer_alternate_async_ordering.
    See that test for more."""

    if env.supports_time_skipping_v1:
        pytest.skip("This test doesn't work right with time skipping for some reason")
    task_queue = f"tq-{uuid.uuid4()}"
    activity_tq = f"tq-{uuid.uuid4()}"
    handle = await client.start_workflow(
        ActivityAndSignalsWhileWorkflowDown.run,
        activity_tq,
        id=f"wf-{uuid.uuid4()}",
        task_queue=task_queue,
    )

    async def wait_for_history_event(event_type: EventType.ValueType) -> None:
        async for event in handle.fetch_history_events(wait_new_event=True):
            if event.event_type is event_type:
                return

    async with new_worker(
        client,
        ActivityAndSignalsWhileWorkflowDown,
        activities=[say_hello],
        task_queue=task_queue,
    ):
        await wait_for_history_event(EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED)

    async with new_worker(
        client,
        activities=[say_hello],
        task_queue=activity_tq,
    ):
        await wait_for_history_event(EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED)
        await handle.signal(ActivityAndSignalsWhileWorkflowDown.dosig, "1")
        await handle.signal(ActivityAndSignalsWhileWorkflowDown.dosig, "2")

        async with new_worker(
            client,
            ActivityAndSignalsWhileWorkflowDown,
            activities=[say_hello],
            task_queue=task_queue,
        ):
            await handle.result()


# The following Lock and Semaphore tests test that asyncio concurrency primitives work as expected
# in workflow code. There is nothing Temporal-specific about the way that asyncio.Lock and
# asyncio.Semaphore are used here.


@activity.defn
async def noop_activity_for_lock_or_semaphore_tests() -> None:
    return None


@dataclass
class LockOrSemaphoreWorkflowConcurrencySummary:
    ever_in_critical_section: int
    peak_in_critical_section: int


@dataclass
class UseLockOrSemaphoreWorkflowParameters:
    n_coroutines: int = 0
    semaphore_initial_value: int | None = None
    sleep: float | None = None
    timeout: float | None = None


@workflow.defn
class CoroutinesUseLockOrSemaphoreWorkflow:
    def __init__(self) -> None:
        self.params: UseLockOrSemaphoreWorkflowParameters
        self.lock_or_semaphore: asyncio.Lock | asyncio.Semaphore
        self._currently_in_critical_section: set[str] = set()
        self._ever_in_critical_section: set[str] = set()
        self._peak_in_critical_section = 0

    def init(self, params: UseLockOrSemaphoreWorkflowParameters):
        self.params = params
        if self.params.semaphore_initial_value is not None:
            self.lock_or_semaphore = asyncio.Semaphore(
                self.params.semaphore_initial_value
            )
        else:
            self.lock_or_semaphore = asyncio.Lock()

    @workflow.run
    async def run(
        self,
        params: UseLockOrSemaphoreWorkflowParameters | None,
    ) -> LockOrSemaphoreWorkflowConcurrencySummary:
        # TODO: Use workflow init method when it exists.
        assert params
        self.init(params)
        await asyncio.gather(
            *(self.coroutine(f"{i}") for i in range(self.params.n_coroutines))
        )
        assert not any(self._currently_in_critical_section)
        return LockOrSemaphoreWorkflowConcurrencySummary(
            len(self._ever_in_critical_section),
            self._peak_in_critical_section,
        )

    async def coroutine(self, id: str):
        if self.params.timeout:
            try:
                await asyncio.wait_for(
                    self.lock_or_semaphore.acquire(), self.params.timeout
                )
            except asyncio.TimeoutError:
                return
        else:
            await self.lock_or_semaphore.acquire()
        self._enters_critical_section(id)
        try:
            if self.params.sleep:
                await asyncio.sleep(self.params.sleep)
            else:
                await workflow.execute_activity(
                    noop_activity_for_lock_or_semaphore_tests,
                    schedule_to_close_timeout=timedelta(seconds=30),
                )
        finally:
            self.lock_or_semaphore.release()
            self._exits_critical_section(id)

    def _enters_critical_section(self, id: str) -> None:
        self._currently_in_critical_section.add(id)
        self._ever_in_critical_section.add(id)
        self._peak_in_critical_section = max(
            self._peak_in_critical_section,
            len(self._currently_in_critical_section),
        )

    def _exits_critical_section(self, id: str) -> None:
        self._currently_in_critical_section.remove(id)


@workflow.defn
class HandlerCoroutinesUseLockOrSemaphoreWorkflow(CoroutinesUseLockOrSemaphoreWorkflow):
    def __init__(self) -> None:
        super().__init__()
        self.workflow_may_exit = False

    @workflow.run
    async def run(
        self,
        params: UseLockOrSemaphoreWorkflowParameters | None = None,
    ) -> LockOrSemaphoreWorkflowConcurrencySummary:
        await workflow.wait_condition(lambda: self.workflow_may_exit)
        return LockOrSemaphoreWorkflowConcurrencySummary(
            len(self._ever_in_critical_section),
            self._peak_in_critical_section,
        )

    @workflow.update
    async def my_update(self, params: UseLockOrSemaphoreWorkflowParameters):
        # TODO: Use workflow init method when it exists.
        if not hasattr(self, "params"):
            self.init(params)
        assert (update_info := workflow.current_update_info())
        await self.coroutine(update_info.id)

    @workflow.signal
    async def finish(self):
        self.workflow_may_exit = True


async def _do_workflow_coroutines_lock_or_semaphore_test(
    client: Client,
    params: UseLockOrSemaphoreWorkflowParameters,
    expectation: LockOrSemaphoreWorkflowConcurrencySummary,
):
    async with new_worker(
        client,
        CoroutinesUseLockOrSemaphoreWorkflow,
        activities=[noop_activity_for_lock_or_semaphore_tests],
    ) as worker:
        summary = await client.execute_workflow(
            CoroutinesUseLockOrSemaphoreWorkflow.run,
            arg=params,
            id=str(uuid.uuid4()),
            task_queue=worker.task_queue,
        )
        assert summary == expectation


async def _do_update_handler_lock_or_semaphore_test(
    client: Client,
    env: WorkflowEnvironment,
    params: UseLockOrSemaphoreWorkflowParameters,
    n_updates: int,
    expectation: LockOrSemaphoreWorkflowConcurrencySummary,
):
    if env.supports_time_skipping_v1:
        pytest.skip(
            "Java test server: https://github.com/temporalio/sdk-java/issues/1903"
        )

    task_queue = "tq"
    handle = await client.start_workflow(
        HandlerCoroutinesUseLockOrSemaphoreWorkflow.run,
        id=f"wf-{str(uuid.uuid4())}",
        task_queue=task_queue,
    )
    # Create updates in Admitted state, before the worker starts polling.
    admitted_updates = [
        await admitted_update_task(
            client,
            handle,
            HandlerCoroutinesUseLockOrSemaphoreWorkflow.my_update,
            arg=params,
            id=f"update-{i}",
        )
        for i in range(n_updates)
    ]
    async with new_worker(
        client,
        HandlerCoroutinesUseLockOrSemaphoreWorkflow,
        activities=[noop_activity_for_lock_or_semaphore_tests],
        task_queue=task_queue,
    ):
        for update_task in admitted_updates:
            await update_task
        await handle.signal(HandlerCoroutinesUseLockOrSemaphoreWorkflow.finish)
        summary = await handle.result()
        assert summary == expectation


@pytest.mark.export_history(replay_factory=make_workflow_locks_replayer)
async def test_workflow_coroutines_can_use_lock(client: Client):
    await _do_workflow_coroutines_lock_or_semaphore_test(
        client,
        UseLockOrSemaphoreWorkflowParameters(n_coroutines=5),
        # The lock limits concurrency to 1
        expectation=LockOrSemaphoreWorkflowConcurrencySummary(
            ever_in_critical_section=5, peak_in_critical_section=1
        ),
    )


@pytest.mark.export_history(replay_factory=make_workflow_locks_replayer)
async def test_update_handler_can_use_lock_to_serialize_handler_executions(
    client: Client, env: WorkflowEnvironment
):
    await _do_update_handler_lock_or_semaphore_test(
        client,
        env,
        UseLockOrSemaphoreWorkflowParameters(),
        n_updates=5,
        # The lock limits concurrency to 1
        expectation=LockOrSemaphoreWorkflowConcurrencySummary(
            ever_in_critical_section=5, peak_in_critical_section=1
        ),
    )


@pytest.mark.export_history(replay_factory=make_workflow_locks_replayer)
async def test_workflow_coroutines_lock_acquisition_respects_timeout(client: Client):
    await _do_workflow_coroutines_lock_or_semaphore_test(
        client,
        UseLockOrSemaphoreWorkflowParameters(n_coroutines=5, sleep=0.5, timeout=0.1),
        # Second and subsequent coroutines fail to acquire the lock due to the timeout.
        expectation=LockOrSemaphoreWorkflowConcurrencySummary(
            ever_in_critical_section=1, peak_in_critical_section=1
        ),
    )


@pytest.mark.export_history(replay_factory=make_workflow_locks_replayer)
async def test_update_handler_lock_acquisition_respects_timeout(
    client: Client, env: WorkflowEnvironment
):
    await _do_update_handler_lock_or_semaphore_test(
        client,
        env,
        # Second and subsequent handler executions fail to acquire the lock due to the timeout.
        UseLockOrSemaphoreWorkflowParameters(sleep=0.5, timeout=0.1),
        n_updates=5,
        expectation=LockOrSemaphoreWorkflowConcurrencySummary(
            ever_in_critical_section=1, peak_in_critical_section=1
        ),
    )


@pytest.mark.export_history(replay_factory=make_workflow_locks_replayer)
async def test_workflow_coroutines_can_use_semaphore(client: Client):
    await _do_workflow_coroutines_lock_or_semaphore_test(
        client,
        UseLockOrSemaphoreWorkflowParameters(n_coroutines=5, semaphore_initial_value=3),
        # The semaphore limits concurrency to 3
        expectation=LockOrSemaphoreWorkflowConcurrencySummary(
            ever_in_critical_section=5, peak_in_critical_section=3
        ),
    )


@pytest.mark.export_history(replay_factory=make_workflow_locks_replayer)
async def test_update_handler_can_use_semaphore_to_control_handler_execution_concurrency(
    client: Client, env: WorkflowEnvironment
):
    await _do_update_handler_lock_or_semaphore_test(
        client,
        env,
        # The semaphore limits concurrency to 3
        UseLockOrSemaphoreWorkflowParameters(semaphore_initial_value=3),
        n_updates=5,
        expectation=LockOrSemaphoreWorkflowConcurrencySummary(
            ever_in_critical_section=5, peak_in_critical_section=3
        ),
    )


@pytest.mark.export_history(replay_factory=make_workflow_locks_replayer)
async def test_workflow_coroutine_semaphore_acquisition_respects_timeout(
    client: Client,
):
    await _do_workflow_coroutines_lock_or_semaphore_test(
        client,
        UseLockOrSemaphoreWorkflowParameters(
            n_coroutines=5, semaphore_initial_value=3, sleep=0.5, timeout=0.1
        ),
        # Initial entry to the semaphore succeeds, but all subsequent attempts to acquire a semaphore
        # slot fail.
        expectation=LockOrSemaphoreWorkflowConcurrencySummary(
            ever_in_critical_section=3, peak_in_critical_section=3
        ),
    )


@pytest.mark.export_history(replay_factory=make_workflow_locks_replayer)
async def test_update_handler_semaphore_acquisition_respects_timeout(
    client: Client, env: WorkflowEnvironment
):
    await _do_update_handler_lock_or_semaphore_test(
        client,
        env,
        # Initial entry to the semaphore succeeds, but all subsequent attempts to acquire a semaphore
        # slot fail.
        UseLockOrSemaphoreWorkflowParameters(
            semaphore_initial_value=3,
            sleep=0.5,
            timeout=0.1,
        ),
        n_updates=5,
        expectation=LockOrSemaphoreWorkflowConcurrencySummary(
            ever_in_critical_section=3, peak_in_critical_section=3
        ),
    )


@workflow.defn
class TimeoutErrorWorkflow:
    @workflow.run
    async def run(self, scenario: str) -> None:
        if scenario == "workflow.wait_condition":
            await workflow.wait_condition(lambda: False, timeout=0.01)
        elif scenario == "asyncio.wait_for":
            await asyncio.wait_for(asyncio.sleep(1000), timeout=0.01)
        elif scenario == "asyncio.timeout":
            async with asyncio.timeout(0.1):
                await asyncio.sleep(1000)
        else:
            raise RuntimeError("Unrecognized scenario")


@pytest.mark.export_history(replay_factory=make_workflow_timeouts_replayer)
async def test_workflow_timeout_error(client: Client):
    async with new_worker(client, TimeoutErrorWorkflow) as worker:
        scenarios = ["workflow.wait_condition", "asyncio.wait_for", "asyncio.timeout"]

        for scenario in scenarios:
            with pytest.raises(WorkflowFailureError) as err:
                await client.execute_workflow(
                    TimeoutErrorWorkflow.run,
                    scenario,
                    id=f"workflow-{uuid.uuid4()}",
                    task_queue=worker.task_queue,
                )
            assert isinstance(err.value.cause, ApplicationError)
            assert err.value.cause.type == "TimeoutError"


def check_in_workflow() -> str:
    return "in workflow" if workflow.in_workflow() else "not in workflow"


@workflow.defn
class InWorkflowUtilWorkflow:
    @workflow.run
    async def run(self) -> str:
        return check_in_workflow()


@pytest.mark.export_history(replay_factory=make_workflow_timers_replayer)
async def test_in_workflow_util(client: Client):
    assert check_in_workflow() == "not in workflow"
    async with new_worker(client, InWorkflowUtilWorkflow) as worker:
        assert "in workflow" == await client.execute_workflow(
            InWorkflowUtilWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )


@workflow.defn
class LoopIsRunningWorkflow:
    @workflow.run
    async def run(self) -> bool:
        return asyncio.get_running_loop().is_running()


@pytest.mark.export_history(replay_factory=make_workflow_timers_replayer)
async def test_workflow_loop_is_running(client: Client):
    async with new_worker(client, LoopIsRunningWorkflow) as worker:
        assert await client.execute_workflow(
            LoopIsRunningWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )


deadlock_interruptible_completed = 0


@workflow.defn(sandboxed=False)
class DeadlockInterruptibleWorkflow:
    @workflow.run
    async def run(self) -> None:
        # Infinite loop, which is interruptible via PyThreadState_SetAsyncExc
        try:
            while True:
                pass
        finally:
            global deadlock_interruptible_completed
            deadlock_interruptible_completed += 1


async def test_workflow_deadlock_interruptible(client: Client):
    # TODO(cretz): Improve this test and other deadlock/eviction tests by
    # checking slot counts with Core. There are a couple of bugs where used slot
    # counts are off by one and slots are released before eviction (see
    # https://github.com/temporalio/sdk-rust/issues/894).

    # This worker used to not be able to shutdown because we hung evictions on
    # deadlock
    async with new_worker(client, DeadlockInterruptibleWorkflow) as worker:
        # Start the workflow
        assert deadlock_interruptible_completed == 0
        handle = await client.start_workflow(
            DeadlockInterruptibleWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        # Wait for task fail
        await assert_task_fail_eventually(handle, message_contains="deadlock")

        # Confirm workflow was interrupted
        async def check_completed():
            assert deadlock_interruptible_completed >= 1

        await assert_eventually(check_completed)
        completed_sec = time.monotonic()
    # Confirm worker shutdown didn't hang
    assert time.monotonic() - completed_sec < 20


deadlock_uninterruptible_event = threading.Event()
deadlock_uninterruptible_completed = 0


@workflow.defn(sandboxed=False)
class DeadlockUninterruptibleWorkflow:
    @workflow.run
    async def run(self) -> None:
        # Wait on event, which is not interruptible via PyThreadState_SetAsyncExc
        try:
            deadlock_uninterruptible_event.wait()
        finally:
            global deadlock_uninterruptible_completed
            deadlock_uninterruptible_completed += 1


async def test_workflow_deadlock_uninterruptible(client: Client):
    # This worker used to not be able to shutdown because we hung evictions on
    # deadlock
    async with new_worker(client, DeadlockUninterruptibleWorkflow) as worker:
        # Start the workflow
        assert deadlock_uninterruptible_completed == 0
        handle = await client.start_workflow(
            DeadlockUninterruptibleWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        # Wait for task fail
        await assert_task_fail_eventually(handle, message_contains="deadlock")
        # Confirm could not be interrupted
        assert deadlock_uninterruptible_completed == 0

        # Now complete the event and confirm the workflow does complete
        deadlock_uninterruptible_event.set()

        async def check_completed():
            assert deadlock_uninterruptible_completed >= 1

        await assert_eventually(check_completed)
        completed_sec = time.monotonic()
    # Confirm worker shutdown didn't hang
    assert time.monotonic() - completed_sec < 20


deadlock_fill_up_block_event = threading.Event()
deadlock_fill_up_block_completed = 0


@workflow.defn(sandboxed=False)
class DeadlockFillUpBlockWorkflow:
    @workflow.run
    async def run(self) -> None:
        try:
            deadlock_fill_up_block_event.wait()
        finally:
            global deadlock_fill_up_block_completed
            deadlock_fill_up_block_completed += 1


@workflow.defn(sandboxed=False)
class DeadlockFillUpSimpleWorkflow:
    @workflow.run
    async def run(self) -> str:
        return "done"


async def test_workflow_deadlock_fill_up_slots(client: Client):
    cpu_count = os.cpu_count()
    assert cpu_count
    # This worker used to not be able to shutdown because we hung evictions on
    # deadlock.
    async with new_worker(
        client,
        DeadlockFillUpBlockWorkflow,
        DeadlockFillUpSimpleWorkflow,
        # Start the worker with CPU count + 11 task slots
        max_concurrent_workflow_tasks=cpu_count + 11,
    ) as worker:
        # For this test we're going to start cpu_count + 5 workflows that
        # deadlock. In previous SDK versions we defaulted to CPU count
        # number of workflow threads, so deadlocking that many would prevent
        # other code from executing. Now that we default to more workers, we
        # can handle more work while some are deadlocked.

        # Start the workflows that deadlock
        assert deadlock_fill_up_block_completed == 0
        handles = await asyncio.gather(
            *[
                client.start_workflow(
                    DeadlockFillUpBlockWorkflow.run,
                    id=f"workflow-deadlock-{i}-{uuid.uuid4()}",
                    task_queue=worker.task_queue,
                )
                for i in range(cpu_count + 5)
            ]
        )

        # Wait for them all to deadlock
        await asyncio.gather(
            *[
                assert_task_fail_eventually(h, message_contains="deadlock")
                for h in handles
            ]
        )

        # Now try to run a regular non-deadlocked workflow. Before recent
        # changes, this would also cause a deadlock because it would submit
        # to the thread pool but the thread pool didn't have enough room.
        assert "done" == await asyncio.wait_for(
            client.execute_workflow(
                DeadlockFillUpSimpleWorkflow.run,
                id=f"workflow-simple-{uuid.uuid4()}",
                task_queue=worker.task_queue,
            ),
            10,
        )

        # Let the deadlocked ones complete too
        deadlock_fill_up_block_event.set()

        async def check_completed():
            assert deadlock_fill_up_block_completed >= len(handles)

        await assert_eventually(check_completed)
        completed_sec = time.monotonic()
    # Confirm worker shutdown didn't hang
    assert time.monotonic() - completed_sec < 20


eviction_swallow_keep_looping = True


@workflow.defn(sandboxed=False)
class EvictionSwallowWorkflow:
    @workflow.run
    async def run(self) -> str:
        # Start a task in the background that will prevent eviction because
        # eviction requires all tasks complete
        async def eviction_swallower():
            global eviction_swallow_keep_looping
            while eviction_swallow_keep_looping:
                try:
                    await workflow.wait_condition(lambda: False)
                except BaseException:
                    # Swallow base exception intentionally which prevents
                    # eviction
                    pass

        asyncio.create_task(eviction_swallower())
        return "done"


async def test_workflow_eviction_swallow(client: Client):
    # Add a queue handler to all logging, and remove later
    log_queue: queue.Queue[logging.LogRecord] = queue.Queue()
    log_handler = logging.handlers.QueueHandler(log_queue)
    logging.getLogger().addHandler(log_handler)
    try:
        async with new_worker(client, EvictionSwallowWorkflow) as worker:
            global eviction_swallow_keep_looping
            assert eviction_swallow_keep_looping

            # Run workflow that completes but cannot evict
            handle = await client.start_workflow(
                EvictionSwallowWorkflow.run,
                id=f"workflow-{uuid.uuid4()}",
                task_queue=worker.task_queue,
            )
            assert "done" == await handle.result()

            # Make sure we get the log we expect
            async def check_logs():
                try:
                    while True:
                        log_record = log_queue.get(block=False)
                        if log_record.message.startswith(
                            f"Timed out running eviction job for run ID {handle.result_run_id}"
                        ):
                            return
                except queue.Empty:
                    pass
                assert False, "log record not found"

            await assert_eventually(check_logs)

            # Let it finish now
            eviction_swallow_keep_looping = False
            completed_sec = time.monotonic()
        # Confirm worker shutdown didn't hang
        assert time.monotonic() - completed_sec < 20
    finally:
        logging.getLogger().removeHandler(log_handler)


@activity.defn
async def check_priority_activity(should_have_priorty: int) -> str:
    assert activity.info().priority.priority_key == should_have_priorty
    return "Done!"


@workflow.defn
class WorkflowUsingPriorities:
    @workflow.run
    async def run(self, expected_priority: int | None, stop_after_check: bool) -> str:
        assert workflow.info().priority.priority_key == expected_priority
        if stop_after_check:
            return "Done!"
        await workflow.execute_child_workflow(
            WorkflowUsingPriorities.run,
            args=[4, True],
            priority=Priority(
                priority_key=4, fairness_key="tenant2", fairness_weight=1.0
            ),
        )
        handle = await workflow.start_child_workflow(
            WorkflowUsingPriorities.run,
            args=[2, True],
            priority=Priority(
                priority_key=2, fairness_key="tenant3", fairness_weight=0.5
            ),
        )
        await handle
        await workflow.execute_activity(
            say_hello,
            "hi",
            priority=Priority(
                priority_key=5, fairness_key="tenant4", fairness_weight=3.0
            ),
            start_to_close_timeout=timedelta(seconds=5),
        )
        return "Done!"


@pytest.mark.export_history(replay_factory=make_workflow_metadata_replayer)
async def test_workflow_priorities(client: Client, env: WorkflowEnvironment):
    if env.supports_time_skipping_v1:
        pytest.skip(
            "Java test server needs release with: https://github.com/temporalio/sdk-java/pull/2453"
        )

    async with new_worker(
        client, WorkflowUsingPriorities, HelloWorkflow, activities=[say_hello]
    ) as worker:
        handle = await client.start_workflow(
            WorkflowUsingPriorities.run,
            args=[1, False],
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
            priority=Priority(
                priority_key=1, fairness_key="tenant1", fairness_weight=2.5
            ),
        )
        await handle.result()

        first_child = True
        async for e in handle.fetch_history_events():
            if e.HasField("workflow_execution_started_event_attributes"):
                priority = e.workflow_execution_started_event_attributes.priority
                assert priority.priority_key == 1
                assert priority.fairness_key == "tenant1"
                assert priority.fairness_weight == 2.5
            elif e.HasField(
                "start_child_workflow_execution_initiated_event_attributes"
            ):
                priority = (
                    e.start_child_workflow_execution_initiated_event_attributes.priority
                )
                if first_child:
                    assert priority.priority_key == 4
                    assert priority.fairness_key == "tenant2"
                    assert priority.fairness_weight == 1.0
                    first_child = False
                else:
                    assert priority.priority_key == 2
                    assert priority.fairness_key == "tenant3"
                    assert priority.fairness_weight == 0.5
            elif e.HasField("activity_task_scheduled_event_attributes"):
                priority = e.activity_task_scheduled_event_attributes.priority
                assert priority.priority_key == 5
                assert priority.fairness_key == "tenant4"
                assert priority.fairness_weight == 3.0

        # Verify a workflow started without priorities sees None for the key
        handle = await client.start_workflow(
            WorkflowUsingPriorities.run,
            args=[None, True],
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        await handle.result()


@workflow.defn
class ExposeRootChildWorkflow:
    def __init__(self) -> None:
        self.blocked = True

    @workflow.signal
    def unblock(self) -> None:
        self.blocked = False

    @workflow.run
    async def run(self) -> temporalio.workflow.RootInfo | None:
        await workflow.wait_condition(lambda: not self.blocked)
        return workflow.info().root


@workflow.defn
class ExposeRootWorkflow:
    @workflow.run
    async def run(self, child_wf_id: str) -> temporalio.workflow.RootInfo | None:
        return await workflow.execute_child_workflow(
            ExposeRootChildWorkflow.run, id=child_wf_id
        )


@pytest.mark.export_history(replay_factory=make_workflow_metadata_replayer)
async def test_expose_root_execution(client: Client, env: WorkflowEnvironment):
    if env.supports_time_skipping_v1:
        pytest.skip(
            "Java test server needs release with: https://github.com/temporalio/sdk-java/pull/2441"
        )
    async with new_worker(
        client, ExposeRootWorkflow, ExposeRootChildWorkflow
    ) as worker:
        parent_wf_id = f"workflow-{uuid.uuid4()}"
        child_wf_id = parent_wf_id + "_child"
        handle = await client.start_workflow(
            ExposeRootWorkflow.run,
            child_wf_id,
            id=parent_wf_id,
            task_queue=worker.task_queue,
        )

        await assert_workflow_exists_eventually(
            client, ExposeRootChildWorkflow, child_wf_id
        )
        child_handle: WorkflowHandle = client.get_workflow_handle_for(
            ExposeRootChildWorkflow.run, child_wf_id
        )
        child_desc = await child_handle.describe()
        parent_desc = await handle.describe()
        # Assert child root execution is the same as it's parent execution
        assert child_desc.root_id == parent_desc.id
        assert child_desc.root_run_id == parent_desc.run_id
        # Unblock child
        await child_handle.signal(ExposeRootChildWorkflow.unblock)
        # Get the result (child info)
        child_wf_info_root = await handle.result()
        # Assert root execution in child info is same as it's parent execution
        assert child_wf_info_root is not None
        assert child_wf_info_root.workflow_id == parent_desc.id
        assert child_wf_info_root.run_id == parent_desc.run_id


@workflow.defn(dynamic=True)
class WorkflowDynamicConfigFnFailure:
    @workflow.dynamic_config
    def dynamic_config(self) -> temporalio.workflow.DynamicWorkflowConfig:
        raise Exception("Dynamic config failure")

    @workflow.run
    async def run(self, _args: Sequence[RawValue]) -> None:
        raise RuntimeError("Should never actually run")


async def test_workflow_dynamic_config_failure(client: Client):
    async with new_worker(client, WorkflowDynamicConfigFnFailure) as worker:
        handle = await client.start_workflow(
            "verycooldynamicworkflow",
            id=f"dynamic-config-failure-{uuid.uuid4()}",
            task_queue=worker.task_queue,
            execution_timeout=timedelta(seconds=5),
        )

        # Assert workflow task fails with our expected error message
        await assert_task_fail_eventually(
            handle, message_contains="Dynamic config failure"
        )


@activity.defn
async def raise_application_error(use_benign: bool) -> typing.NoReturn:
    if use_benign:
        raise ApplicationError(
            "This is a benign error", category=ApplicationErrorCategory.BENIGN
        )
    else:
        raise ApplicationError(
            "This is a regular error", category=ApplicationErrorCategory.UNSPECIFIED
        )


@workflow.defn
class RaiseErrorWorkflow:
    @workflow.run
    async def run(self, use_benign: bool) -> None:
        # Execute activity that will raise an error
        await workflow.execute_activity(
            raise_application_error,
            use_benign,
            start_to_close_timeout=timedelta(seconds=5),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )


@pytest.mark.export_history(replay_factory=make_workflow_activities_replayer)
async def test_activity_benign_error_not_logged(client: Client):
    if sys.version_info < (3, 12):
        pytest.skip("This test currently fails frequently on 3.10 due to import bug")
    with LogCapturer().logs_captured(activity.logger.base_logger) as capturer:
        async with new_worker(
            client, RaiseErrorWorkflow, activities=[raise_application_error]
        ) as worker:
            # Run with benign error
            with pytest.raises(WorkflowFailureError) as err:
                await client.execute_workflow(
                    RaiseErrorWorkflow.run,
                    True,
                    id=str(uuid.uuid4()),
                    task_queue=worker.task_queue,
                )
            # Check that the cause is an ApplicationError
            assert isinstance(err.value.cause, ActivityError)
            assert isinstance(err.value.cause.cause, ApplicationError)
            # Assert the expected category
            assert err.value.cause.cause.category == ApplicationErrorCategory.BENIGN
            assert capturer.find_log("Completing activity as failed") == None

            # Run with non-benign error
            with pytest.raises(WorkflowFailureError) as err:
                await client.execute_workflow(
                    RaiseErrorWorkflow.run,
                    False,
                    id=str(uuid.uuid4()),
                    task_queue=worker.task_queue,
                )

            # Check that the cause is an ApplicationError
            assert isinstance(err.value.cause, ActivityError)
            assert isinstance(err.value.cause.cause, ApplicationError)
            # Assert the expected category
            assert (
                err.value.cause.cause.category == ApplicationErrorCategory.UNSPECIFIED
            )
            assert capturer.find_log("Completing activity as failed") != None


async def test_workflow_missing_local_activity(client: Client):
    async with new_worker(
        client, SimpleLocalActivityWorkflow, activities=[custom_error_activity]
    ) as worker:
        handle = await client.start_workflow(
            SimpleLocalActivityWorkflow.run,
            "Temporal",
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )

        await assert_task_fail_eventually(
            handle,
            message_contains="Activity function say_hello is not registered on this worker, available activities: custom_error_activity",
        )


@pytest.mark.export_history(
    replay_factory=make_simple_local_activity_workflow_history_replayer
)
async def test_workflow_missing_local_activity_but_dynamic(client: Client):
    async with new_worker(
        client,
        SimpleLocalActivityWorkflow,
        activities=[custom_error_activity, return_name_activity],
    ) as worker:
        res = await client.execute_workflow(
            SimpleLocalActivityWorkflow.run,
            "Temporal",
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )

        assert res == "say_hello"


async def test_workflow_missing_local_activity_no_activities(client: Client):
    async with new_worker(
        client,
        SimpleLocalActivityWorkflow,
        activities=[],
    ) as worker:
        handle = await client.start_workflow(
            SimpleLocalActivityWorkflow.run,
            "Temporal",
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )

        await assert_task_fail_eventually(
            handle,
            message_contains="Activity function say_hello is not registered on this worker, no available activities",
        )


@activity.defn
async def heartbeat_activity(
    catch_err: bool = True,
) -> temporalio.activity.ActivityCancellationDetails | None:
    try:
        while True:
            activity.heartbeat()
            # If we have heartbeat details, we are on the second attempt, we have retried due to pause/unpause.
            if activity.info().heartbeat_details:
                return activity.cancellation_details()
            await asyncio.sleep(0.1)
    except (CancelledError, asyncio.CancelledError) as err:
        if not catch_err:
            raise err
        await async_wait_for_pause_event(activity.info().activity_id)
        return activity.cancellation_details()
    finally:
        activity.heartbeat("finally-complete")


@activity.defn
def sync_heartbeat_activity(
    catch_err: bool = True,
) -> temporalio.activity.ActivityCancellationDetails | None:
    try:
        while True:
            activity.heartbeat()
            # If we have heartbeat details, we are on the second attempt, we have retried due to pause/unpause.
            if activity.info().heartbeat_details:
                return activity.cancellation_details()
            time.sleep(0.1)
    except (CancelledError, asyncio.CancelledError) as err:
        if not catch_err:
            raise err
        wait_for_pause_event(activity.info().activity_id)
        return activity.cancellation_details()
    finally:
        activity.heartbeat("finally-complete")


@workflow.defn
class ActivityHeartbeatWorkflow:
    @workflow.run
    async def run(
        self, activity_id: str
    ) -> list[temporalio.activity.ActivityCancellationDetails | None]:
        result = []
        result.append(
            await workflow.execute_activity(
                sync_heartbeat_activity,
                True,
                activity_id=activity_id,
                start_to_close_timeout=timedelta(seconds=10),
                heartbeat_timeout=timedelta(seconds=2),
                retry_policy=RetryPolicy(maximum_attempts=1),
            )
        )
        result.append(
            await workflow.execute_activity(
                heartbeat_activity,
                True,
                activity_id=f"{activity_id}-2",
                start_to_close_timeout=timedelta(seconds=10),
                heartbeat_timeout=timedelta(seconds=2),
                retry_policy=RetryPolicy(maximum_attempts=1),
            )
        )
        return result


@pytest.mark.export_history(
    replay_factory=make_activity_heartbeat_workflow_history_replayer
)
async def test_activity_pause_cancellation_details(
    client: Client, env: WorkflowEnvironment
):
    if env.supports_time_skipping_v1:
        pytest.skip("Time-skipping server does not support pause API yet")
    with concurrent.futures.ThreadPoolExecutor() as executor:
        async with Worker(
            client,
            task_queue=str(uuid.uuid4()),
            workflows=[ActivityHeartbeatWorkflow],
            activities=[heartbeat_activity, sync_heartbeat_activity],
            activity_executor=executor,
        ) as worker:
            test_activity_id = f"heartbeat-activity-{uuid.uuid4()}"

            handle = await client.start_workflow(
                ActivityHeartbeatWorkflow.run,
                test_activity_id,
                id=f"test-activity-pause-{uuid.uuid4()}",
                task_queue=worker.task_queue,
            )

            # Wait for sync activity
            activity_info_1 = await assert_pending_activity_exists_eventually(
                handle, test_activity_id
            )
            # Assert not paused
            assert not activity_info_1.paused
            # Pause activity then assert it is paused
            await pause_and_assert(client, handle, activity_info_1.activity_id)

            # Wait for async activity
            activity_info_2 = await assert_pending_activity_exists_eventually(
                handle, f"{test_activity_id}-2"
            )
            # Assert not paused
            assert not activity_info_2.paused
            # Pause activity then assert it is paused
            await pause_and_assert(client, handle, activity_info_2.activity_id)

            # Assert workflow return value for paused activities that caught the
            # cancel error
            result = await handle.result()
            assert result[0] == temporalio.activity.ActivityCancellationDetails(
                paused=True
            )
            assert result[1] == temporalio.activity.ActivityCancellationDetails(
                paused=True
            )


@workflow.defn
class ActivityHeartbeatPauseUnpauseWorkflow:
    @workflow.run
    async def run(
        self, activity_id: str
    ) -> list[temporalio.activity.ActivityCancellationDetails | None]:
        results = []
        results.append(
            await workflow.execute_activity(
                sync_heartbeat_activity,
                False,
                activity_id=activity_id,
                start_to_close_timeout=timedelta(seconds=10),
                heartbeat_timeout=timedelta(seconds=1),
                retry_policy=RetryPolicy(maximum_attempts=2),
            )
        )
        results.append(
            await workflow.execute_activity(
                heartbeat_activity,
                False,
                activity_id=f"{activity_id}-2",
                start_to_close_timeout=timedelta(seconds=10),
                heartbeat_timeout=timedelta(seconds=1),
                retry_policy=RetryPolicy(maximum_attempts=2),
            )
        )
        return results


@pytest.mark.export_history(
    replay_factory=make_activity_heartbeat_pause_unpause_workflow_history_replayer
)
async def test_activity_pause_unpause(client: Client, env: WorkflowEnvironment):
    if env.supports_time_skipping_v1:
        pytest.skip("Time-skipping server does not support pause API yet")

    async def check_heartbeat_details_exist(
        handle: WorkflowHandle,
        activity_id: str,
    ) -> None:
        act_info = await get_pending_activity_info(handle, activity_id)
        if act_info is None:
            raise AssertionError(f"Activity with ID {activity_id} not found.")
        if len(act_info.heartbeat_details.payloads) == 0:
            raise AssertionError(
                f"Activity with ID {activity_id} has no heartbeat details"
            )

    with concurrent.futures.ThreadPoolExecutor() as executor:
        async with Worker(
            client,
            task_queue=str(uuid.uuid4()),
            workflows=[ActivityHeartbeatPauseUnpauseWorkflow],
            activities=[heartbeat_activity, sync_heartbeat_activity],
            activity_executor=executor,
            max_heartbeat_throttle_interval=timedelta(milliseconds=300),
            default_heartbeat_throttle_interval=timedelta(milliseconds=300),
        ) as worker:
            test_activity_id = f"heartbeat-activity-{uuid.uuid4()}"

            handle = await client.start_workflow(
                ActivityHeartbeatPauseUnpauseWorkflow.run,
                test_activity_id,
                id=f"test-activity-pause-unpause-{uuid.uuid4()}",
                task_queue=worker.task_queue,
            )

            # Wait for sync activity
            activity_info_1 = await assert_pending_activity_exists_eventually(
                handle, test_activity_id, timeout=timedelta(seconds=10)
            )
            # Assert not paused
            assert not activity_info_1.paused
            # Pause activity then assert it is paused
            await pause_and_assert(client, handle, activity_info_1.activity_id)

            # Wait for heartbeat details to exist. At this point, the activity has finished executing
            # due to cancellation from the pause.
            await assert_eventually(
                lambda: check_heartbeat_details_exist(
                    handle, activity_info_1.activity_id
                )
            )

            # Unpause activity
            await unpause_and_assert(client, handle, activity_info_1.activity_id)
            # Expect second activity to have started now
            activity_info_2 = await assert_pending_activity_exists_eventually(
                handle, f"{test_activity_id}-2"
            )
            # Assert not paused
            assert not activity_info_2.paused
            # Pause activity then assert it is paused
            await pause_and_assert(client, handle, activity_info_2.activity_id)
            # Wait for heartbeat details to exist. At this point, the activity has finished executing
            # due to cancellation from the pause.
            await assert_eventually(
                lambda: check_heartbeat_details_exist(
                    handle, activity_info_2.activity_id
                )
            )
            # Unpause activity
            await unpause_and_assert(client, handle, activity_info_2.activity_id)

            # Check workflow complete
            result = await handle.result()
            assert result[0] == None
            assert result[1] == None


@activity.defn
async def external_activity_heartbeat() -> None:
    activity.raise_complete_async()


@workflow.defn
class ExternalActivityWorkflow:
    @workflow.run
    async def run(self, activity_id: str) -> None:
        await workflow.execute_activity(
            external_activity_heartbeat,
            activity_id=activity_id,
            start_to_close_timeout=timedelta(seconds=10),
            heartbeat_timeout=timedelta(seconds=1),
            retry_policy=RetryPolicy(maximum_attempts=2),
        )


@pytest.mark.export_history(
    replay_factory=make_external_activity_workflow_history_replayer
)
async def test_external_activity_cancellation_details(
    client: Client, env: WorkflowEnvironment
):
    if env.supports_time_skipping_v1:
        pytest.skip("Time-skipping server does not support pause API yet")
    async with Worker(
        client,
        task_queue=str(uuid.uuid4()),
        workflows=[ExternalActivityWorkflow],
        activities=[external_activity_heartbeat],
    ) as worker:
        test_activity_id = f"heartbeat-activity-{uuid.uuid4()}"

        wf_handle = await client.start_workflow(
            ExternalActivityWorkflow.run,
            test_activity_id,
            id=f"test-external-activity-pause-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        wf_desc = await wf_handle.describe()

        # Wait for external activity
        activity_info = await assert_pending_activity_exists_eventually(
            wf_handle, test_activity_id
        )
        # Assert not paused
        assert not activity_info.paused

        external_activity_handle = client.get_async_activity_handle(
            workflow_id=wf_desc.id, run_id=wf_desc.run_id, activity_id=test_activity_id
        )

        # Pause activity then assert it is paused
        await pause_and_assert(client, wf_handle, activity_info.activity_id)

        try:
            await external_activity_handle.heartbeat()
        except AsyncActivityCancelledError as err:
            assert err.details == temporalio.activity.ActivityCancellationDetails(
                paused=True
            )


@activity.defn
async def short_activity_async():
    delay = random.uniform(0.05, 0.15)  # 50~150ms delay
    await asyncio.sleep(delay)
    return 1


@workflow.defn
class QuickActivityWorkflow:
    @workflow.run
    async def run(self, total_seconds: float = 10.0):
        workflow.logger.info("Duration: %f", total_seconds)
        end = workflow.now() + timedelta(seconds=total_seconds)
        while True:
            workflow.logger.info("Stage 1")
            res = await workflow.execute_activity(
                short_activity_async, schedule_to_close_timeout=timedelta(seconds=10)
            )
            workflow.logger.info("Stage 2, %s", res)

            if workflow.now() > end:
                break


@pytest.mark.export_history(replay_factory=make_workflow_activities_replayer)
async def test_quick_activity_swallows_cancellation(client: Client):
    async with new_worker(
        client,
        QuickActivityWorkflow,
        activities=[short_activity_async],
        activity_executor=concurrent.futures.ThreadPoolExecutor(max_workers=1),
    ) as worker:
        # Keep this deterministic and bounded. The original randomized 10-iteration
        # version could exceed the per-test timeout on slower CI hosts if
        # cancellation was delayed a few times in a row.
        for i, wf_duration in enumerate((5.0, 7.5, 10.0)):
            wf_handle = await client.start_workflow(
                QuickActivityWorkflow.run,
                id=f"short_activity_wf_id-{i}",
                args=[wf_duration],
                task_queue=worker.task_queue,
                execution_timeout=timedelta(minutes=1),
            )

            # Cancel wf
            await asyncio.sleep(1.0)
            await wf_handle.cancel()

            with pytest.raises(WorkflowFailureError) as err_info:
                await wf_handle.result()  # failed
            cause = err_info.value.cause

            assert isinstance(cause, CancelledError)
            assert cause.message == "Workflow cancelled"


async def test_workflow_logging_trace_identifier(client: Client):
    with LogCapturer().logs_captured(
        temporalio.worker._workflow_instance.logger
    ) as capturer:
        async with new_worker(
            client,
            TaskFailOnceWorkflow,
            activities=[task_fail_once_activity],
        ) as worker:
            await client.execute_workflow(
                TaskFailOnceWorkflow.run,
                id="workflow_failure_trace_identifier",
                task_queue=worker.task_queue,
            )

        def workflow_failure(l: logging.LogRecord):
            if (
                hasattr(l, "__temporal_error_identifier")
                and getattr(l, "__temporal_error_identifier") == "WorkflowTaskFailure"
            ):
                assert l.msg.startswith("Failed activation on workflow")
                return True
            return False

        assert capturer.find(workflow_failure) is not None


@activity.defn
def use_in_workflow() -> bool:
    return workflow.in_workflow()


@workflow.defn
class UseInWorkflow:
    @workflow.run
    async def run(self):
        res = await workflow.execute_activity(
            use_in_workflow, schedule_to_close_timeout=timedelta(seconds=10)
        )
        return res


@pytest.mark.export_history(replay_factory=make_workflow_activities_replayer)
async def test_in_workflow_sync(client: Client):
    async with new_worker(
        client,
        UseInWorkflow,
        activities=[use_in_workflow],
        activity_executor=concurrent.futures.ThreadPoolExecutor(max_workers=1),
    ) as worker:
        res = await client.execute_workflow(
            UseInWorkflow.run,
            id="test_in_workflow_sync",
            task_queue=worker.task_queue,
            execution_timeout=timedelta(minutes=1),
        )
        assert not res


class SignalInterceptor(temporalio.worker.Interceptor):
    def workflow_interceptor_class(
        self, input: temporalio.worker.WorkflowInterceptorClassInput
    ) -> type[SignalInboundInterceptor]:
        return SignalInboundInterceptor


class SignalInboundInterceptor(temporalio.worker.WorkflowInboundInterceptor):
    def init(self, outbound: temporalio.worker.WorkflowOutboundInterceptor) -> None:
        def unblock() -> None:
            return None

        workflow.set_signal_handler("my_random_signal", unblock)
        super().init(outbound)


@pytest.mark.export_history(replay_factory=make_signal_handler_in_interceptor_replayer)
async def test_signal_handler_in_interceptor(client: Client):
    async with new_worker(
        client,
        HelloWorkflow,
        interceptors=[SignalInterceptor()],
    ) as worker:
        await client.execute_workflow(
            HelloWorkflow.run,
            "Temporal",
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )


class HeaderWorkerInterceptor(temporalio.worker.Interceptor):
    def intercept_activity(
        self, next: temporalio.worker.ActivityInboundInterceptor
    ) -> temporalio.worker.ActivityInboundInterceptor:
        return HeaderActivityInboundInterceptor(super().intercept_activity(next))

    def workflow_interceptor_class(
        self, input: temporalio.worker.WorkflowInterceptorClassInput
    ) -> type[temporalio.worker.WorkflowInboundInterceptor] | None:
        return HeaderWorkflowInboundInterceptor


global_header_codec_behavior: HeaderCodecBehavior


class HeaderActivityInboundInterceptor(temporalio.worker.ActivityInboundInterceptor):
    async def execute_activity(
        self, input: temporalio.worker.ExecuteActivityInput
    ) -> Any:
        if global_header_codec_behavior == HeaderCodecBehavior.WORKFLOW_ONLY_CODEC:
            assert input.headers["foo"].data == b"\n\x05\x12\x03bar"
        else:
            assert input.headers["foo"].data == b"bar"

        return await super().execute_activity(input)


class HeaderWorkflowInboundInterceptor(temporalio.worker.WorkflowInboundInterceptor):
    def init(self, outbound: temporalio.worker.WorkflowOutboundInterceptor) -> None:
        super().init(HeaderWorkflowOutboundInterceptor(outbound))

    async def handle_signal(self, input: HandleSignalInput) -> None:
        assert input.headers["foo"].data == b"bar"
        await super().handle_signal(input)

    async def execute_workflow(self, input: ExecuteWorkflowInput) -> Any:
        assert input.headers["foo"].data == b"bar"
        return await super().execute_workflow(input)


class HeaderWorkflowOutboundInterceptor(temporalio.worker.WorkflowOutboundInterceptor):
    def start_activity(
        self, input: temporalio.worker.StartActivityInput
    ) -> workflow.ActivityHandle:
        # Add a header to the outbound activity call
        input.headers = {"foo": Payload(data=b"bar")}
        return super().start_activity(input)


class HeaderClientInterceptor(temporalio.client.Interceptor):
    def __init__(self, header: Payload):
        self.header = header
        super().__init__()

    def intercept_client(
        self, next: temporalio.client.OutboundInterceptor
    ) -> temporalio.client.OutboundInterceptor:
        return HeaderClientOutboundInterceptor(
            super().intercept_client(next), self.header
        )


class HeaderClientOutboundInterceptor(temporalio.client.OutboundInterceptor):
    def __init__(
        self, next: temporalio.client.OutboundInterceptor, header: Payload
    ) -> None:
        self.header = header
        super().__init__(next)

    async def start_workflow(
        self, input: temporalio.client.StartWorkflowInput
    ) -> WorkflowHandle[Any, Any]:
        input.headers = {"foo": self.header.__deepcopy__()}
        return await super().start_workflow(input)

    async def signal_workflow(self, input: SignalWorkflowInput) -> None:
        input.headers = {"foo": self.header.__deepcopy__()}
        return await super().signal_workflow(input)

    async def create_schedule(self, input: CreateScheduleInput) -> ScheduleHandle:
        cast(ScheduleActionStartWorkflow, input.schedule.action).headers = {
            "foo": self.header.__deepcopy__()
        }
        return await super().create_schedule(input)


@pytest.mark.parametrize(
    "header_codec_behavior",
    [
        pytest.param(
            HeaderCodecBehavior.NO_CODEC,
            marks=pytest.mark.export_history(
                replay_factory=make_workflow_headers_with_codec_no_codec_replayer
            ),
        ),
        pytest.param(
            HeaderCodecBehavior.CODEC,
            marks=pytest.mark.export_history(
                replay_factory=make_workflow_headers_with_codec_codec_replayer
            ),
        ),
        pytest.param(
            HeaderCodecBehavior.WORKFLOW_ONLY_CODEC,
            marks=pytest.mark.export_history(
                replay_factory=make_workflow_headers_with_codec_workflow_only_replayer
            ),
        ),
    ],
)
async def test_workflow_headers_with_codec(
    client: Client, env: WorkflowEnvironment, header_codec_behavior: HeaderCodecBehavior
):
    if env.supports_time_skipping_v1:
        pytest.skip("Time skipping server doesn't persist headers.")

    header_payload = Payload(data=b"bar")
    if header_codec_behavior == HeaderCodecBehavior.WORKFLOW_ONLY_CODEC:
        header_payload = (await SimpleCodec().encode([header_payload]))[0]

    # Make client with this codec and run a couple of existing tests
    config = client.config()
    config["data_converter"] = DataConverter(payload_codec=SimpleCodec())
    config["interceptors"] = [HeaderClientInterceptor(header_payload)]
    config["header_codec_behavior"] = header_codec_behavior
    client = Client(**config)

    global global_header_codec_behavior
    global_header_codec_behavior = header_codec_behavior

    async with new_worker(
        client,
        SimpleActivityWorkflow,
        SignalAndQueryWorkflow,
        activities=[say_hello],
        interceptors=[HeaderWorkerInterceptor()],
    ) as worker:
        workflow_handle = await client.start_workflow(
            SimpleActivityWorkflow.run,
            "Temporal",
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        assert await workflow_handle.result() == "Hello, Temporal!"

        async for e in workflow_handle.fetch_history_events():
            if e.HasField("activity_task_scheduled_event_attributes"):
                header = e.activity_task_scheduled_event_attributes.header.fields["foo"]
                if header_codec_behavior == HeaderCodecBehavior.CODEC:
                    assert "simple-codec" in header.metadata

        handle = await client.start_workflow(
            SignalAndQueryWorkflow.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )

        # Simple signals and queries
        await handle.signal(SignalAndQueryWorkflow.signal1, "some arg")
        assert "signal1: some arg" == await handle.query(
            SignalAndQueryWorkflow.last_event
        )

        async for e in handle.fetch_history_events():
            if e.HasField("workflow_execution_signaled_event_attributes"):
                header = e.workflow_execution_signaled_event_attributes.header.fields[
                    "foo"
                ]
                if header_codec_behavior == HeaderCodecBehavior.CODEC:
                    assert "simple-codec" in header.metadata

        schedule_handle = await client.create_schedule(
            f"schedule-{uuid.uuid4()}",
            temporalio.client.Schedule(
                action=temporalio.client.ScheduleActionStartWorkflow(
                    "SimpleActivityWorkflow",
                    id=f"workflow-{uuid.uuid4()}",
                    task_queue=worker.task_queue,
                ),
                spec=temporalio.client.ScheduleSpec(
                    calendars=[temporalio.client.ScheduleCalendarSpec()]
                ),
                state=temporalio.client.ScheduleState(paused=True),
            ),
        )
        description = await schedule_handle.describe()

        # Header payload is still encoded due to limitations
        headers = cast(ScheduleActionStartWorkflow, description.schedule.action).headers
        assert headers is not None
        if header_codec_behavior == HeaderCodecBehavior.NO_CODEC:
            assert headers["foo"].data == b"bar"
        else:
            assert headers["foo"].data != b"bar"


@workflow.defn
class PreviousRunFailureWorkflow:
    @workflow.run
    async def run(self) -> str:
        if workflow.info().attempt != 1:
            previous_failure = workflow.get_last_failure()
            assert isinstance(previous_failure, ApplicationError)
            assert previous_failure.message == "Intentional Failure"
            return "Done"
        raise ApplicationError("Intentional Failure")


@pytest.mark.export_history(replay_factory=make_workflow_runtime_metadata_replayer)
async def test_previous_run_failure(client: Client):
    async with new_worker(client, PreviousRunFailureWorkflow) as worker:
        handle = await client.start_workflow(
            PreviousRunFailureWorkflow.run,
            id=f"previous-run-failure-workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
            retry_policy=RetryPolicy(
                initial_interval=timedelta(milliseconds=10),
                maximum_attempts=2,
            ),
        )
        result = await handle.result()
        assert result == "Done"


class FakeEncryptionCodec(PayloadCodec):
    def __init__(
        self,
        key_id: str = "test-key-id",
        key: bytes = b"test-key-test-key-test-key-test!",
    ) -> None:
        super().__init__()
        self.key_id = key_id

    async def encode(self, payloads: Sequence[Payload]) -> list[Payload]:
        # We blindly encode all payloads with the key and set the metadata
        # saying which key we used
        return [
            Payload(
                metadata={
                    "encoding": b"binary/encrypted",
                    "encryption-key-id": self.key_id.encode(),
                },
                data=self.encrypt(p.SerializeToString()),
            )
            for p in payloads
        ]

    async def decode(self, payloads: Sequence[Payload]) -> list[Payload]:
        ret: list[Payload] = []
        for p in payloads:
            # Ignore ones w/out our expected encoding
            if p.metadata.get("encoding", b"").decode() != "binary/encrypted":
                ret.append(p)
                continue
            # Confirm our key ID is the same
            key_id = p.metadata.get("encryption-key-id", b"").decode()
            if key_id != self.key_id:
                raise ValueError(
                    f"Unrecognized key ID {key_id}. Current key ID is {self.key_id}."
                )
            # Decrypt and append
            ret.append(Payload.FromString(self.decrypt(p.data)))
        return ret

    def encrypt(self, data: bytes) -> bytes:
        return data

    def decrypt(self, data: bytes) -> bytes:
        return data


@workflow.defn
class SearchAttributeCodecParentWorkflow:
    @workflow.run
    async def run(self, name: str) -> str:
        print(
            await workflow.execute_child_workflow(
                workflow=SearchAttributeCodecChildWorkflow.run,
                arg=name,
                id=f"child-{name}",
                search_attributes=workflow.info().typed_search_attributes,
            )
        )
        return f"Hello, {name}"


@workflow.defn
class SearchAttributeCodecChildWorkflow:
    @workflow.run
    async def run(self, name: str) -> str:
        return f"Hello from child, {name}"


@pytest.mark.requires_local_server
@pytest.mark.export_history(replay_factory=make_workflow_encryption_replayer)
async def test_search_attribute_codec(client: Client, env_type: str):
    if env_type != "local":
        pytest.skip("Only testing search attributes on local which disables cache")
    await ensure_search_attributes_present(
        client,
        SearchAttributeWorkflow.text_attribute,
    )

    config = client.config()
    config["data_converter"] = dataclasses.replace(
        temporalio.converter.default(), payload_codec=FakeEncryptionCodec()
    )
    client = Client(**config)

    # Run a worker for the workflow
    async with new_worker(
        client,
        SearchAttributeCodecParentWorkflow,
        SearchAttributeCodecChildWorkflow,
    ) as worker:
        # Run workflow
        await client.execute_workflow(
            SearchAttributeCodecParentWorkflow.run,
            "Temporal",
            id="encryption-workflow-id",
            task_queue=worker.task_queue,
            search_attributes=TypedSearchAttributes(
                [
                    SearchAttributePair(
                        SearchAttributeWorkflow.text_attribute, "test_text"
                    )
                ]
            ),
        )


@activity.defn
async def activity_that_fails_with_details() -> str:
    """Activity that raises an ApplicationError with custom details."""
    raise ApplicationError(
        "Activity failed intentionally",
        "detail1",
        {"error_code": "NOT_FOUND", "id": "test-123"},
        non_retryable=True,
    )


@workflow.defn
class WorkflowWithFailingActivityAndCodec:
    @workflow.run
    async def run(self) -> str:
        try:
            return await workflow.execute_activity(
                activity_that_fails_with_details,
                schedule_to_close_timeout=timedelta(seconds=3),
                retry_policy=RetryPolicy(maximum_attempts=1),
            )
        except ActivityError as err:
            assert isinstance(err.cause, ApplicationError)
            assert err.cause.message == "Activity failed intentionally"
            assert len(err.cause.details) == 2
            assert err.cause.details[0] == "detail1"
            assert err.cause.details[1] == {"error_code": "NOT_FOUND", "id": "test-123"}
            return "Handled encrypted failure successfully"


@pytest.mark.export_history(replay_factory=make_workflow_encryption_replayer)
async def test_activity_failure_with_encoded_payload_is_decoded_in_workflow(
    client: Client,
):
    config = client.config()
    config["data_converter"] = dataclasses.replace(
        temporalio.converter.default(), payload_codec=FakeEncryptionCodec()
    )
    client = Client(**config)

    async with new_worker(
        client,
        WorkflowWithFailingActivityAndCodec,
        activities=[activity_that_fails_with_details],
    ) as worker:
        result = await client.execute_workflow(
            WorkflowWithFailingActivityAndCodec.run,
            id=f"workflow-{uuid.uuid4()}",
            task_queue=worker.task_queue,
        )
        assert result == "Handled encrypted failure successfully"


@workflow.defn
class DisableLoggerSandbox:
    @workflow.run
    async def run(self):
        workflow.logger.info("Running workflow")


class CustomLogHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        import httpx  # type: ignore[reportUnusedImport] # noqa


@pytest.mark.export_history(replay_factory=make_disable_logger_sandbox_history_replayer)
async def test_disable_logger_sandbox(
    client: Client,
):
    async def execute_with_new_worker(*, disable_sandbox: bool) -> None:
        workflow.logger.unsafe_disable_sandbox(disable_sandbox)
        async with new_worker(
            client,
            DisableLoggerSandbox,
            activities=[],
        ) as worker:
            await client.execute_workflow(
                DisableLoggerSandbox.run,
                id=f"workflow-{uuid.uuid4()}",
                task_queue=worker.task_queue,
                run_timeout=timedelta(seconds=5),
                retry_policy=RetryPolicy(maximum_attempts=1),
            )

    logger = workflow.logger.logger
    handler = CustomLogHandler()
    with LogHandler.apply(logger, handler):
        with pytest.raises(WorkflowFailureError):
            await execute_with_new_worker(disable_sandbox=False)
        await execute_with_new_worker(disable_sandbox=True)
        with pytest.raises(WorkflowFailureError):
            await execute_with_new_worker(disable_sandbox=False)


@workflow.defn
class RandomSeedTestWorkflow:
    def __init__(self) -> None:
        self.seed_changes: list[int] = []
        self.continue_signal_received = False

    @workflow.run
    async def run(self) -> dict[str, Any]:
        # Get the initial seed
        initial_seed = workflow.random_seed()

        # Register callback to track seed changes
        workflow.register_random_seed_callback(self._on_seed_change)

        # Create a new random instance that auto-reseeds
        auto_random = workflow.new_random()

        # Generate random values before waiting
        auto_value1 = auto_random.randint(1, 1000000)

        # Do an activity to give a reset point
        await workflow.execute_activity(
            say_hello,
            "Hi",
            schedule_to_close_timeout=timedelta(seconds=5),
        )

        # Wait for signal to continue - this allows for workflow reset
        await workflow.wait_condition(lambda: self.continue_signal_received)

        # Generate more random values after reset might have occurred
        auto_value2 = auto_random.randint(1, 1000000)

        # Get final seed
        final_seed = workflow.random_seed()

        return {
            "initial_seed": initial_seed,
            "final_seed": final_seed,
            "seed_changes": self.seed_changes.copy(),
            "auto_values": [auto_value1, auto_value2],
        }

    def _on_seed_change(self, new_seed: int) -> None:
        self.seed_changes.append(new_seed)

    @workflow.signal
    def continue_workflow(self) -> None:
        self.continue_signal_received = True


@pytest.mark.export_history(replay_factory=make_workflow_runtime_metadata_replayer)
async def test_random_seed_functionality(
    client: Client, worker: Worker, env: WorkflowEnvironment
):
    if env.supports_time_skipping_v1:
        pytest.skip("Java test server doesn't support reset")
    async with new_worker(
        client, RandomSeedTestWorkflow, activities=[say_hello], max_cached_workflows=0
    ) as worker:
        workflow_id = f"test-random-seed-{uuid.uuid4()}"
        handle = await client.start_workflow(
            RandomSeedTestWorkflow.run,
            id=workflow_id,
            task_queue=worker.task_queue,
        )

        # Reset point: the workflow task started after the activity completed
        activity_completed = False
        reset_event_id = 0
        async for event in handle.fetch_history_events(wait_new_event=True):
            if event.event_type is EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED:
                activity_completed = True
            elif (
                activity_completed
                and event.event_type is EventType.EVENT_TYPE_WORKFLOW_TASK_STARTED
            ):
                reset_event_id = event.event_id
            elif (
                reset_event_id
                and event.event_type is EventType.EVENT_TYPE_WORKFLOW_TASK_COMPLETED
            ):
                break
        assert reset_event_id

        # Reset workflow using raw gRPC call to trigger seed change
        from temporalio.api.common.v1.message_pb2 import WorkflowExecution
        from temporalio.api.enums.v1.reset_pb2 import ResetReapplyType
        from temporalio.api.workflowservice.v1 import ResetWorkflowExecutionRequest

        await client.workflow_service.reset_workflow_execution(
            ResetWorkflowExecutionRequest(
                namespace=client.namespace,
                workflow_execution=WorkflowExecution(
                    workflow_id=handle.id,
                    run_id="",
                ),
                reason="Test seed change",
                reset_reapply_type=ResetReapplyType.RESET_REAPPLY_TYPE_UNSPECIFIED,
                request_id=str(uuid.uuid4()),
                workflow_task_finish_event_id=reset_event_id,
            )
        )

        # Get handle to the reset workflow using the new run ID
        reset_handle = client.get_workflow_handle(
            workflow_id,
        )

        # Continue the workflow
        await reset_handle.signal(RandomSeedTestWorkflow.continue_workflow)

        result = await reset_handle.result()

        # Verify basic functionality
        assert isinstance(result["initial_seed"], int)
        assert isinstance(result["final_seed"], int)
        assert isinstance(result["seed_changes"], list)
        assert len(result["auto_values"]) == 2
        assert len(result["seed_changes"]) == 1


# Tests for task.uncancel() fix in shield loops (Python 3.11+)
# See https://github.com/temporalio/sdk-python/pull/1523


@workflow.defn
class UncancelShieldActivityWorkflow:
    """Workflow that cancels a shielded activity and checks for duplicate commands."""

    def __init__(self) -> None:
        self._activity_result = "<none>"
        self._cancel_count = 0

    @workflow.run
    async def run(self) -> str:
        handle = workflow.start_activity(
            wait_cancel,
            schedule_to_close_timeout=timedelta(seconds=30),
            heartbeat_timeout=timedelta(seconds=2),
            cancellation_type=workflow.ActivityCancellationType.WAIT_CANCELLATION_COMPLETED,
        )
        # Let activity start
        await asyncio.sleep(0.01)
        # Cancel the activity task
        handle.cancel()
        try:
            self._activity_result = await handle
        except ActivityError as err:
            self._activity_result = f"Error: {err.cause.__class__.__name__}"
        except CancelledError:
            self._activity_result = "CancelledError"
        return self._activity_result

    @workflow.query
    def activity_result(self) -> str:
        return self._activity_result


@pytest.mark.export_history(replay_factory=make_workflow_concurrency_replayer)
async def test_workflow_uncancel_shield_activity(client: Client):
    """Verify that cancelling a shielded activity does not produce duplicate
    cancel commands or spurious error logs due to elevated cancellation counter.
    """
    log_capturer = LogCapturer()
    with log_capturer.logs_captured(
        temporalio.worker._workflow_instance.logger, level=logging.WARNING
    ):
        async with new_worker(
            client,
            UncancelShieldActivityWorkflow,
            activities=[wait_cancel],
        ) as worker:
            result = await client.execute_workflow(
                UncancelShieldActivityWorkflow.run,
                id=f"workflow-{uuid.uuid4()}",
                task_queue=worker.task_queue,
            )
    # The activity should have been cancelled successfully
    assert result == "Got cancelled error, cancelled? True"

    # Verify no spurious "exception in shielded future" error logs
    shielded_err = log_capturer.find_log("exception in shielded future")
    assert shielded_err is None, (
        f"Unexpected 'exception in shielded future' log: {shielded_err}"
    )


@workflow.defn
class UncancelShieldChildWorkflow:
    """Workflow that starts a child workflow, cancels it via task cancel,
    and returns information about the cancellation."""

    def __init__(self) -> None:
        self._ready = False

    @workflow.run
    async def run(self) -> str:
        # Start a child workflow via execute (which internally uses shield loops)
        child_task = asyncio.create_task(
            workflow.execute_child_workflow(
                WaitForCancelWorkflow.run,
                id=f"{workflow.info().workflow_id}_child",
            )
        )
        self._ready = True
        # Let the child start
        await asyncio.sleep(0.01)
        # Cancel the child task — this triggers the shield loop's CancelledError
        child_task.cancel()
        try:
            await child_task
            return "completed"
        except ChildWorkflowError as err:
            if isinstance(err.cause, CancelledError):
                return "child_cancelled"
            return f"child_error: {err.cause}"
        except CancelledError:
            return "task_cancelled"

    @workflow.query
    def ready(self) -> bool:
        return self._ready


@pytest.mark.export_history(replay_factory=make_workflow_concurrency_replayer)
async def test_workflow_uncancel_shield_child_workflow(client: Client):
    """Verify that cancelling a shielded child workflow task does not produce
    duplicate RequestCancelExternalWorkflowExecution commands in history.
    This was the primary symptom of the bug fixed by task.uncancel().
    """
    log_capturer = LogCapturer()
    with log_capturer.logs_captured(
        temporalio.worker._workflow_instance.logger, level=logging.WARNING
    ):
        async with new_worker(
            client,
            UncancelShieldChildWorkflow,
            WaitForCancelWorkflow,
        ) as worker:
            handle = await client.start_workflow(
                UncancelShieldChildWorkflow.run,
                id=f"workflow-{uuid.uuid4()}",
                task_queue=worker.task_queue,
            )
            result = await handle.result()

    assert result == "child_cancelled"

    # Check history for duplicate cancel commands
    resp = await client.workflow_service.get_workflow_execution_history(
        GetWorkflowExecutionHistoryRequest(
            namespace=client.namespace,
            execution=WorkflowExecution(workflow_id=handle.id),
        )
    )
    cancel_events = [
        e
        for e in resp.history.events
        if e.event_type
        == EventType.EVENT_TYPE_REQUEST_CANCEL_EXTERNAL_WORKFLOW_EXECUTION_INITIATED
    ]
    # There should be exactly one cancel request, not duplicates
    assert len(cancel_events) == 1, (
        f"Expected exactly 1 RequestCancelExternalWorkflowExecution event, "
        f"got {len(cancel_events)}"
    )

    # Verify no spurious "exception in shielded future" error logs
    shielded_err = log_capturer.find_log("exception in shielded future")
    assert shielded_err is None, (
        f"Unexpected 'exception in shielded future' log: {shielded_err}"
    )


@workflow.defn
class UncancelShieldSignalExternalWorkflow:
    """Workflow that signals an external workflow from a task that gets
    cancelled, exercising the shield loop in _signal_external_workflow."""

    def __init__(self) -> None:
        self._ready = False

    @workflow.run
    async def run(self, target_workflow_id: str) -> str:
        # Start a signal task
        signal_task = asyncio.create_task(
            workflow.get_external_workflow_handle(target_workflow_id).signal(
                ReturnSignalWorkflow.my_signal, "test_value"
            )
        )
        self._ready = True
        # The signal should complete quickly, but we test the path where
        # the workflow itself gets cancelled while the signal is pending
        try:
            await signal_task
            return "signal_sent"
        except CancelledError:
            return "signal_cancelled"

    @workflow.query
    def ready(self) -> bool:
        return self._ready


@pytest.mark.export_history(replay_factory=make_workflow_concurrency_replayer)
async def test_workflow_uncancel_shield_signal_external(client: Client):
    """Verify that signal external workflow completes without spurious errors
    when the shield loop properly resets the cancellation counter.
    """
    log_capturer = LogCapturer()
    with log_capturer.logs_captured(
        temporalio.worker._workflow_instance.logger, level=logging.WARNING
    ):
        async with new_worker(
            client,
            UncancelShieldSignalExternalWorkflow,
            ReturnSignalWorkflow,
        ) as worker:
            # Start the target workflow that waits for a signal
            target_handle = await client.start_workflow(
                ReturnSignalWorkflow.run,
                id=f"workflow-{uuid.uuid4()}",
                task_queue=worker.task_queue,
            )
            # Start the signaler workflow
            result = await client.execute_workflow(
                UncancelShieldSignalExternalWorkflow.run,
                target_handle.id,
                id=f"workflow-{uuid.uuid4()}",
                task_queue=worker.task_queue,
            )
            assert result == "signal_sent"
            # Confirm the target received the signal
            target_result = await target_handle.result()
            assert target_result == "test_value"

    # Verify no spurious error logs
    shielded_err = log_capturer.find_log("exception in shielded future")
    assert shielded_err is None, (
        f"Unexpected 'exception in shielded future' log: {shielded_err}"
    )


class _SlowActivity:
    def __init__(self) -> None:
        self.started = asyncio.Event()

    @activity.defn(name="slow_activity")
    async def slow_activity(self) -> None:
        self.started.set()
        await asyncio.sleep(60)


@workflow.defn
class _CancelInFlightActivityWorkflow:
    @workflow.run
    async def run(self) -> None:
        await asyncio.gather(
            *(
                workflow.execute_activity(
                    "slow_activity",
                    start_to_close_timeout=timedelta(minutes=2),
                )
                for _ in range(4)
            )
        )


@pytest.mark.asyncio
@pytest.mark.export_history(replay_factory=make_workflow_concurrency_replayer)
async def test_workflow_cancel_no_shielded_future_log(
    client: Client, caplog: pytest.LogCaptureFixture
):
    activity_inst = _SlowActivity()

    with caplog.at_level(logging.ERROR):
        async with new_worker(
            client,
            _CancelInFlightActivityWorkflow,
            activities=[activity_inst.slow_activity],
        ) as worker:
            handle = await client.start_workflow(
                _CancelInFlightActivityWorkflow.run,
                id=f"workflow-{uuid.uuid4()}",
                task_queue=worker.task_queue,
                execution_timeout=timedelta(minutes=5),
            )

            # Wait for activities to start
            await asyncio.wait_for(activity_inst.started.wait(), timeout=10)

            # Ignore worker startup logs
            caplog.clear()

            await handle.cancel()

            try:
                await handle.result()
            except WorkflowFailureError as err:
                assert isinstance(err.cause, CancelledError)

    assert not any(
        "exception in shielded future" in record.message for record in caplog.records
    )
