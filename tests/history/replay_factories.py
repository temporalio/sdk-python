"""Explicit replay configurations for the SDK's integration tests.

Imports are deferred because test modules refer to these factories in markers.
Registrations are grouped only where the replay configuration is shared.
"""

import temporalio.converter
import temporalio.worker


def workflow_observation() -> temporalio.worker.Replayer:
    from tests.worker import test_workflow as w

    return temporalio.worker.Replayer(
        workflows=[
            w.InfoWorkflow,
            w.HistoryInfoWorkflow,
            w.SignalAndQueryHandlersWorkflow,
            w.SignalAndQueryErrorsWorkflow,
            w.SignalAndQueryOldDynamicStyleWorkflow,
            w.SignalAndQueryHandlersOldDynamicStyleWorkflow,
            w.BadSignalParamWorkflow,
            w.TaskSchedulingWorkflow,
            w.QueriesDoingBadThingsWorkflow,
        ]
    )


def workflow_cancellation() -> temporalio.worker.Replayer:
    from tests.worker import test_workflow as w

    return temporalio.worker.Replayer(
        workflows=[
            w.CancelActivityWorkflow,
            w.CancelReasonWorkflow,
            w.ChildCancelReasonWorkflow,
            w.ExternalCancelReasonWorkflow,
            w.CancelReasonReporter,
            w.TrapCancelWorkflow,
            w.LongSleepWorkflow,
        ]
    )


def workflow_children() -> temporalio.worker.Replayer:
    from tests.worker import test_workflow as w

    return temporalio.worker.Replayer(
        workflows=[
            w.UncaughtCancelWorkflow,
            w.CancelChildWorkflow,
            w.WaitForCancelWorkflow,
            w.CancelDuringChildStartWorkflow,
            w.LongSleepWorkflow,
            w.ChildAlreadyStartedWorkflow,
        ]
    )


def workflow_external() -> temporalio.worker.Replayer:
    from tests.helpers.cache_eviction import WaitForeverWorkflow
    from tests.worker import test_workflow as w

    return temporalio.worker.Replayer(
        workflows=[
            w.CancelExternalWorkflow,
            w.CancelExternalStopWaitingWorkflow,
            w.CancelExternalThenCleanUpWorkflow,
            w.TrapCancelWorkflow,
            WaitForeverWorkflow,
            w.SignalExternalWorkflow,
            w.ReturnSignalWorkflow,
        ]
    )


def workflow_concurrency() -> temporalio.worker.Replayer:
    from tests.worker import test_workflow as w

    return temporalio.worker.Replayer(
        workflows=[
            w.MultiCancelWorkflow,
            w.WaitForCancelWorkflow,
            w.CancelUnsentWorkflow,
            w.LongSleepWorkflow,
            w.UncancelShieldActivityWorkflow,
            w.UncancelShieldChildWorkflow,
            w.UncancelShieldSignalExternalWorkflow,
            w.ReturnSignalWorkflow,
            w._CancelInFlightActivityWorkflow,
        ]
    )


def workflow_data() -> temporalio.worker.Replayer:
    from tests.worker import test_workflow as w

    return temporalio.worker.Replayer(
        workflows=[
            w.DataClassTypedWorkflow,
            w.TypedConfigWorkflow,
            w.FailUntilAttemptWorkflow,
            w.OptionalParamWorkflow,
            w.ManualResultTypeWorkflow,
            w.WorkflowAnnotatedWithSelf,
        ]
    )


def workflow_metadata() -> temporalio.worker.Replayer:
    from tests.worker import test_workflow as w

    return temporalio.worker.Replayer(
        workflows=[
            w.SearchAttributeWorkflow,
            w.NoSearchAttributesWorkflow,
            w.MemoWorkflow,
            w.WorkflowUsingPriorities,
            w.HelloWorkflow,
            w.ExposeRootWorkflow,
            w.ExposeRootChildWorkflow,
        ]
    )


def workflow_activities() -> temporalio.worker.Replayer:
    from tests.worker import test_workflow as w

    return temporalio.worker.Replayer(
        workflows=[
            w.LocalActivityBackoffWorkflow,
            w.LocalActivityBackoffCancelWorkflow,
            w.ActivityCallableClassWorkflow,
            w.ActivityMethodWorkflow,
            w.ActivitiesWithRetryDelayWorkflow,
            w.RaiseErrorWorkflow,
            w.QuickActivityWorkflow,
            w.UseInWorkflow,
        ]
    )


def workflow_timeouts() -> temporalio.worker.Replayer:
    from tests.worker import test_workflow as w

    return temporalio.worker.Replayer(
        workflows=[
            w.WaitConditionTimeoutWorkflow,
            w.HelloWorkflowWithQuery,
            w.TypedHandleWorkflow,
            w.TimeoutSupportWorkflow,
            w.CancelWorkflowSleepTaskWorkflow,
            w.TimeoutErrorWorkflow,
            w.QueryAffectConditionWorkflow,
        ]
    )


