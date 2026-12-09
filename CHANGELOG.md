<!--
High-level release notes, loosely based on Keep a Changelog.
For user-facing PR changes, add Markdown fragments under changelog/<category>/.
See changelog/README.md for categories and whimsical filename examples.
This file contains assembled releases only.
-->

# Changelog

## [1.38.0] - 2026-12-08

### Added

- Add `by_alias` to `temporalio.contrib.pydantic.ToJsonOptions` (default `True`) so a converter can serialize Pydantic fields under their names instead of their aliases, restoring round-trips for models whose fields set `serialization_alias` without an alias that validation accepts.

- Add `@temporal_operation(dynamic=True)` for one unnamed Nexus operation fallback per service. The handler and inbound interceptors receive raw `temporalio.common.RawValue` input, reusing Temporal start, result, and cancellation behavior.

- Add Local Activity task metadata for experimental Stream Producers.

- `@temporal_operation` handlers can return a typed payload directly to complete a Nexus Operation synchronously. Explicit `TemporalOperationResult` values continue to support synchronous and asynchronous completion.

- `TLSConfig.verification_server_name` now also accepts a sequence of names. The server certificate is accepted if it is valid for any one of them, for targets whose servers present different certificate names (for example, regional servers behind one global address). Requires `server_root_ca_cert`.

- Add `temporalio.contrib.aws.secrets_manager`, an experimental envconfig extension that loads client credentials (API key or TLS) from AWS Secrets Manager based on secret IDs configured under `profile.<profile>.ext.aws_secrets_manager` in the config file or `TEMPORAL_EXT_AWS_SECRETS_MANAGER_*` environment variables. Fetching directly from AWS (without the Lambda extension) requires the new `boto3` extra.
- Lambda workers can load client credentials from AWS Secrets Manager: `run_worker` now loads client config with the `temporalio.contrib.aws.secrets_manager` extension, so the API key and TLS cert/key/CA can be configured as secret IDs via `TEMPORAL_EXT_AWS_SECRETS_MANAGER_*` environment variables or `profile.<profile>.ext.aws_secrets_manager` in the config file.

- Added time skipping for schedules, through `Client.create_schedule`, `TimeSkipper` and the time-skipping V2 test environment.

### Changed

- Workflow and Activity tasks that fail because of external storage now report the `EXTERNAL_STORAGE_FAILURE` cause, are counted with `failure_reason="ExternalStorageError"`, and fail with an application failure of type `ExternalStorageError` whose cause is the driver's error.
- External storage failures, including TMPRL1105 and TMPRL1106, now raise an `ExternalStorageError`, a `TemporalError` whose `cause` is the original error, instead of the original error. This includes an `ApplicationError` raised by a storage driver.
- A non-retryable `ApplicationError` raised while a worker handles a workflow activation, such as by a storage driver, fails the workflow task again instead of failing the workflow, as it did before external storage was added.

- Core: TLS now uses AWS-LC and prefers `X25519MLKEM768` hybrid post-quantum key exchange, with classical fallback for compatibility. Building an SDK's native bridge from source requires a native C/C++ toolchain; prebuilt SDK packages do not require these build tools.
- Core: New Core workflow compatibility flags become eligible for automatic adoption at their target Core release, normally the next minor release after introduction. Patch releases do not advance eligibility. New flags are recorded only when a workflow adopts the behavior they control. Build-time opt-ins still apply, and replay honors flags already recorded in history.

- Core: The error logged when worker shutdown times out waiting for slots to be released now names the task queue and how many workflow, activity, and local activity slots were still held.

### :boom: Breaking Changes

- **Experimental**: `@temporalio.nexus.temporal_operation` handlers no longer receive `ctx`: start handlers take `(self, client, input)`, and typed cancel overrides take `(self, options)`.
- `TemporalStartOperationContext` and `TemporalCancelOperationContext` are removed. Read `service`, `operation`, and `request_id` from `temporalio.nexus.info()`, and task cancellation from `temporalio.nexus.task_cancellation()`.
- To read incoming Nexus headers, use `input.ctx.headers` in a `NexusOperationInboundInterceptor`.

- The workflow sandbox now raises `RestrictedWorkflowAccessError` when workflow code calls `asyncio.as_completed()` or `asyncio.wait()`, instead of only warning. Use the deterministic `workflow.as_completed()` and `workflow.wait()` instead.

- The built-in `__temporal_workflow_metadata` query may now result in failures if a worker's custom payload converter does not pass `RawValue` payloads through unchanged, as required by `PayloadConverter.to_payloads`. Converters built on `CompositePayloadConverter`, including `DefaultPayloadConverter` and the Pydantic converter, already support this behavior and require no changes.

- **Experimental**: The third type argument of `temporalio.nexus.TemporalOperationStartHandlerFunc` is now the start method's whole return type instead of its payload type. Write `TemporalOperationStartHandlerFunc[MyService, MyInput, TemporalOperationResult[MyOutput]]` for a handler that returns a wrapper, or `TemporalOperationStartHandlerFunc[MyService, MyInput, MyOutput]` for one that returns its payload directly.

### Fixed

- Core: Task polls now measure the 60-second grace for non-retryable errors from the first such error, not from the start of the poll. An error ending a long poll no longer stops the worker at once.
- Core: Avoid an extra task poll when shutdown races with a task slot becoming available.
- Core: A cancellation request for an already terminated Child Workflow no longer fails the parent Workflow Task.
- Core: Canceling an external Workflow Signal whose delivery has already failed no longer fails the sending Workflow Task.
- Core: Cancelling a child workflow after it has continued-as-new now requests cancellation of the child's latest run rather than the original run, so the cancellation takes effect.

- The built-in `__temporal_workflow_metadata` query now encodes its result with the default payload converter, allowing the UI and CLI to read workflow metadata even when the worker's payload converter cannot serialize protobuf. The configured payload codec still applies.

- `WorkflowHandle.describe()` no longer raises `ValueError` for a paused workflow; `WorkflowExecutionStatus` now includes `PAUSED`.

- **Experimental**: Standalone Nexus operations started with `USE_EXISTING` now attach `completion_callbacks` to an already-running operation instead of silently dropping them.