def workflow_timers() -> temporalio.worker.Replayer:
    from tests.worker import test_workflow as w

    return temporalio.worker.Replayer(
        workflows=[
            w.WorkflowSleepWorkflow,
            w.ConcurrentSleepsWorkflow,
            w.WaitConditionThenSleepWorkflow,
            w.AsCompletedWorkflow,
            w.WaitWorkflow,
            w.InWorkflowUtilWorkflow,
            w.LoopIsRunningWorkflow,
        ]
    )


def workflow_updates() -> temporalio.worker.Replayer:
    from tests.worker import test_workflow as w

    return temporalio.worker.Replayer(
        workflows=[
            w.UpdateHandlersWorkflow,
            w.ConditionEvaluationWorkflow,
            w.AsyncUpdateValidatorDynamicWorkflow,
            w.UpdateRespectsFirstExecutionRunIdWorkflow,
            w.ImmediatelyCompleteUpdateAndWorkflow,
            w.UpdateSeparateHandleWorkflow,
            w.UpdateTimeoutOrCancelWorkflow,
        ]
    )


def workflow_update_completion() -> temporalio.worker.Replayer:
    from tests.worker import test_workflow as w

    return temporalio.worker.Replayer(
        workflows=[
            w.CurrentUpdateWorkflow,
            w.UnfinishedHandlersWarningsWorkflow,
            w.IDConflictWorkflow,
            w.IDConflictContinueAsNewWorkflow,
            w.UpdateCompletionIsHonoredWhenAfterWorkflowReturn1Workflow,
            w.UpdateCompletionIsHonoredWhenAfterWorkflowReturnWorkflow2,
            w.TimerStartedAfterWorkflowCompletionWorkflow,
            w.WorkflowRunSeesWorkflowInitWorkflow,
        ]
    )


def workflow_patching() -> temporalio.worker.Replayer:
    from tests.worker import test_workflow as w

    return temporalio.worker.Replayer(
        workflows=[
            w.PatchMemoizedWorkflowPatched,
            w.PatchActivationWorkflow,
            w.PatchActivationDeprecateWorkflow,
            w.PatchActivationRolloutWorkflow,
            w.UUIDWorkflow,
            w.UUID7Workflow,
        ]
    )


def workflow_failures() -> temporalio.worker.Replayer:
    from tests.worker import test_workflow as w

    return temporalio.worker.Replayer(
        workflows=[
            w.FailOnBadPydanticInputWorkflow,
            w.FailOnBadInputWorkflow,
        ]
    )


def workflow_ordering() -> temporalio.worker.Replayer:
    from tests.worker import test_workflow as w

    return temporalio.worker.Replayer(
        workflows=[
            w.SignalsActivitiesTimersUpdatesTracingWorkflow,
            w.ActivityAndSignalsWhileWorkflowDown,
        ]
    )


def workflow_dynamic() -> temporalio.worker.Replayer:
    from tests.worker import test_workflow as w

    return temporalio.worker.Replayer(workflows=[w.DynamicWorkflow])


def workflow_runtime_metadata() -> temporalio.worker.Replayer:
    from tests.worker import test_workflow as w

    return temporalio.worker.Replayer(
        workflows=[
            w.CustomMetricsWorkflow,
            w.UserMetadataWorkflow,
            w.PreviousRunFailureWorkflow,
            w.RandomSeedTestWorkflow,
        ]
    )


def workflow_custom_runner() -> temporalio.worker.Replayer:
    from tests.worker import test_workflow as w

    return temporalio.worker.Replayer(
        workflows=[w.HelloWorkflow], workflow_runner=w.CustomWorkflowRunner()
    )


def workflow_codecs() -> temporalio.worker.Replayer:
    from tests.worker import test_workflow as w

    return temporalio.worker.Replayer(
        workflows=[
            w.SignalAndQueryWorkflow,
            w.SignalAndQueryErrorsWorkflow,
            w.SimpleActivityWorkflow,
            w.UpdateHandlersWorkflow,
        ],
        data_converter=temporalio.converter.DataConverter(
            payload_codec=w.SimpleCodec()
        ),
    )


def workflow_passthrough() -> temporalio.worker.Replayer:
    from tests.worker import test_workflow as w

    return temporalio.worker.Replayer(
        workflows=[w.SimpleActivityWorkflow, w.MemoDecodingWorkflow],
        data_converter=temporalio.converter.DataConverter(
            payload_codec=w.PassThroughCodec()
        ),
    )