- Core: A failed History fetch for an uncached legacy query no longer sends its token to the Workflow Task failure RPC, which the server rejects.
- Core: Replayed Local Activity timeouts now report an Activity failure with the timeout as its cause, matching live execution.
- Core: With `WorkflowErrorType::Nondeterminism` in `workflow_failure_errors`, a workflow that lang fails for nondeterminism during replay now fails once, with lang's failure, and the completion has only that `FailWorkflowExecution` command. Previously, the next event in history could replace that failure with a nondeterminism error from Core, or add a second terminal command after it, which the server refused, so the workflow task timed out and later attempts failed it without failing the workflow. A nondeterminism error that Core finds during replay no longer sends lang's commands of the replayed task, such as its `CompleteWorkflowExecution`, next to Core's fail command.
- Core: When configured to fail workflows on nondeterminism, report the failure even if replay still needs more history pages.
- Core: Calling into a worker after its shutdown has been finalized, such as completing or heartbeating an activity that finishes late, now returns an error instead of aborting the process.
- Core: Workflow task heartbeats sent while a Local Activity runs now report the Workflow's versioning behavior instead of the worker's default. Previously, a Pinned Workflow on a worker defaulting to Auto-Upgrade could be moved to a new Worker Deployment Version and fail with a nondeterminism error.

- **Experimental**: Exiting a `WorkflowStreamClient` context manager no longer swallows a cancellation of the task running the exit, so an Activity that publishes through it stops when cancelled, such as on worker shutdown.

- External storage now applies to headers when `header_codec_behavior` does not codec-encode them, so large headers are offloaded and stored header references are retrieved.

## [1.37.0] - 2026-11-24

### Added

- Core: SDK bridges can opt in at build time to preserving workflow task boundaries during replay, for new workflows only. The mode is recorded on the first successful task completion and defaults to off. Core handles tasks with no activation jobs internally, without polling workflow routines; see [Disabling chunking](../../arch_docs/workflow_task_chunking.md#disabling-chunking).

- Core: Cloud API bindings support v0.27.0, including user group memberships, projects, project-scoped custom roles, and caller rate limit operations.
- Core: Low-level Operator Service calls support namespace soft deletion, restoration, and restore progress queries.

- Experimental: external storage store and select contexts now have an optional `namespace` holding the namespace of the client or worker performing the operation.

### Changed

- **Experimental**: `workflow.signal_with_start_workflow` now defaults an omitted task queue to the caller's task queue.

- Experimental: the S3 and GCS storage drivers now write payloads stored without a target under `v0/ns/{namespace}/d/sha256/...`, using the namespace of the storing client or worker (`null` when it is unknown), instead of `v0/d/sha256/...`. Existing objects remain retrievable.

- Core: Workflow task completions and failures set `resource_id` to `workflow:<workflow_id>`, on every page of a paginated completion. Activity task completions, failures, cancellations, and heartbeats set it to `workflow:<workflow_id>`, or `activity:<activity_id>` for a standalone activity. Worker heartbeats set it to `worker:<worker_grouping_key>`, the grouping key each heartbeat already reports in its host info. Proxies can identify the workflow, activity, or worker without decoding task tokens or heartbeat contents.

### :boom: Breaking Changes

- **Experimental**: Remove the generic `WorkflowOutboundInterceptor.start_system_nexus_operation` hook. System Nexus operations use only their operation-specific interceptor chain before scheduling.

### Fixed

- Core: Core and lang SDK flags sent with a workflow task completion that the server discards, such as an update rejected on the first task of a workflow started with a start delay, are no longer treated as recorded. Core keeps sending them with later completions until history records them. On a cached run, live and query activations still list lang flags that lang already reported in `available_internal_flags`, even before history records them, while activations that replay history list only the lang flags history has recorded, as a fresh replay would. Previously, a later `patched` call could fail replay with a nondeterminism error, and lang flags used afterward could be missing from history so that replay selected different flag-dependent behavior.
- Core: Downloading an ephemeral dev or test server binary retries a transfer that breaks while the archive streams in, such as a reset connection, instead of failing the server start.
- Core: A workflow whose first workflow task completion only rejects updates, such as an update rejected during a start delay, is now evicted from the cache afterward (reason `UNSPECIFIED`), because the server may discard that completion without recording it. Previously the cached workflow kept state from initialization that history never recorded, so it could fail a later task with a nondeterminism error when another worker had handled the first recorded task.
- Core: A local activity that finishes while the SDK answers a query attached to a workflow task now records its result on the task that delivers it. This prevents replay nondeterminism when a signal or other event arrives before that task. Command-free task coalescing remains subject to [#1737](https://github.com/temporalio/sdk-rust/issues/1737).

- Fix `workflow.unsafe.imports_passed_through()` reloading a submodule in the sandbox when it is imported with `from package import module` from a workflow in the same package.

- Core: Nexus operations cancelled or timed out before starting retain their cancellation or timeout failure type even when the corresponding history event omits its failure.
- Core: A Nexus operation cancelled with the `ABANDON` cancellation type that later completes, fails, or times out no longer fails workflow tasks with a nondeterminism error.
- Core: Cancelling a Nexus operation with `ABANDON` or `TRY_CANCEL` before it starts now resolves it with a failed `ResolveNexusOperationStart` carrying a cancelled failure, instead of a `ResolveNexusOperation`. Core no longer sends a second resolution when the server later records the operation's start or outcome, which lang SDKs rejected as an unknown sequence number.
- Core: With `WAIT_CANCELLATION_REQUESTED`, an operation whose cancel request fails is no longer resolved a second time when it later finishes.
- Core: Workflows no longer get stuck failing workflow tasks when an activity cancelled with the `ABANDON` cancellation type later fails or times out. Those late outcomes are now ignored, as late completions of abandoned activities already were.
- Core: Draining a metrics buffer after it has overflowed no longer panics with "You must initialize the reference before using it" (Python: `MetricBuffer.retrieve_updates`). Core already drops an instrument or attribute set when the buffer cannot accept its creation, and now also drops later recordings that depend on that dropped creation, so the next drain keeps working.
- Core: Slot gauges now reflect the current number of used and available slots after concurrent worker updates.

- Fix workflow eviction getting stuck after a deadlock interrupt during task completion. Eviction now waits for timed-out activations to finish, avoids overlapping eviction retries, and tolerates lost done callbacks for finished tasks.

- Fix type checking for dynamic workflows that set `failure_exception_types` in `@workflow.defn`.

- Shut down native runtimes before Python interpreter finalization to prevent short-lived clients from crashing or hanging while Rust callbacks finish.

- Add flag-controlled support for decoding sandboxed datetime type hints. The flag remains disabled by default in this release.

- Fix workflow validation failing with `ModuleNotFoundError: No module named '__temporal_main__'` for a workflow defined in `__main__` when the sandbox passes all modules through, or passes `__temporal_main__` through.

## [1.36.1] - 2026-11-13

### Changed

- Disable single-batch workflow activation processing (workflow logic flag 2) by default to preserve legacy signal, condition-wait, and cancellation behavior for unflagged workflows. Histories that already recorded flag 2 continue to use single-batch processing.

## [1.36.0] - 2026-11-10

### Added

- Add experimental Nexus Handler Callbacks for standalone Nexus operations through `NexusClient.start_operation`. Use `temporalio.nexus.create_completion_callback` to send the result or failure and source context to a Nexus handler.

- Workers that don't configure poller behavior now auto-enroll in poller autoscaling when the server enables it (`frontend.pollerAutoscalingAutoEnroll`); otherwise they keep using a fixed 5-poller maximum.

- Add experimental envconfig extensions: `ClientConfig.load_client_connect_config` accepts `extensions` that read their own config from `profile.<profile>.ext.<name>` TOML tables (exposed as `ClientConfigProfile.ext` and never rejected by strict mode) and env vars, and contribute client plugins to the returned config's `plugins`.

- Core: A local activity's `ActivityTask.Start` has `workflow_task` (field 21), with the started event id, attempt and start time of the workflow task in which Core dispatched it. `workflow_task` also has `previous_started_event_id`, `previous_attempt` and `previous_started_time`, which name the run's last completed workflow task, and `failed_tasks`, the started event ids of the run's last 100 failed or timed out workflow tasks. Retries that Core runs locally keep the value. Core leaves it unset for other activities.
- Core: Client environment config profiles include the raw TOML tables under `profile.<name>.ext`, keyed by extension name, for SDK envconfig extensions. Strict mode accepts any content under `ext`. The C bridge's profile JSON includes them as an `ext` object, with TOML datetimes as strings.

- Client and worker plugins have a new `Plugin.version()` method. Worker plugins report it in worker heartbeats; override it or pass `version` to `SimplePlugin`.

- Add Python 3.15 support.

- Nexus operation handlers now propagate their `NexusSerializationContext` to the workflow updates they send, which encode their result, failure and rejection with it. Update handles decode them with the context the server returns. Requires a server that propagates the context.

- Nexus operation handlers now propagate their `NexusSerializationContext` to the workflows and standalone activities they start, which encode their results and failures (and a standalone activity's heartbeat details) with it because these are returned to the Nexus caller. Clients decode them with the context the server returns, including handles obtained by ID and standalone Nexus operation handles. Requires a server that propagates the context.
- Added `activity.Info.nexus_serialization_context`. To complete a Nexus-started standalone activity asynchronously, pass it to `AsyncActivityHandle.with_context`.

- Warn when `asyncio.TaskGroup` is created in a sandboxed workflow because its non-deterministic task cancellation order can cause replay failures.

### Changed

- Core: Poller pools now report their poller target to the server on each poll and in the worker heartbeat: the current target for autoscaling pools, the configured maximum for fixed-size pools. (We'll use this count on the server side for now for load balancing pollers between workers, and for creating a per-worker poller count metric.)

- Process workflow activation jobs as a single batch by default (workflow logic flag 2), so signal and update handlers no longer run before other jobs delivered in the same workflow task, such as the random seed update after a reset. Histories that record this flag replay with the new ordering only on SDK 1.31.0 or later.
- Cancelling a Nexus operation handle after its synchronous response has already arrived now raises `CancelledError` when the handle is awaited, matching activities, instead of returning the result.

- Update the `langsmith` extra to require `temporalio-langsmith>=0.1.1`.

### :boom: Breaking Changes

- Drop Python 3.10 support; Python 3.11 or newer is now required.

- The workflow sandbox now restricts `time.clock_gettime()` and `time.clock_gettime_ns()` at runtime, like `time.time()` and `time.monotonic()`. Calling them from workflow code raises `RestrictedWorkflowAccessError`.

- Experimental: a Temporal operation handler can now send only one signal (including signal-with-start) per invocation; a second raises a `BAD_REQUEST` error, unless the first signal failed. Signals from other Nexus operation handlers are not limited.

- Core: Core now rejects activation responses with a nondeterminism error if the activation contained only updates and the response rejects every update but also includes another workflow command. SDKs must return only update rejections when all validators reject an update-only activation.

- Regenerate Python bindings with grpcio-tools 1.49.1. The SDK now requires protobuf >=4.21.12 (protobuf 3 is no longer supported), and the optional grpc extra requires grpcio >=1.49.1.

### Fixed

- `temporalio.contrib.pydantic`: setting `ToJsonOptions` on the Pydantic payload converter no longer drops field aliases or serializes `inf`/`nan` as `null`; the JSON output now matches the default converter apart from the options themselves.

- Core: Downloading an ephemeral dev or test server binary now retries transient HTTP failures, such as a `503` returned while a release is rolling out, with backoff instead of failing on the first attempt.

- Fix the payload converter and failure converter losing their serialization context when external storage is configured. A converter that implements WithSerializationContext now gets the workflow, activity or other context whether or not external storage is enabled.

- `temporalio.contrib.aws.lambda_worker`: `shutdown_hooks` now run before configuration teardown when an invocation fails or is cancelled after configuration setup succeeds, including task queue validation failures.

- `temporalio.contrib.aws.lambda_worker.otel.apply_defaults` now creates its tracer provider once per process, so warm Lambda invocations no longer leak an OTLP span exporter thread and gRPC channel each time.

- Core: A workflow task failure reported with the cause `WORKFLOW_TASK_FAILED_CAUSE_EXTERNAL_STORAGE_FAILURE` is now counted on `workflow_task_execution_failed` with `failure_reason="ExternalStorageError"`, matching activity failures with the storage cause. It was previously counted as `WorkflowError`.
- Core: Ephemeral dev and test servers now complete the automatic port reservation handshake on Linux and macOS before starting, preventing intermittent address-in-use errors during TCP teardown.
- Core: Resource-based worker tuners now read CPU usage and quotas from standard cgroup v1 mounts. Workers on cgroup v1 systems no longer fall back to host CPU usage and admit work based on understated container load.

- `asyncio.sleep()`, `asyncio.wait_for()` and other asyncio timers no longer reuse the `timeout_summary` and Event Groups of an earlier `workflow.wait_condition()` call in the same task.

- Fix `contrib.opentelemetry` `MetricsExporter` recording a metric under another metric's instrument or another attribute set's labels when instruments or attributes are created per call. It cached them by `id()`, which Python reuses once an object is freed.

- Calling `Worker.run()` again on the same worker now raises `RuntimeError("Already started")` instead of a bridge panic.

- Keep an empty TLS table when `ClientConfigProfile` and `ClientConfig` are converted to and from dictionaries, so a profile that enables TLS with default settings does not lose it.

- Workflow workers without a payload codec or external storage skip the payload codec passes and the per-command serialization-context lookups on every activation and completion, restoring the workflow task and replay performance lost since 1.23.

- Fix OpenTelemetryPlugin dropping the worker-side span for a rejected update or a failed query. An exception from an update validator or query handler does not fail the workflow task, so its span is now ended and exported with an error status.

- Experimental: signals and signal-with-start sent from a Temporal operation handler now reuse the Nexus operation request ID, so a retried Nexus task no longer delivers the same signal twice.

- Fix OpenTelemetry logger attribute typing and logger-provider test collection with OpenTelemetry 1.45 and newer by accepting string-keyed mappings without restricting attribute value types.

- Core: Preserve queued queries across workflow eviction so requests for the same run are answered instead of silently dropped.
- Core: Rejection-only update tasks no longer dispatch local activities resumed from replay before validation, allowing those tasks to remain unrecorded in workflow history.
- Core: Preparing a legacy query now remains in replay mode, preventing unrecorded local activity attempts that could execute twice or leave the workflow stuck.

- Fix argument conversion for activity methods that annotate `self` with `Self`.

## [1.35.0] - 2026-10-28

### Added

- Nexus links now convert to and from `Link.Callback` instead of raising `NotImplementedError`.

- Add an experimental Google Cloud Storage external payload storage driver with an optional async `gcloud-aio-storage` adapter.

- Add experimental notification service models in `temporalio.nexus.notifications`. The SDK does not currently use these models.

- Worker now warns when an activity method is registered from the class instead of from an instance (i.e. its first parameter is an unbound `self`).

- Add experimental `versioning_override` to `workflow.start_child_workflow` and `workflow.execute_child_workflow` to override inherited parent versioning, and `common.OneTimeVersioningOverride` to route an execution to a deployment version until its first completed workflow task. Child overrides require Temporal Server 1.32 or newer; invalid child overrides raise `exceptions.InvalidVersioningOverrideError`.

- Workers and clients can now read external storage reference payloads that were encoded with the configured payload codec and marked with `__temporal_external_storage_reference` metadata. This release does not write encoded references yet; a later release will, so upgrade all workers before then.

- `WorkflowEnvironment.start_time_skipping_v2()` starts a Temporal CLI dev server with per-workflow virtual-clock time skipping, the eventual replacement to the global-clock Java test server returned by `start_time_skipping()`.
- `TimeSkipper(client, config=TimeSkippingConfig(...))` from `temporalio.testing` wraps an existing `Client` with per-workflow time skipping for use outside the test environment.

- Core: Child workflow commands, including those submitted through the C bridge, support pinned, auto-upgrade, and one-time worker deployment versioning overrides on Temporal Server 1.32.0 or later. Child-start resolutions distinguish invalid versioning overrides and missing namespaces from other start failures.

- Expose `connect_timeout` on `Client.connect` and `ConnectConfig` to bound TCP connection attempts independently of RPC timeouts. The default remains unset.

- `workflow.new_random()` accepts an optional `name` that is mixed into the seed, so differently named generators, and `workflow.random()`, produce different sequences.

- Add startup timeout options to `WorkflowEnvironment.start_local` and `WorkflowEnvironment.start_time_skipping` to configure how long to wait for the server to become ready after spawning.

### Stabilized

- Removed experimental labels from the core plugin APIs.

### Changed

- Payload converters exposed by data converters and workflow/activity accessors retain transfer type conversion, so direct use behaves consistently with SDK serialization.

### :boom: Breaking Changes

- `SchedulePolicy.catchup_window` now defaults to `None`. An unspecified window will use the server configured default.

- **Experimental**: Nexus Workflow Updates now require `wait_for_stage` to be explicitly set to `ACCEPTED`.

- The Deep Agents, Google ADK, Google GenAI, LangGraph, LangSmith, and Strands Agents integrations have moved to independently versioned packages in [`temporalio/ai-integrations`](https://github.com/temporalio/ai-integrations). The existing SDK extras install the corresponding standalone packages and public `temporalio.contrib` imports forward their APIs; new code should depend on the standalone packages and use their `temporalio.<integration>` imports directly.

- The OpenAI Agents integration has moved to the independently versioned [`temporalio-openai-agents`](https://pypi.org/project/temporalio-openai-agents/) package. The existing `temporalio[openai-agents]` extra now installs that package, and the old public `temporalio.contrib.openai_agents` imports remain available at runtime and retain their static type information. New code should depend on `temporalio-openai-agents` directly and import `temporalio.openai_agents`.

- `temporalio.contrib.google_adk_agents`: ADK-generated ids and retry jitter now draw from a workflow-private deterministic stream (a `workflow.new_random()` per run) instead of `workflow.random()`. A workflow started under 1.34.0 that generated ADK ids or jitter (for example one waiting on a HITL response) may not replay deterministically across this upgrade; drain such workflows or use worker versioning.

- Decorating an `async def` function with `@update_method.validator` or passing one as `validator` to `workflow.set_update_handler`/`set_dynamic_update_handler` now raises `ValueError`. Previously the validator was silently never run, so every update was accepted.

- `temporalio.contrib.opentelemetry`: removed `TemporalIdGenerator.seed_span_id()` and `seed_trace_id()`.

### Fixed

- Fix `contrib.opentelemetry` `ReplaySafeLoggerProvider.get_logger()` raising `TypeError` with opentelemetry-api 1.45, where `Logger.enabled` became abstract. `enabled()` now returns `False` while replaying history events, matching `emit()`.

- `contrib.google_adk_agents`: agents with an `output_schema` no longer fail every workflow task when calling the model. The schema type is now sent to the model activity as its JSON schema. Custom Pydantic schema generation is preserved. Integer-valued output enums are normalized to strings to match Google GenAI.

- Core: Worker heartbeats now report correct task-slot and poller counts when using buffered or custom metrics backends, including the Python SDK's `MetricBuffer`. Previously these counts could remain `0` because heartbeat accounting depended on reading labels from backend-owned attributes.

- Decode enums that mix in `str` or `int` (for example `class Color(str, Enum)`) to the enum instead of a list of characters or an error, and decode `dict` keys typed as an `int` enum.

- System Nexus operations without an operation-specific serialization context no longer give custom payload and failure converters the calling workflow's context.

- `temporalio.contrib.strands` activity and MCP tools now give the model the Activity's failure message and expose its exception to after-tool hooks.

- Cancelling a workflow, or the task awaiting `ExternalWorkflowHandle.cancel()`, before the external cancel request resolves no longer fails every following workflow task with `InvalidStateError`.

- Preserve the result of augmented assignments such as `path /= "child"` in the workflow sandbox, while retaining restrictions on replacement objects.

- Fixed Pydantic constraints being silently ignored inside or outside workflow sandboxes by passing through `annotated_types` by default.

- Fix S3 external storage object names by preserving empty namespace segments and using namespace-scoped hash keys when names exceed 1,024 bytes. Document the read and bucket-listing permissions required for uploads.

- Encoding a datetime search attribute without a timezone now raises `ValueError("Timezone must be present on all search attribute dates")` on the typed path, matching the deprecated untyped encoder, instead of sending a naive ISO string that the server rejects with `BadSearchAttributes`.

- Core: A workflow task that arrives while a workflow waits on a local activity, such as a legacy query, now waits until the current workflow task is reported. Previously it replaced that workflow task ("Trying to send a new WFT for a run which already has one!"), which then timed out on the server and could leave the workflow stuck on a nondeterminism error.

- Activity heartbeats are now recorded in the order they were sent. With a payload codec that is slow to encode, an older heartbeat could be recorded after a newer one, so a retried activity resumed from stale heartbeat details.

- Fix `Worker.shutdown()` and `async with Worker(...)` hanging forever when worker validation fails, for example on a namespace that does not exist. `async with` now raises the validation error.

- Exiting `async with Worker(...)` now waits for the code that plugins run after the Worker stops in `run_worker`, up to the new `plugin_shutdown_timeout` Worker option, instead of cancelling the task that entered the block.

- A deserialized `ApplicationError` without a next retry delay now has `next_retry_delay` set to `None` instead of a zero `timedelta`.

- Core: Workers now replay workflows paused before a scheduled task starts, allowing those workflows to make progress after unpause.

- `temporalio.contrib.opentelemetry`: `TracingInterceptor` and `OpenTelemetryInterceptor` no longer log `Failed to detach context` when a context is torn down on a different thread while OpenTelemetry's threading instrumentation (enabled by strands, among others) is active; a context is now detached exactly when its token is still valid in the current `contextvars.Context`, which it stays when a workflow resumes on another pool thread.

- Reject unsupported `InterpreterPoolExecutor` activity executors when creating a worker instead of failing during activity execution.

- Setting `Worker.client` no longer raises "New client is not on the same runtime as the existing client" when both clients connected without a `runtime`, since both use the default runtime. The check now compares the runtime each client actually connected with.

- Heartbeating an async activity through a task-token `AsyncActivityHandle` now raises `AsyncActivityCancelledError` with `reset=True` when the activity was reset, as handles created from IDs already did.

- Keep whole-number `Double` values in typed search attributes returned by `list_workflows()` and other visibility results, instead of silently dropping them.

- Stop `SandboxImportNotificationPolicy.WARN_ON_UNINTENTIONAL_PASSTHROUGH` and `RAISE_ON_UNINTENTIONAL_PASSTHROUGH` from flagging the module that defines the workflow, which the sandbox reloads on purpose.

- Experimental Workflow Streams background publishing now retries transient signal delivery failures without delaying payload conversion errors.

- Workflow wait conditions are no longer evaluated in a workflow task that only delivers updates and rejects all of them.

- Preserve retained Workflow Stream items after workflow completion, failure, cancellation, termination, or timeout by draining them through read-only queries before subscriptions finish.
- Preserve the original Workflow Streams poll error when the follow-up execution description fails with an RPC error.

- Prevent pending Nexus operations from logging "Task was destroyed but it is pending!" when a worker stops or evicts a workflow.

- Cancelling a workflow or local activity while the local activity waits on its retry backoff timer now cancels the timer, instead of failing every workflow task with a `Missing associated machine for LocalActivity` nondeterminism error.

- `WorkflowStreamClient.subscribe` now propagates task cancellation instead of ending the subscription normally.

- Fix worker shutdown hanging when a Nexus task is cancelled while its failure is still being encoded.

- Dropping a client or worker no longer stops log forwarding for the other clients and workers that share its `Runtime`.

- If enabled, time skipping is applied to workflows started through `Client.start_update_with_start_workflow()` or `Client.execute_update_with_start_workflow()`.

- `ActivityHandle.describe()` now returns `None` as the `expiration_time` of a Standalone Activity that has no schedule-to-close timeout, instead of a naive `datetime.min`.

- Send a request ID when terminating a standalone activity, so a retried `ActivityHandle.terminate()` call no longer fails after the first attempt already terminated the activity.

- Evicting a workflow while an activity or local activity cancellation is still unresolved no longer leaves the eviction retrying forever and worker shutdown hung, a regression in 1.33.0.

- Fix Nexus worker shutdown hanging forever, and the task slot never being released, when a Nexus handler failure can not be converted or encoded, for example when the payload codec raises or the error details are not serializable. The worker now completes the task with an internal handler error.

- A cancel that arrives while an activity's result or failure is still being encoded no longer interrupts the reporting, so the completion is still sent.

- `GoogleAdkPlugin`'s deterministic providers now work in read-only contexts (query handlers, update validators), returning the workflow's deterministic time and fresh entropy without touching the workflow's random state.

- Decoding a dataclass with `field(init=False)` fields no longer raises `TypeError`; those fields are left out of the constructor call and their serialized values are restored afterwards, including on frozen dataclasses.

### Security

- Updated Rust bridge dependencies, including `rustls` to 0.23.45 and `ringbuf` to 0.5.2 to address RUSTSEC-2026-0285 and RUSTSEC-2026-0293.

- Core: Ephemeral server downloads now use `zip` 9.0 for ZIP extraction, replacing the 8.x dependency [yanked upstream for security issues](https://github.com/zip-rs/zip2/issues/1075#issuecomment-6209381974).

## [1.34.0] - 2026-09-30

### Added

- Added `WorkflowAlreadyStartedError.first_run_id` for the first execution run
  ID when provided by the server.
- **Experimental**: `temporalio.contrib.google_adk_agents` now supports ADK v2
  graph workflows, dynamic `@node` workflows, and durable HITL.
- **Experimental**: Experimental support for _Event Groups_. **Event Groups** is a new form of
  Workflow-level metadata that allows for improved visibility into a Workflow execution's history
  by grouping logically related Events together based on user-defined or system-inferred criteria.
  `workflow.create_event_group(...)` takes the Event Group's ID as its first and only required
  argument; the user-provided ID is used verbatim and should not contain sensitive information.
  The label is optional and passed as a keyword argument; it is a codec-encoded Payload.

- Added `workflow.Info.original_execution_run_id`, the run ID recorded on the workflow
  execution started event. Unlike `run_id`, this value is preserved across workflow resets.

- **Experimental**: `temporalio.contrib.strands` now supports durable,
  Workflow-isolated Strands sandboxes through `TemporalSandbox` and
  worker-side factories registered with `StrandsPlugin(sandboxes=...)`.

- Added the `temporalio.contrib.gcp.cloud_run.id` module with the `CloudRunIdPlugin` client plugin to set the worker identity on Cloud Run.

### Changed

- The `deepagents` extra now requires `deepagents>=0.7,<0.8` (was `<0.7`). Because
  deepagents 0.7 requires `langsmith>=0.10.9`, the `langsmith` extra now allows
  `langsmith<0.13` (was `<0.9`).

### :boom: Breaking Changes

- The `google-adk` extra now requires `google-adk>=2.8.0,<3`, up from `>=2.2.0`.
- `temporalio.contrib.google_adk_agents`: ADK-generated ids and retry jitter now draw from the
  workflow's deterministic random stream. A workflow started under an earlier release that calls
  `workflow.random()` or `workflow.uuid4()` after ADK code may not replay deterministically
  across the upgrade; drain such workflows or use worker versioning.

### Fixed

- `temporalio.contrib.deepagents` now preserves model binding options such as
  `response_format` and `tool_choice` when tools are also bound.
- Workflow handles returned when a start attaches to a running workflow now use
  the server-provided first execution run ID with Temporal Server 1.32.0 or
  later.
- Restore `frozenset` values when decoding JSON payloads with a `frozenset` type hint,
  including nested frozen sets.

- Ordinary absolute imports of already-loaded modules in sandboxed workflows no longer go through
  importlib's module locks, fixing intermittent `Failed validating workflow` errors on Python 3.10
  caused by a `KeyError` in `importlib._bootstrap._ModuleLock.acquire` when a garbage-collection
  finalizer imported `warnings` during a workflow load
  ([#585](https://github.com/temporalio/sdk-python/issues/585)).
- `temporalio.contrib.deepagents.TemporalBackend` is fixed for deepagents 0.7 compatibility
  (e.g., adding `delete` / `adelete`).
- `temporalio.contrib.deepagents.TemporalBackend` now forwards the per-command `timeout` of
  deepagents' `execute` tool for a wrapped sandbox backend such as `LocalShellBackend`.
- `GoogleAdkPlugin` now passes the optional `anthropic`, `litellm`, and `openai` SDKs through
  the workflow sandbox.
- `GoogleAdkPlugin` now passes OpenTelemetry modules through the workflow sandbox so ADK 2.9
  graph workflows can load their context support during execution.
- `contrib.deepagents`: prevent duplicate input messages after continue-as-new.
- `DataConverter.payload_converter` and current workflow and activity payload converter accessors
  now return the configured converter without SDK-internal transfer type conversion.
- Restore pickling of Pydantic data converters, preserving the type adapter cache
  size limit while excluding cached adapters.
- Current workflow and activity payload converter accessors now return the configured converter
  without SDK-internal transfer type conversion.
- A Nexus operation's user metadata is now serialized with `NexusSerializationContext`, the same way
  workflow and activity user metadata are serialized with theirs. This covers the static summary
  sent when starting an operation, and the summary and details read back from a description.

## [1.33.0] - 2026-09-14

### Added

#### Standalone Activity operator commands

- `ActivityHandle` now supports operator commands for standalone activities: `pause`,
  `unpause`, `update_options` and `restore_original_options`.
- Added GCP Cloud Run serverless-worker OpenTelemetry plugin in `temporalio.contrib.opentelemetry`.
- Added new options to ActivityHandle.describe() to retrieve associated payloads, such as activity input and outcome.
- New properties and methods in ActivityExecution and ActivityExecutionDescription.
- Added experimental `temporalio.converter.NexusSerializationContext` support for Nexus callers
  and handlers. Callers use it for inputs, results, and failures; handlers use it for inputs,
  synchronous results, and failures. Asynchronous handler results and detached standalone handles
  are not yet supported. Standalone `USE_EXISTING` handles use their start request's context.

### Changed

- Standalone Activities are now generally available (GA). (Standalone Activities as Nexus operations
  and Standalone Activities operator commands remain experimental. Operator commands are `pause`,
  `unpause`, `updateOptions`, `restoreOriginal`.)
- System Nexus Signal-with-Start Workflow operations now use the typed
  `WorkflowOutboundInterceptor.start_signal_with_start_workflow` interception point instead of
  the generic `WorkflowOutboundInterceptor.start_nexus_operation` method.
- System Nexus Signal-with-Start Workflow operations now invoke
  `WorkflowOutboundInterceptor.start_system_nexus_operation` after their typed interception
  point. They continue not to invoke `WorkflowOutboundInterceptor.start_nexus_operation`.
- The experimental `GetNexusOperationResultInput` now includes the Nexus endpoint, service, and
  operation.

### :boom: Breaking Changes

- Experimental external storage: `ExternalStorage.driver_selector` is now called with a
  `StorageDriverSelectContext` instead of a `StorageDriverStoreContext`. Update the annotation;
  the new type carries the same `target` field. Since selectors are plain callables, a stale
  annotation fails type checking rather than at runtime.
- `client.ActivityExecution` and `client.ActivityExecutionDescription` had some fields removed or renamed
  to match RPC API.
  - Dataclass parameters for these types were changed to `frozen=True, eq=False, kw_only=True`.
  - `scheduled_time` was renamed `schedule_time`.
  - `last_failure` was changed from field to method that runs data converter on demand.
  - `state_transition_count`, `eager_execution_requested`, `paused` and `long_poll_token`  were removed.
- ActivityHandle.describe() long-poll token was removed.  The functionality can still be used manually
  through raw gRPC API.

### Fixed

- `temporalio.contrib.google_genai` now requires `google-genai` 2.21.0 or later
  and supports its file download API, including video inputs and download
  destinations.
- `temporalio.contrib.deepagents` no longer dedups repeated identical tool,
  model, and backend-op calls: each dispatch runs its own Activity, and the
  continue-as-new result cache is retired for new executions (a continued run
  resumes from the carried transcript and never re-executes prior dispatches,
  so a carried cache entry could only serve stale results). Patch-gated
  (`deepagents.retire-result-cache`), so histories recorded before this change
  replay unchanged; note that deferring the patch keeps the full legacy dedup
  cache — including the stale-result behavior this entry describes — and that
  a chain upgraded mid-continue-as-new re-executes rather than reuses a
  repeated identical call (the conservative direction).
- `contrib.deepagents`: summarization middleware configured with a model name string now routes its LLM calls through Activities instead of running them in the Workflow.

- **Experimental**: External storage metrics now report the wall-clock time storage was in flight.
  Previously each batch's duration was summed, over-reporting the time whenever storage operations
  ran concurrently.
- System Nexus Signal-with-Start workflow operations now give custom payload
  converters the target workflow's serialization context when encoding their
  inner request payloads.
- Cancelling an activity from a signal while the workflow itself is cancelled
  no longer causes a nondeterminism error from duplicate activity-cancellation
  commands.
- `StrandsPlugin` now disables Botocore retries for its default Bedrock model so
  model request retries are handled exclusively by Temporal.
- `temporalio.contrib.openai_agents` now honors the `retry-after-ms` and
  `retry-after` headers when OpenAI returns `x-should-retry: true`. Previously
  the delay the server asked for was discarded on that path and the activity
  retried on its configured interval instead.
- Nexus-context workflow/activity starts no longer set `on_conflict_options` when there are no links
  or callbacks to attach.
- The workflow sandbox now passes `pydantic_core` through by default, alongside `pydantic`.

## [1.32.0] - 2026-08-24

### Added

- Added `temporalio.converter.create_payload_validation_error` to create the
  non-retryable application error used when a converted payload fails validation.
- Added experimental `temporalio.contrib.opentelemetry.ReplaySafeMeterProvider` and
  `ReplaySafeLoggerProvider` (and exported `ReplaySafeTracerProvider`): wrap an
  OpenTelemetry provider so metrics and log events recorded from workflow code (e.g. by
  Google ADK) are not duplicated on replay. `GoogleAdkPlugin` warns when a global OTel
  provider is not replay-safe.
- Added `LoggingConfig.format` to select compact, pretty, or newline-delimited JSON output for
  Core logs written to the console.

- Added the `Runtime(disable_environment_info=...)` option to control whether
  runtime, hosting, and platform information is included in worker heartbeats.

- `temporalio.workflow.uuid7()` generates a determinism-safe, time-sortable
  UUIDv7 (RFC 9562) from workflow time and the workflow's deterministic random
  generator, complementing the existing `workflow.uuid4()`
  ([#1450](https://github.com/temporalio/sdk-python/issues/1450)). The
  workflow sandbox now also restricts the non-deterministic `uuid.uuid7()`
  added to the standard library in Python 3.14, matching the existing
  `uuid.uuid1()`/`uuid.uuid4()` restrictions.
- **Experimental**: `TemporalOperationHandler` can now use Standalone Activities as asynchronous
  Nexus Operation backing executions through `TemporalNexusClient.start_activity`.
- **Experimental**: `temporalio.contrib.openai_agents.temporal_worker_env_ref` names an environment
  variable the worker reads for a hosted tool credential, keeping it out of workflow history.
- **Experimental**: `temporalio.contrib.openai_agents.TemporalWorkerEnvValue` names an environment
  variable the worker reads for a sandbox environment value, keeping it out of workflow history.
- **Experimental**: `OpenAIAgentsPlugin(resolvable_worker_env_vars=...)` allowlists the environment
  variable names a worker will read.
- **Experimental**: `temporalio.contrib.openai_agents.AllowAllWorkerEnvVars` allowlists every
  environment variable name on the worker.
- Added Nexus operation link propagation for Workflow Queries issued from operation handlers. The
  queried Workflow link returned by the server is attached to the caller's Nexus operation event.

### Changed

- The `opentelemetry` and `lambda-worker-otel` extras now require
  `opentelemetry-api`/`opentelemetry-sdk` `>= 1.26`, matching what
  `temporalio.contrib.opentelemetry` already required in practice.
- `temporalio.contrib.pydantic` converters now reuse Pydantic type adapters
  for repeated type hints instead of rebuilding their schemas for every
  payload, greatly speeding up decode of non-model hints such as discriminated
  unions ([#1695](https://github.com/temporalio/sdk-python/issues/1695)). Up
  to 1024 type adapters are cached per converter instance by default, with
  least-recently-used eviction. To change the bound, pass
  ``max_cached_type_adapters`` to ``PydanticPayloadConverter`` (or
  ``PydanticJSONPlainPayloadConverter``) from a nullary subclass used as the
  ``DataConverter.payload_converter_class``; ``None`` makes the cache
  unbounded and zero disables caching.
- A data converter can now report that it understood a Nexus operation's input
  but considers it invalid by raising a non-retryable `ApplicationError` of type
  `PayloadValidationError` while decoding it. Such a failure is reported to the
  caller as a `BAD_REQUEST` Nexus handler error with the message
  `Invalid operation input`, retaining the original error as its cause. Raised
  from a payload codec, that replaces a handler-side `INTERNAL` error; raised
  from a payload converter, the type was already `BAD_REQUEST` and only the
  message becomes specific to validation. Any other decode failure, and a
  retryable `PayloadValidationError`, keep their existing treatment.

### :boom: Breaking Changes

- The `openai-agents` extra now requires `openai-agents>=0.19.2,<0.20`, up from `>=0.17.5` with no
  upper bound.
- `temporalio.contrib.openai_agents` now rejects a sandbox `SandboxPathGrant` bound to a
  `host_path`.
- `temporalio.contrib.openai_agents` now rejects `run_config.sandbox.session`.

### Fixed

- `create_payload_validation_error(None)` now creates an application error with no
  details instead of encoding `None` as a detail.
- Client header encoding no longer mutates interceptor-provided payloads, preventing
  update-with-start from encoding a shared header twice when
  `HeaderCodecBehavior.CODEC` is enabled ([#1769](https://github.com/temporalio/sdk-python/issues/1769)).
- `temporalio.contrib.opentelemetry` replay-safe spans now delegate
  `Span.add_link` to the wrapped span. Previously the wrapper inherited
  OpenTelemetry's non-abstract no-op default, silently dropping links added
  after span creation.
- Standalone activity start requests now include a unique request ID so RPC retries are deduplicated.
- OpenTelemetry trace and span IDs propagated by concurrent workers no longer
  interfere with each other, preserving the correct parent-child hierarchy.
- The `google-adk` extra now depends on `mcp`, so fresh installs of
  `temporalio[google-adk]` can import `temporalio.contrib.google_adk_agents`
  without separately installing `mcp`. Previously the import failed with an
  `ImportError` because `google.adk.tools.mcp_tool` only exports `McpToolset`
  when `mcp` is installed.
- `temporalio.contrib.openai_agents` no longer crashes when a plain `dict`
  is passed for `run_config`. (openai-agents >= 0.19.0 accepts `dict` run
  configs at its public runner API)

## [1.31.0] - 2026-07-29

### Added

- Added the `Worker` `max_eager_activity_reservations_per_workflow_task` option for configuring
  the number of activity slots reserved for eager execution per workflow task. Configured values
  must be positive; use `disable_eager_activity_execution` to disable eager activity execution.
- Added experimental SDK payload converter support for values and type hints
  decorated with `@transfer_type_convertible(...)` using a `TransferTypeConverter` class.
  This lets types with transfer type converters delegate their wire representation to the
  configured payload converter, preserving SDK behavior such as serialization
  contexts.
- Added `temporalio.contrib.opentelemetry.MetricsExporter`, which drains a
  `temporalio.runtime.MetricBuffer` on a fixed interval and exports through a
  real OpenTelemetry `MeterProvider`, giving SDK/Core metrics access to
  standard OTel features (views, resource, exemplars). Experimental.
- Added `TLSConfig.verification_server_name` to verify the server certificate against a fixed name
  instead of the connection's server name. Unlike `domain`, it does not change the TLS SNI or
  HTTP/2 authority values, which keep following the connected host, so it can be used when the
  server's certificate does not carry the dialed name but on-path infrastructure (e.g. an
  SNI-inspecting egress proxy) needs the SNI to remain resolvable. Requires
  `server_root_ca_cert`.

- Added the experimental `Worker` `patch_activation_callback` option, allowing workers
  to decide whether a first non-replay `workflow.patched` call should activate a patch
  during rolling deployments.
- Added external storage support to Nexus task handling.

### Changed

- Prepared replay-safe workflow activation scheduling that prevents cancellation
  from being lost when another event becomes ready in the same workflow task. The
  behavior is guarded by internal workflow logic flag 2 and remains disabled by
  default during its compatibility rollout.
  **Maintainer reminder:** keep flag 2 default-disabled for the first two published
  SDK releases that recognize it; enable it in the third release, remove the explicit
  overrides for this flag from `tests/worker/test_workflow.py`, and replace this rollout
  note with a `Fixed` entry announcing the behavior change.

### :boom: Breaking Changes

- Custom workflow runners that construct `WorkflowInstanceDetails` must now pass
  `payload_converter_factory` instead of `payload_converter_class`. The factory
  returns the already wrapped payload converter that workflow instances should
  use.
- System Nexus payload converter helpers added for generated bindings are now
  private implementation details, and the remaining public `temporalio.nexus.system`
  APIs are marked experimental and subject to change.
- Payload size limits have moved from `DataConverter` to `Client.connect`. Pass
  `payload_limits=PayloadLimitsConfig(...)` (now exported from
  `temporalio.client`) instead of setting `payload_limits` on `DataConverter`.
  Config fields were renamed to `payloads_warn_size` and `memo_warn_size`, and
  the deprecated `PayloadSizeWarning` was removed.

### Fixed

- Continue-as-new requests from workflow update handlers now fail the workflow
  task instead of leaving the update unresolved.
- Marked system Nexus envelope payloads so nested payloads can be detected and
  visited after the envelope is already stored as a payload.

## [1.30.0] - 2026-07-01

### Added

- Nexus operation link propagation for signals. When a Nexus operation handler signals a workflow
  (including signal-with-start), the inbound Nexus request links are now forwarded onto the signaled
  workflow so its history events link back to the caller, and the link the server returns for the
  signaled event is attached to the caller workflow's Nexus operation history event. This makes the
  caller and callee mutually navigable in the UI for signal-based Nexus operations.
- Exposed `backoff_start_interval` for continue-as-new, to allow the new workflow to start after a delay.

### Changed

- AWS Lambda worker `configure` parameter supports sync, async, and async
  generator style functions. This callback is invoked on the asyncio event
  loop.
- Relaxed the protobuf dependency bounds to allow protobuf 7 where compatible
  with the selected optional dependencies.
- Standalone Nexus operation links are now forwarded on start workflow and signal requests.

### :boom: Breaking Changes

- AWS Lambda worker `configure` parameter has been changed to be invoked
  per-invocation of the worker instead of only at startup. It is advised that
  any shared, heavy-weight operations are performed outside of the callback
  before `run_worker` is invoked.

## [1.29.0] - 2026-06-17

### Added

- Added experimental `temporalio.workflow.signal_with_start_workflow`, backed by
  generated system Nexus bindings for
  `WorkflowService.SignalWithStartWorkflowExecution`.
- Added OpenAI Agents plugin support for `CustomTool` dispatch, including lazy
  tool discovery through `defer_loading`.

### Changed

- Client connections now use gzip transport-level gRPC compression by default.
  Pass `grpc_compression=GrpcCompression.NONE` to `Client.connect` or
  `CloudOperationsClient.connect` to disable it.

### :boom: Breaking Changes

- `StartWorkflowUpdateWithStartInput` now owns the authoritative
  `rpc_metadata` and `rpc_timeout` fields for
  `OutboundInterceptor.start_update_with_start_workflow`. These fields were
  removed from the nested update-with-start input objects, so custom
  interceptors that accessed them there should read or update the top-level
  fields instead.

### Fixed

- Fixed `breakpoint()` and `pdb.set_trace()` inside workflow code when a worker
  runs with `debug_mode=True` or `TEMPORAL_DEBUG=1`; sandboxed workflows without
  debug mode now get a clearer error pointing to `debug_mode=True`.
- Fixed `start_update_with_start_workflow` interceptor handling so RPC metadata
  and timeouts are forwarded to the underlying `execute_multi_operation` call.
- Fixed OpenAI Agents plugin streamed event serialization when pydantic had not
  yet built deferred schemas, and fixed terminal sandbox errors retrying
  forever.
- Removed the lazy-connect lock from the per-RPC hot path. It was previously
  acquired on every RPC, putting an event-loop-bound primitive on the hot path;
  it is now skipped once the client is connected. This reduces the client's
  coupling to the event loop it connected on, which can help when reusing a
  single long-lived `Client` across event loops or threads (e.g. the
  dedicated-loop pattern used with gevent/gunicorn and synchronous services).
  Note this does not make a `Client` fully thread- or loop-agnostic; reusing one
  long-lived loop is still the recommended pattern.