def workflow_failure_converter() -> temporalio.worker.Replayer:
    from tests.worker import test_workflow as w

    return temporalio.worker.Replayer(
        workflows=[w.CustomErrorWorkflow],
        data_converter=temporalio.converter.DataConverter(
            failure_converter_class=w.CustomFailureConverter
        ),
    )


def workflow_conversion_errors() -> temporalio.worker.Replayer:
    from tests.worker import test_workflow as w

    return temporalio.worker.Replayer(
        workflows=[
            w.ExceptionRaisingConverterWorkflow,
            w.ActivityOutboundConversionFailureWorkflow,
        ],
        data_converter=temporalio.converter.DataConverter(
            payload_converter_class=w.ExceptionRaisingPayloadConverter
        ),
    )


def workflow_encryption() -> temporalio.worker.Replayer:
    from tests.worker import test_workflow as w

    return temporalio.worker.Replayer(
        workflows=[
            w.SearchAttributeCodecParentWorkflow,
            w.SearchAttributeCodecChildWorkflow,
            w.WorkflowWithFailingActivityAndCodec,
        ],
        data_converter=temporalio.converter.DataConverter(
            payload_codec=w.FakeEncryptionCodec()
        ),
    )


def event_group_labels() -> temporalio.worker.Replayer:
    from tests.worker import test_event_groups as e

    return temporalio.worker.Replayer(
        workflows=[
            e.UserProvidedIdsWorkflow,
            e.LabelPayloadWorkflow,
            e.AggregationWorkflow,
            e.EmptyIdAndLabelWorkflow,
        ]
    )


def event_group_scopes() -> temporalio.worker.Replayer:
    from tests.worker import test_event_groups as e

    return temporalio.worker.Replayer(
        workflows=[
            e.ScopeBaselineWorkflow,
            e.NoopChildWorkflow,
            e.NestedScopesWorkflow,
            e.ReenteredScopeWorkflow,
            e.ConcurrentScopesWorkflow,
            e.DetachedTaskScopeWorkflow,
            e.OutsiderTaskScopeWorkflow,
            e.ThrowingScopeWorkflow,
        ]
    )


def event_group_converter() -> temporalio.worker.Replayer:
    from tests.worker import test_event_groups as e

    return temporalio.worker.Replayer(
        workflows=[e.LabelPayloadWorkflow],
        data_converter=temporalio.converter.DataConverter(
            payload_converter_class=e._CustomPayloadConverter
        ),
    )


def event_group_codec() -> temporalio.worker.Replayer:
    from tests.worker import test_event_groups as e

    return temporalio.worker.Replayer(
        workflows=[e.LabelPayloadWorkflow],
        data_converter=temporalio.converter.DataConverter(
            payload_codec=e._WrappingPayloadCodec()
        ),
    )


def event_group_handlers() -> temporalio.worker.Replayer:
    from tests.worker import test_event_groups as e

    return temporalio.worker.Replayer(
        workflows=[
            e.StaticSignalHandlerWorkflow,
            e.RuntimeSignalHandlerWorkflow,
            e.BufferedSignalWorkflow,
            e.CatchAllSignalWorkflow,
            e.StaticUpdateHandlerWorkflow,
            e.RuntimeUpdateHandlerWorkflow,
            e.CatchAllUpdateWorkflow,
        ]
    )


def event_group_activities() -> temporalio.worker.Replayer:
    from tests.worker import test_event_groups as e

    return temporalio.worker.Replayer(
        workflows=[
            e.TimerCommandsWorkflow,
            e.AsyncioTimerCommandsWorkflow,
            e.ActivityCommandsWorkflow,
            e.LocalActivityCommandsWorkflow,
        ]
    )


def event_group_workflows() -> temporalio.worker.Replayer:
    from tests.worker import test_event_groups as e

    return temporalio.worker.Replayer(
        workflows=[
            e.ChildWorkflowCommandsWorkflow,
            e.NoopChildWorkflow,
            e.SleepChildWorkflow,
            e.ExternalWorkflowCommandsWorkflow,
            e.ChildWorkflowSignalCommandsWorkflow,
            e.WaitForSignalChildWorkflow,
            e.ContinueAsNewCommandsWorkflow,
        ]
    )


def event_group_metadata() -> temporalio.worker.Replayer:
    from tests.worker import test_event_groups as e

    return temporalio.worker.Replayer(workflows=[e.MetadataCommandsWorkflow])


def event_group_nexus() -> temporalio.worker.Replayer:
    from tests.worker import test_event_groups as e

    return temporalio.worker.Replayer(workflows=[e.NexusCommandsWorkflow])


def update_with_start() -> temporalio.worker.Replayer:
    from tests.worker import test_update_with_start as u

    return temporalio.worker.Replayer(workflows=[u.WorkflowForUpdateWithStartTest])


def update_start_payloads() -> temporalio.worker.Replayer:
    from tests.worker import test_update_with_start as u

    return temporalio.worker.Replayer(
        workflows=[
            u.WorkflowCanReturnDataClass,
            u.NoParamWorkflow,
            u.OneParamWorkflow,
            u.TwoParamWorkflow,
        ]
    )


def update_attachment() -> temporalio.worker.Replayer:
    from tests.worker import test_update_with_start as u

    return temporalio.worker.Replayer(workflows=[u.WorkflowWithUpdate])


def update_interceptor() -> temporalio.worker.Replayer:
    from tests.worker import test_update_with_start as u

    return temporalio.worker.Replayer(workflows=[u.UpdateWithStartInterceptorWorkflow])


def kitchen_sink() -> temporalio.worker.Replayer:
    from tests.helpers.worker import KitchenSinkWorkflow

    return temporalio.worker.Replayer(workflows=[KitchenSinkWorkflow])


def activity_workflows() -> temporalio.worker.Replayer:
    from tests.helpers.worker import KitchenSinkWorkflow
    from tests.worker import test_activity as a

    return temporalio.worker.Replayer(
        workflows=[
            KitchenSinkWorkflow,
            a.CancelOnWorkerShutdownWorkflow,
            a.LocalActivityWithoutScheduleToCloseWorkflow,
            a.LocalActivityWithNoRemoteActivitiesWorkflow,
        ]
    )


def client_visibility() -> temporalio.worker.Replayer:
    from tests import test_client as c

    return temporalio.worker.Replayer(
        workflows=[c.ListableWorkflow, c.CountableWorkflow]
    )


def workflow_locks() -> temporalio.worker.Replayer:
    from tests.worker import test_workflow as w

    return temporalio.worker.Replayer(
        workflows=[
            w.CoroutinesUseLockOrSemaphoreWorkflow,
            w.HandlerCoroutinesUseLockOrSemaphoreWorkflow,
        ]
    )


def workflow_signal_completion() -> temporalio.worker.Replayer:
    from tests.worker import test_workflow as w

    return temporalio.worker.Replayer(
        workflows=[
            w.FirstCompletionCommandIsHonoredWorkflow,
            w.FirstCompletionCommandIsHonoredSignalWaitWorkflow,
        ]
    )


def datetime_sandboxed() -> temporalio.worker.Replayer:
    from tests.worker import test_workflow_flags as f

    return temporalio.worker.Replayer(
        workflows=[
            f.DatetimeArgumentWorkflow,
            f.DatetimeListWorkflow,
            f.DatetimeDataclassWorkflow,
        ],
        workflow_failure_exception_types=[Exception],
    )


def datetime_passthrough() -> temporalio.worker.Replayer:
    import temporalio.worker.workflow_sandbox
    from tests.worker import test_workflow_flags as f

    restrictions = temporalio.worker.workflow_sandbox.SandboxRestrictions.default.with_passthrough_modules(
        f.__name__
    )
    return temporalio.worker.Replayer(
        workflows=[
            f.DatetimeArgumentWorkflow,
            f.DatetimeListWorkflow,
            f.DatetimeDataclassWorkflow,
        ],
        workflow_runner=temporalio.worker.workflow_sandbox.SandboxedWorkflowRunner(
            restrictions
        ),
        workflow_failure_exception_types=[Exception],
    )


def datetime_unsandboxed() -> temporalio.worker.Replayer:
    from tests.worker import test_workflow_flags as f

    return temporalio.worker.Replayer(
        workflows=[
            f.DatetimeArgumentWorkflow,
            f.DatetimeListWorkflow,
            f.DatetimeDataclassWorkflow,
        ],
        workflow_runner=temporalio.worker.UnsandboxedWorkflowRunner(),
        workflow_failure_exception_types=[Exception],
    )


def datetime_signals() -> temporalio.worker.Replayer:
    from tests.worker import test_workflow_flags as f

    return temporalio.worker.Replayer(workflows=[f.DatetimeSignalWorkflow])


def datetime_memo() -> temporalio.worker.Replayer:
    from tests.worker import test_workflow_flags as f

    return temporalio.worker.Replayer(
        workflows=[f.DatetimeMemoWorkflow], workflow_failure_exception_types=[Exception]
    )


def datetime_queries() -> temporalio.worker.Replayer:
    from tests.worker import test_workflow_flags as f

    return temporalio.worker.Replayer(workflows=[f.DatetimeQueryWorkflow])


def worker_lifecycle() -> temporalio.worker.Replayer:
    from tests.worker import test_worker as w

    return temporalio.worker.Replayer(
        workflows=[
            w.WaitOnSignalWorkflow,
            w.SimpleWorkflow,
            w.CustomSlotSupplierWorkflow,
            w.HeartbeatingFanOutWorkflow,
            w.TestClientUpdateWorkflow,
        ]
    )
