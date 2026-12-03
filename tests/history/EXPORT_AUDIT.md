# Workflow history export audit

This audits all **385** workflow-containing, unexported test definitions
in the inventory at `9d804585`.

- **195** definitions received export markers and importable replay factories.
- **190** retain individual dispositions below.
- Configuration work is **not** a claim of fundamental incompatibility. Those
  tests need purpose-built factories or parameter-specific selection before
  they can safely contribute histories.
- Inventory corrections identify tests that call a start helper/API but fail
  registration or mock the RPC before any workflow is created.
- Tests that are skipped in a particular environment may remain opted in.
  A marker is not a guarantee of a retained history for every parameter.

## Validation snapshot

The new exports produced **390 retained histories**, covering **187** contributing
test definitions. All **793** histories in the combined current-SDK corpus
(403 previous and 390 new) replayed successfully.

The collection run passed 312 parametrized cases and skipped six; the V2-only
cancellation case subsequently passed collection and replay with
`--workflow-environment time-skipping-v2`. V1 time-skipping cases could not run
on the ARM host. One candidate was left unexported after its existing test failed
against the pinned `nexus-rpc` API.

## Categories

| Disposition | Test definitions |
|---|---:|
| Export added | 195 |
| External payload artifacts required | 44 |
| Converter/interceptor/plugin configuration work | 31 |
| Context-sensitive conversion configuration work | 21 |
| Telemetry configuration work | 21 |
| Sandbox-specific configuration work | 15 |
| Deliberate deadlock/debug/eviction/process-state behavior | 13 |
| Activation/flags/failure/lifecycle configuration work | 11 |
| No completed workflow task | 7 |
| Observed replay failure: mutable process globals | 6 |
| Inventory correction: no workflow actually created | 6 |
| Multiple implementations under one workflow type | 5 |
| Collector does not discover schedule-started executions | 4 |
| Parameter-specific workflow registries required | 3 |
| Intentional replay nondeterminism | 2 |
| Existing test/dependency API mismatch | 1 |

## Remaining tests

Each entry gives the specific additional work or limiting behavior. The history
collector stores workflow histories, not external payload-store contents, and
does not discover schedule actions started by the server.

### Collector does not discover schedule-started executions

- `tests/test_client.py::test_schedule_basics` — The collector observes SDK workflow-start RPCs, not workflows started server-side by schedules.
- `tests/test_client.py::test_schedule_trigger_immediately` — The collector observes SDK workflow-start RPCs, not workflows started server-side by schedules.
- `tests/test_client.py::test_schedule_backfill` — The collector observes SDK workflow-start RPCs, not workflows started server-side by schedules.
- `tests/test_client.py::test_schedule_last_completion_result` — The collector observes SDK workflow-start RPCs, not workflows started server-side by schedules.

### Context-sensitive conversion configuration work

- `tests/test_serialization_context.py::test_payload_conversion_calls_follow_expected_sequence_and_contexts` — Per-test context-sensitive converters/codecs, mutable recording state, or namespace-specific keys require a dedicated replay factory.
- `tests/test_serialization_context.py::test_heartbeat_details_payload_conversion` — Per-test context-sensitive converters/codecs, mutable recording state, or namespace-specific keys require a dedicated replay factory.
- `tests/test_serialization_context.py::test_local_activity_payload_conversion` — Per-test context-sensitive converters/codecs, mutable recording state, or namespace-specific keys require a dedicated replay factory.
- `tests/test_serialization_context.py::test_async_activity_completion_payload_conversion` — Per-test context-sensitive converters/codecs, mutable recording state, or namespace-specific keys require a dedicated replay factory.
- `tests/test_serialization_context.py::test_signal_payload_conversion` — Per-test context-sensitive converters/codecs, mutable recording state, or namespace-specific keys require a dedicated replay factory.
- `tests/test_serialization_context.py::test_query_payload_conversion` — Per-test context-sensitive converters/codecs, mutable recording state, or namespace-specific keys require a dedicated replay factory.
- `tests/test_serialization_context.py::test_update_payload_conversion` — Per-test context-sensitive converters/codecs, mutable recording state, or namespace-specific keys require a dedicated replay factory.
- `tests/test_serialization_context.py::test_external_workflow_signal_and_cancel_payload_conversion` — Per-test context-sensitive converters/codecs, mutable recording state, or namespace-specific keys require a dedicated replay factory.
- `tests/test_serialization_context.py::test_failure_converter_with_context` — Per-test context-sensitive converters/codecs, mutable recording state, or namespace-specific keys require a dedicated replay factory.
- `tests/test_serialization_context.py::test_codec_with_context` — Per-test context-sensitive converters/codecs, mutable recording state, or namespace-specific keys require a dedicated replay factory.
- `tests/test_serialization_context.py::test_command_context_resolved_only_with_codec_or_external_storage` — Per-test context-sensitive converters/codecs, mutable recording state, or namespace-specific keys require a dedicated replay factory.
- `tests/test_serialization_context.py::test_local_activity_codec_with_context` — Per-test context-sensitive converters/codecs, mutable recording state, or namespace-specific keys require a dedicated replay factory.
- `tests/test_serialization_context.py::test_child_workflow_codec_with_context` — Per-test context-sensitive converters/codecs, mutable recording state, or namespace-specific keys require a dedicated replay factory.
- `tests/test_serialization_context.py::test_decode_context_matches_encode_context` — Per-test context-sensitive converters/codecs, mutable recording state, or namespace-specific keys require a dedicated replay factory.
- `tests/test_serialization_context.py::test_workflow_nexus_payload_codec_receives_context` — Per-test context-sensitive converters/codecs, mutable recording state, or namespace-specific keys require a dedicated replay factory.
- `tests/test_serialization_context.py::test_workflow_nexus_failure_converter_has_context` — Per-test context-sensitive converters/codecs, mutable recording state, or namespace-specific keys require a dedicated replay factory.
- `tests/test_serialization_context.py::test_pydantic_converter_with_context` — Per-test context-sensitive converters/codecs, mutable recording state, or namespace-specific keys require a dedicated replay factory.
- `tests/test_serialization_context.py::test_user_customization_of_default_payload_converter` — Per-test context-sensitive converters/codecs, mutable recording state, or namespace-specific keys require a dedicated replay factory.
- `tests/test_serialization_context.py::test_nexus_started_workflow_uses_nexus_context` — Per-test context-sensitive converters/codecs, mutable recording state, or namespace-specific keys require a dedicated replay factory.
- `tests/test_serialization_context.py::test_nexus_started_workflow_retry_reads_last_failure_with_nexus_context` — Per-test context-sensitive converters/codecs, mutable recording state, or namespace-specific keys require a dedicated replay factory.
- `tests/test_serialization_context.py::test_nexus_sent_update_uses_nexus_context` — Per-test context-sensitive converters/codecs, mutable recording state, or namespace-specific keys require a dedicated replay factory.

### Converter/interceptor/plugin configuration work

- `tests/contrib/workflow_streams/test_closed_streams.py::test_workflow_streams_closed_codec_and_raw_conversion` — The test supplies custom converters/codecs/interceptors/plugins; those settings need an explicit reproducible factory.
- `tests/contrib/workflow_streams/test_payload_roundtrip.py::test_nested_payload_in_dataclass_fails` — The test supplies custom converters/codecs/interceptors/plugins; those settings need an explicit reproducible factory.
- `tests/contrib/workflow_streams/test_payload_roundtrip.py::test_serialized_payload_fallback_round_trips` — The test supplies custom converters/codecs/interceptors/plugins; those settings need an explicit reproducible factory.
- `tests/contrib/workflow_streams/test_workflow_streams.py::test_topic_handle_payload_passthrough` — The test supplies custom converters/codecs/interceptors/plugins; those settings need an explicit reproducible factory.
- `tests/contrib/workflow_streams/test_workflow_streams.py::test_background_flusher_propagates_payload_codec_error` — The test supplies custom converters/codecs/interceptors/plugins; those settings need an explicit reproducible factory.
- `tests/nexus/test_dynamic_operation.py::test_workflow_caller_routes_named_and_dynamic_operations` — The test supplies custom converters/codecs/interceptors/plugins; those settings need an explicit reproducible factory.
- `tests/nexus/test_dynamic_operation.py::test_workflow_caller_cancels_dynamic_workflow_operation` — The test supplies custom converters/codecs/interceptors/plugins; those settings need an explicit reproducible factory.
- `tests/nexus/test_dynamic_operation.py::test_cancel_by_token_after_tool_removal_and_restart` — The test supplies custom converters/codecs/interceptors/plugins; those settings need an explicit reproducible factory.
- `tests/nexus/test_nexus_worker_shutdown.py::test_nexus_worker_shutdown_while_encoding_failure` — The test supplies custom converters/codecs/interceptors/plugins; those settings need an explicit reproducible factory.
- `tests/nexus/test_nexus_worker_shutdown.py::test_nexus_worker_shutdown_after_failure_build_error` — The test supplies custom converters/codecs/interceptors/plugins; those settings need an explicit reproducible factory.
- `tests/nexus/test_standalone_operations.py::test_interceptor_receives_inputs` — The test supplies custom converters/codecs/interceptors/plugins; those settings need an explicit reproducible factory.
- `tests/nexus/test_temporal_system_nexus.py::test_external_workflow_handle_signal_with_start_workflow_uses_system_nexus` — The test supplies custom converters/codecs/interceptors/plugins; those settings need an explicit reproducible factory.
- `tests/nexus/test_temporal_system_nexus.py::test_signal_with_start_uses_target_workflow_serialization_context` — The test supplies custom converters/codecs/interceptors/plugins; those settings need an explicit reproducible factory.
- `tests/nexus/test_temporal_system_nexus.py::test_signal_with_start_uses_operation_context_for_converter_and_codec` — The test supplies custom converters/codecs/interceptors/plugins; those settings need an explicit reproducible factory.
- `tests/nexus/test_workflow_caller.py::test_start_operation_headers` — The test supplies custom converters/codecs/interceptors/plugins; those settings need an explicit reproducible factory.
- `tests/nexus/test_workflow_caller.py::test_cancel_operation_headers` — The test supplies custom converters/codecs/interceptors/plugins; those settings need an explicit reproducible factory.
- `tests/nexus/test_workflow_caller_errors.py::test_nexus_operation_retried_on_codec_decode_failure` — The test supplies custom converters/codecs/interceptors/plugins; those settings need an explicit reproducible factory.
- `tests/nexus/test_workflow_caller_errors.py::test_nexus_operation_fails_without_retry_on_converter_failure` — The test supplies custom converters/codecs/interceptors/plugins; those settings need an explicit reproducible factory.
- `tests/nexus/test_workflow_caller_errors.py::test_nexus_operation_fails_without_retry_on_codec_input_validation_failure` — The test supplies custom converters/codecs/interceptors/plugins; those settings need an explicit reproducible factory.
- `tests/nexus/test_workflow_caller_errors.py::test_nexus_operation_fails_without_retry_on_converter_input_validation_failure` — The test supplies custom converters/codecs/interceptors/plugins; those settings need an explicit reproducible factory.
- `tests/test_plugins.py::test_replay` — The test supplies custom converters/codecs/interceptors/plugins; those settings need an explicit reproducible factory.
- `tests/test_plugins.py::test_simple_plugin_interceptor_duplication_when_used_on_client_and_worker` — The test supplies custom converters/codecs/interceptors/plugins; those settings need an explicit reproducible factory.
- `tests/test_plugins.py::test_simple_plugin_no_duplication_when_interceptor_in_both_client_and_worker_params` — The test supplies custom converters/codecs/interceptors/plugins; those settings need an explicit reproducible factory.
- `tests/test_plugins.py::test_simple_plugin_no_duplication_in_interceptor_chain` — The test supplies custom converters/codecs/interceptors/plugins; those settings need an explicit reproducible factory.
- `tests/worker/test_interceptor.py::test_worker_interceptor` — The test supplies custom converters/codecs/interceptors/plugins; those settings need an explicit reproducible factory.
- `tests/worker/test_interceptor.py::test_workflow_instance_access_from_interceptor` — The test supplies custom converters/codecs/interceptors/plugins; those settings need an explicit reproducible factory.
- `tests/worker/test_update_with_start.py::test_update_with_start_does_not_encode_shared_interceptor_header_twice` — The test supplies custom converters/codecs/interceptors/plugins; those settings need an explicit reproducible factory.
- `tests/worker/test_workflow.py::test_workflow_buffered_metrics_worker_heartbeat` — The test supplies custom converters/codecs/interceptors/plugins; those settings need an explicit reproducible factory.
- `tests/worker/test_workflow.py::test_workflow_metadata_query_uses_default_payload_converter` — The test supplies custom converters/codecs/interceptors/plugins; those settings need an explicit reproducible factory.
- `tests/worker/test_workflow.py::test_signal_handler_in_interceptor` — The test supplies custom converters/codecs/interceptors/plugins; those settings need an explicit reproducible factory.
- `tests/worker/test_workflow.py::test_workflow_headers_with_codec` — The test supplies custom converters/codecs/interceptors/plugins; those settings need an explicit reproducible factory.

### Deliberate deadlock/debug/eviction/process-state behavior

- `tests/worker/test_breakpoint_hang.py::test_breakpoint_works_in_sandboxed_workflow_in_debug_mode` — This test changes activation/eviction/thread/debug behavior or deliberately blocks execution; exporting requires a separately verified replay setup.
- `tests/worker/test_breakpoint_hang.py::test_breakpoint_quit_continues_workflow_in_debug_mode` — This test changes activation/eviction/thread/debug behavior or deliberately blocks execution; exporting requires a separately verified replay setup.
- `tests/worker/test_breakpoint_hang.py::test_sandboxed_breakpoint_points_at_debug_mode` — This test changes activation/eviction/thread/debug behavior or deliberately blocks execution; exporting requires a separately verified replay setup.
- `tests/worker/test_workflow.py::test_workflow_cancel_activity_then_evict` — This test changes activation/eviction/thread/debug behavior or deliberately blocks execution; exporting requires a separately verified replay setup.
- `tests/worker/test_workflow.py::test_workflow_deadlock` — This test changes activation/eviction/thread/debug behavior or deliberately blocks execution; exporting requires a separately verified replay setup.
- `tests/worker/test_workflow.py::test_workflow_eviction_deadlock` — This test changes activation/eviction/thread/debug behavior or deliberately blocks execution; exporting requires a separately verified replay setup.
- `tests/worker/test_workflow.py::test_cache_eviction_tear_down` — This test changes activation/eviction/thread/debug behavior or deliberately blocks execution; exporting requires a separately verified replay setup.
- `tests/worker/test_workflow.py::test_workflow_eviction_exception` — This test changes activation/eviction/thread/debug behavior or deliberately blocks execution; exporting requires a separately verified replay setup.
- `tests/worker/test_workflow.py::test_workflow_deadlock_interruptible` — This test changes activation/eviction/thread/debug behavior or deliberately blocks execution; exporting requires a separately verified replay setup.
- `tests/worker/test_workflow.py::test_workflow_deadlock_uninterruptible` — This test changes activation/eviction/thread/debug behavior or deliberately blocks execution; exporting requires a separately verified replay setup.
- `tests/worker/test_workflow.py::test_workflow_deadlock_fill_up_slots` — This test changes activation/eviction/thread/debug behavior or deliberately blocks execution; exporting requires a separately verified replay setup.
- `tests/worker/test_workflow.py::test_workflow_eviction_swallow` — This test changes activation/eviction/thread/debug behavior or deliberately blocks execution; exporting requires a separately verified replay setup.
- `tests/worker/test_workflow_deadlock.py::test_workflow_eviction_after_lost_task_done_callback` — This test changes activation/eviction/thread/debug behavior or deliberately blocks execution; exporting requires a separately verified replay setup.

### External payload artifacts required

- `tests/contrib/aws/s3driver/test_s3driver_worker.py::test_s3_driver_workflow_input_key` — Replay needs the external payload objects and a reproducible storage driver, not just history JSON; cloud-driver tests also require optional dependencies/emulators.
- `tests/contrib/aws/s3driver/test_s3driver_worker.py::test_s3_driver_workflow_output_key` — Replay needs the external payload objects and a reproducible storage driver, not just history JSON; cloud-driver tests also require optional dependencies/emulators.
- `tests/contrib/aws/s3driver/test_s3driver_worker.py::test_s3_driver_workflow_activity_input_key` — Replay needs the external payload objects and a reproducible storage driver, not just history JSON; cloud-driver tests also require optional dependencies/emulators.
- `tests/contrib/aws/s3driver/test_s3driver_worker.py::test_s3_driver_workflow_activity_output_key` — Replay needs the external payload objects and a reproducible storage driver, not just history JSON; cloud-driver tests also require optional dependencies/emulators.
- `tests/contrib/aws/s3driver/test_s3driver_worker.py::test_s3_driver_signal_arg_key` — Replay needs the external payload objects and a reproducible storage driver, not just history JSON; cloud-driver tests also require optional dependencies/emulators.
- `tests/contrib/aws/s3driver/test_s3driver_worker.py::test_s3_driver_query_result_key` — Replay needs the external payload objects and a reproducible storage driver, not just history JSON; cloud-driver tests also require optional dependencies/emulators.
- `tests/contrib/aws/s3driver/test_s3driver_worker.py::test_s3_driver_update_result_key` — Replay needs the external payload objects and a reproducible storage driver, not just history JSON; cloud-driver tests also require optional dependencies/emulators.
- `tests/contrib/aws/s3driver/test_s3driver_worker.py::test_s3_driver_child_workflow_input_key` — Replay needs the external payload objects and a reproducible storage driver, not just history JSON; cloud-driver tests also require optional dependencies/emulators.
- `tests/contrib/aws/s3driver/test_s3driver_worker.py::test_s3_driver_identified_casing` — Replay needs the external payload objects and a reproducible storage driver, not just history JSON; cloud-driver tests also require optional dependencies/emulators.
- `tests/contrib/aws/s3driver/test_s3driver_worker.py::test_s3_driver_content_dedup` — Replay needs the external payload objects and a reproducible storage driver, not just history JSON; cloud-driver tests also require optional dependencies/emulators.
- `tests/contrib/aws/s3driver/test_s3driver_worker.py::test_s3_driver_single_workflow_same_key_namespace` — Replay needs the external payload objects and a reproducible storage driver, not just history JSON; cloud-driver tests also require optional dependencies/emulators.
- `tests/contrib/aws/s3driver/test_s3driver_worker.py::test_s3_driver_parent_child_independent_key_namespaces` — Replay needs the external payload objects and a reproducible storage driver, not just history JSON; cloud-driver tests also require optional dependencies/emulators.
- `tests/contrib/aws/s3driver/test_s3driver_worker.py::test_s3_store_failure_surfaces_in_workflow_history` — Replay needs the external payload objects and a reproducible storage driver, not just history JSON; cloud-driver tests also require optional dependencies/emulators.
- `tests/contrib/gcp/gcsdriver/test_gcsdriver_integration.py::test_gcs_workflow_round_trip` — Replay needs the external payload objects and a reproducible storage driver, not just history JSON; cloud-driver tests also require optional dependencies/emulators.
- `tests/nexus/test_temporal_extstore.py::test_nexus_operation_input_offloaded_and_retrieved` — Replay needs the external payload objects and a reproducible storage driver, not just history JSON; cloud-driver tests also require optional dependencies/emulators.
- `tests/nexus/test_temporal_extstore.py::test_nexus_operation_sync_result_offloaded_and_retrieved` — Replay needs the external payload objects and a reproducible storage driver, not just history JSON; cloud-driver tests also require optional dependencies/emulators.
- `tests/nexus/test_temporal_extstore.py::test_nexus_operation_input_reference_encoded_with_codec` — Replay needs the external payload objects and a reproducible storage driver, not just history JSON; cloud-driver tests also require optional dependencies/emulators.
- `tests/nexus/test_temporal_extstore.py::test_nexus_operation_result_reference_encoded_with_codec` — Replay needs the external payload objects and a reproducible storage driver, not just history JSON; cloud-driver tests also require optional dependencies/emulators.
- `tests/nexus/test_temporal_extstore.py::test_nexus_operation_transient_retrieve_failure_recovers` — Replay needs the external payload objects and a reproducible storage driver, not just history JSON; cloud-driver tests also require optional dependencies/emulators.
- `tests/nexus/test_temporal_extstore.py::test_nexus_operation_transient_store_failure_recovers` — Replay needs the external payload objects and a reproducible storage driver, not just history JSON; cloud-driver tests also require optional dependencies/emulators.
- `tests/nexus/test_temporal_extstore.py::test_nexus_operation_store_failure_fails_operation` — Replay needs the external payload objects and a reproducible storage driver, not just history JSON; cloud-driver tests also require optional dependencies/emulators.
- `tests/worker/test_extstore.py::test_extstore_activity_input_no_retrieve` — Replay needs the external payload objects and a reproducible storage driver, not just history JSON; cloud-driver tests also require optional dependencies/emulators.
- `tests/worker/test_extstore.py::test_extstore_activity_result_no_store` — Replay needs the external payload objects and a reproducible storage driver, not just history JSON; cloud-driver tests also require optional dependencies/emulators.
- `tests/worker/test_extstore.py::test_extstore_worker_missing_driver` — Replay needs the external payload objects and a reproducible storage driver, not just history JSON; cloud-driver tests also require optional dependencies/emulators.
- `tests/worker/test_extstore.py::test_extstore_payload_not_found_fails_workflow` — Replay needs the external payload objects and a reproducible storage driver, not just history JSON; cloud-driver tests also require optional dependencies/emulators.
- `tests/worker/test_extstore.py::test_replay_extstore_history_fails_without_extstore` — Replay needs the external payload objects and a reproducible storage driver, not just history JSON; cloud-driver tests also require optional dependencies/emulators.
- `tests/worker/test_extstore.py::test_replay_extstore_history_succeeds_with_correct_extstore` — Replay needs the external payload objects and a reproducible storage driver, not just history JSON; cloud-driver tests also require optional dependencies/emulators.
- `tests/worker/test_extstore.py::test_extstore_reference_payloads_codec_encoded_in_history` — Replay needs the external payload objects and a reproducible storage driver, not just history JSON; cloud-driver tests also require optional dependencies/emulators.
- `tests/worker/test_extstore.py::test_extstore_reference_payloads_use_payload_serialization_context` — Replay needs the external payload objects and a reproducible storage driver, not just history JSON; cloud-driver tests also require optional dependencies/emulators.
- `tests/worker/test_extstore.py::test_replay_extstore_history_fails_with_empty_driver` — Replay needs the external payload objects and a reproducible storage driver, not just history JSON; cloud-driver tests also require optional dependencies/emulators.
- `tests/worker/test_extstore.py::test_replay_extstore_activity_result_fails_without_extstore` — Replay needs the external payload objects and a reproducible storage driver, not just history JSON; cloud-driver tests also require optional dependencies/emulators.
- `tests/worker/test_extstore.py::test_extstore_chained_activities` — Replay needs the external payload objects and a reproducible storage driver, not just history JSON; cloud-driver tests also require optional dependencies/emulators.
- `tests/worker/test_extstore.py::test_tmprl1104_no_extstore` — Replay needs the external payload objects and a reproducible storage driver, not just history JSON; cloud-driver tests also require optional dependencies/emulators.
- `tests/worker/test_extstore.py::test_tmprl1104_with_extstore_download` — Replay needs the external payload objects and a reproducible storage driver, not just history JSON; cloud-driver tests also require optional dependencies/emulators.
- `tests/worker/test_extstore.py::test_tmprl1104_with_extstore_upload` — Replay needs the external payload objects and a reproducible storage driver, not just history JSON; cloud-driver tests also require optional dependencies/emulators.
- `tests/worker/test_extstore.py::test_tmprl1104_with_extstore_download_and_upload` — Replay needs the external payload objects and a reproducible storage driver, not just history JSON; cloud-driver tests also require optional dependencies/emulators.
- `tests/worker/test_extstore.py::test_store_metadata_start_workflow` — Replay needs the external payload objects and a reproducible storage driver, not just history JSON; cloud-driver tests also require optional dependencies/emulators.
- `tests/worker/test_extstore.py::test_store_metadata_signal_with_start` — Replay needs the external payload objects and a reproducible storage driver, not just history JSON; cloud-driver tests also require optional dependencies/emulators.
- `tests/worker/test_extstore.py::test_store_metadata_signal_workflow` — Replay needs the external payload objects and a reproducible storage driver, not just history JSON; cloud-driver tests also require optional dependencies/emulators.
- `tests/worker/test_extstore.py::test_store_metadata_child_workflow` — Replay needs the external payload objects and a reproducible storage driver, not just history JSON; cloud-driver tests also require optional dependencies/emulators.
- `tests/worker/test_extstore.py::test_store_metadata_activity_scheduling` — Replay needs the external payload objects and a reproducible storage driver, not just history JSON; cloud-driver tests also require optional dependencies/emulators.
- `tests/worker/test_extstore.py::test_store_metadata_signal_external_workflow` — Replay needs the external payload objects and a reproducible storage driver, not just history JSON; cloud-driver tests also require optional dependencies/emulators.
- `tests/worker/test_extstore.py::test_store_and_select_contexts_carry_ambient_namespace` — Replay needs the external payload objects and a reproducible storage driver, not just history JSON; cloud-driver tests also require optional dependencies/emulators.
- `tests/worker/test_extstore.py::test_extstore_continue_as_new_result_stored_under_current_run` — Replay needs the external payload objects and a reproducible storage driver, not just history JSON; cloud-driver tests also require optional dependencies/emulators.

### Multiple implementations under one workflow type

- `tests/worker/test_worker.py::test_worker_with_worker_deployment_config` — The test runs multiple implementations registered under the same workflow type; one factory cannot unambiguously replay every execution.
- `tests/worker/test_worker.py::test_worker_deployment_ramp` — The test runs multiple implementations registered under the same workflow type; one factory cannot unambiguously replay every execution.
- `tests/worker/test_worker.py::test_continue_as_new_with_version_upgrade` — The test runs multiple implementations registered under the same workflow type; one factory cannot unambiguously replay every execution.
- `tests/worker/test_worker.py::test_continue_as_new_with_ramping_version` — The test runs multiple implementations registered under the same workflow type; one factory cannot unambiguously replay every execution.
- `tests/worker/test_workflow.py::test_workflow_patch` — The test swaps PrePatch/Patch/DeprecatePatch/PostPatch implementations under the same Temporal workflow type; one factory cannot select the correct implementation for all executions.

### Intentional replay nondeterminism

- `tests/worker/test_replayer.py::test_replayer_workflow_nondeterministic` — The test intentionally uses an implementation that does not replay the generated history.
- `tests/worker/test_replayer.py::test_replayer_multiple_from_client` — The same test runs both valid histories and a should_cause_nondeterminism=True execution; a single factory cannot validate them all.

### Observed replay failure: mutable process globals

- `tests/nexus/test_workflow_caller_cancellation_types.py::test_cancellation_type` — Observed replay failure: workflow code reads the per-test module-global test_context, which is not defined in a fresh interpreter. The selected cancellation mode must become replayable input or a parameter-specific factory.
- `tests/nexus/test_workflow_caller_cancellation_types_when_cancel_handler_fails.py::test_cancellation_type` — Observed replay failure: workflow code reads the per-test module-global test_context, which is not defined in a fresh interpreter. The selected cancellation mode must become replayable input or a parameter-specific factory.
- `tests/worker/test_workflow.py::test_workflow_logging_task_fail` — Observed replay failure: TaskFailOnceWorkflow toggles a module-global failure counter; a fresh replay process raises the intentional task failure again.
- `tests/worker/test_workflow.py::test_workflow_update_task_fails` — Replay validation failed: test-controlled module-global counters intentionally fail a workflow task once, then the test mutates/reuses state. A fresh replay process repeats that task failure.
- `tests/worker/test_workflow.py::test_workflow_update_continue_as_new_fails_task` — Replay validation failed: test-controlled module-global counters intentionally fail a workflow task once, then the test mutates/reuses state. A fresh replay process repeats that task failure.
- `tests/worker/test_workflow.py::test_workflow_logging_trace_identifier` — Replay validation failed: test-controlled module-global counters intentionally fail a workflow task once, then the test mutates/reuses state. A fresh replay process repeats that task failure.

### Inventory correction: no workflow actually created

- `tests/test_client.py::test_rpc_already_exists_error_is_raised` — This test asserts an ALREADY_EXISTS RPC mapping and does not produce a new replayable history.
- `tests/worker/test_activity.py::test_activity_without_decorator` — Activity registration/worker construction is expected to raise TypeError before the helper starts a workflow; the original inventory over-approximated this helper call.
- `tests/worker/test_activity.py::test_sync_activity_process_non_picklable` — Activity registration/worker construction is expected to raise TypeError before the helper starts a workflow; the original inventory over-approximated this helper call.
- `tests/worker/test_activity.py::test_activity_dynamic_duplicate` — Activity registration/worker construction is expected to raise TypeError before the helper starts a workflow; the original inventory over-approximated this helper call.
- `tests/worker/test_update_with_start.py::test_start_update_with_start_empty_details` — execute_multi_operation is patched to raise a synthetic RPCError; no workflow is created. This corrects a false positive in the original inventory.
- `tests/worker/test_update_with_start.py::test_update_with_start_rpc_metadata_and_timeout_forwarded` — execute_multi_operation is patched to raise a synthetic RPCError; no workflow is created. This corrects a false positive in the original inventory.

### No completed workflow task

- `tests/test_runtime.py::test_runtime_task_fail_log_forwarding` — Validated collection produced no replayable history: execution/worker validation or repeated intentional workflow-task failures prevent a completed workflow task.
- `tests/testing/test_workflow.py::test_search_attributes_on_dev_server` — Starts an unregistered string-named workflow only to inspect search attributes; no worker processes a completed workflow task.
- `tests/worker/test_payload_size_limits.py::test_oversized_payload_fails_task_with_error_log` — Validated collection produced no replayable history: execution/worker validation or repeated intentional workflow-task failures prevent a completed workflow task.
- `tests/worker/test_payload_size_limits.py::test_disable_payload_error_limit_sends_to_server` — Validated collection produced no replayable history: execution/worker validation or repeated intentional workflow-task failures prevent a completed workflow task.
- `tests/worker/test_workflow.py::test_workflow_dynamic_config_failure` — Validated collection produced no replayable history: execution/worker validation or repeated intentional workflow-task failures prevent a completed workflow task.
- `tests/worker/test_workflow.py::test_workflow_missing_local_activity` — Validated collection produced no replayable history: execution/worker validation or repeated intentional workflow-task failures prevent a completed workflow task.
- `tests/worker/test_workflow.py::test_workflow_missing_local_activity_no_activities` — Validated collection produced no replayable history: execution/worker validation or repeated intentional workflow-task failures prevent a completed workflow task.

### Parameter-specific workflow registries required

- `tests/worker/test_worker.py::test_worker_deployment_dynamic_workflow_with_pinned_versioning` — workflow_class is parametrized over dynamic implementations; export needs per-parameter factories that preserve the selected dynamic definition.
- `tests/worker/test_worker.py::test_worker_deployment_dynamic_workflow_with_auto_upgrade_versioning` — workflow_class is parametrized over dynamic implementations; export needs per-parameter factories that preserve the selected dynamic definition.
- `tests/worker/test_workflow.py::test_update_in_first_wft_sees_workflow_init` — The worker class varies across workflow-init implementations under one test; factories must be selected per parameter/implementation.

### Sandbox-specific configuration work

- `tests/worker/workflow_sandbox/test_runner.py::test_workflow_sandbox_global_state` — The test varies sandbox restrictions, module state, import passthrough, or dynamically executed workflow code; preserve those cases with explicit factories/parameter markers.
- `tests/worker/workflow_sandbox/test_runner.py::test_workflow_sandbox_restrictions` — The test varies sandbox restrictions, module state, import passthrough, or dynamically executed workflow code; preserve those cases with explicit factories/parameter markers.
- `tests/worker/workflow_sandbox/test_runner.py::test_workflow_sandbox_operator` — The test varies sandbox restrictions, module state, import passthrough, or dynamically executed workflow code; preserve those cases with explicit factories/parameter markers.
- `tests/worker/workflow_sandbox/test_runner.py::test_workflow_sandbox_assert` — The test varies sandbox restrictions, module state, import passthrough, or dynamically executed workflow code; preserve those cases with explicit factories/parameter markers.
- `tests/worker/workflow_sandbox/test_runner.py::test_workflow_sandbox_access_stack` — The test varies sandbox restrictions, module state, import passthrough, or dynamically executed workflow code; preserve those cases with explicit factories/parameter markers.
- `tests/worker/workflow_sandbox/test_runner.py::test_workflow_sandbox_instance_check` — The test varies sandbox restrictions, module state, import passthrough, or dynamically executed workflow code; preserve those cases with explicit factories/parameter markers.
- `tests/worker/workflow_sandbox/test_runner.py::test_workflow_sandbox_with_proto` — The test varies sandbox restrictions, module state, import passthrough, or dynamically executed workflow code; preserve those cases with explicit factories/parameter markers.
- `tests/worker/workflow_sandbox/test_runner.py::test_workflow_sandbox_known_issues` — The test varies sandbox restrictions, module state, import passthrough, or dynamically executed workflow code; preserve those cases with explicit factories/parameter markers.
- `tests/worker/workflow_sandbox/test_runner.py::test_workflow_sandbox_bad_asyncio` — The test varies sandbox restrictions, module state, import passthrough, or dynamically executed workflow code; preserve those cases with explicit factories/parameter markers.
- `tests/worker/workflow_sandbox/test_runner.py::test_workflow_sandbox_task_group_warning` — The test varies sandbox restrictions, module state, import passthrough, or dynamically executed workflow code; preserve those cases with explicit factories/parameter markers.
- `tests/worker/workflow_sandbox/test_runner.py::test_workflow_sandbox_import_default_warnings` — The test varies sandbox restrictions, module state, import passthrough, or dynamically executed workflow code; preserve those cases with explicit factories/parameter markers.
- `tests/worker/workflow_sandbox/test_runner.py::test_workflow_sandbox_import_all_warnings` — The test varies sandbox restrictions, module state, import passthrough, or dynamically executed workflow code; preserve those cases with explicit factories/parameter markers.
- `tests/worker/workflow_sandbox/test_runner.py::test_workflow_sandbox_import_errors` — The test varies sandbox restrictions, module state, import passthrough, or dynamically executed workflow code; preserve those cases with explicit factories/parameter markers.
- `tests/worker/workflow_sandbox/test_runner.py::test_workflow_sandbox_import_suppress_warnings` — The test varies sandbox restrictions, module state, import passthrough, or dynamically executed workflow code; preserve those cases with explicit factories/parameter markers.
- `tests/worker/workflow_sandbox/test_runner.py::test_workflow_sandbox_passthrough_from_import_of_sibling_module` — The test varies sandbox restrictions, module state, import passthrough, or dynamically executed workflow code; preserve those cases with explicit factories/parameter markers.

### Activation/flags/failure/lifecycle configuration work

- `tests/worker/test_workflow.py::test_workflow_cancel_activity_while_workflow_cancelled` — Uses a custom workflow runner to control activation/command ordering; replay requires that runner behavior, not an ordinary default runner.
- `tests/worker/test_workflow.py::test_workflow_logic_flag_enabled_after_replay` — Uses a custom runner and mutates SDK workflow-logic flags between activations/replays; the factory must reproduce the intended initial flag state.
- `tests/worker/test_workflow.py::test_workflow_cancel_and_condition_ready_in_same_activation` — Uses a custom workflow runner to control activation/command ordering; replay requires that runner behavior, not an ordinary default runner.
- `tests/worker/test_workflow.py::test_workflow_cancel_and_child_completion_in_same_activation` — Uses a custom workflow runner to control activation/command ordering; replay requires that runner behavior, not an ordinary default runner.
- `tests/worker/test_workflow.py::test_workflow_patch_activation_callback_must_return_bool` — Intentionally invalid/read-only patch activation callbacks produce workflow-task failures; a positive replay configuration must be defined separately.
- `tests/worker/test_workflow.py::test_workflow_patch_activation_callback_is_read_only` — Intentionally invalid/read-only patch activation callbacks produce workflow-task failures; a positive replay configuration must be defined separately.
- `tests/worker/test_workflow.py::test_workflow_current_build_id_appropriately_set` — Exercises build-ID-dependent replay behavior across worker configurations; build IDs must be preserved explicitly in the replay setup.
- `tests/worker/test_workflow.py::test_unfinished_update_handler` — The helper drives multiple handler/termination scenarios with lifecycle-specific warning/error behavior; each execution needs an explicitly verified handler-state replay setup.
- `tests/worker/test_workflow.py::test_unfinished_signal_handler` — The helper drives multiple handler/termination scenarios with lifecycle-specific warning/error behavior; each execution needs an explicitly verified handler-state replay setup.
- `tests/worker/test_workflow.py::test_unfinished_handler_on_workflow_termination` — The helper drives multiple handler/termination scenarios with lifecycle-specific warning/error behavior; each execution needs an explicitly verified handler-state replay setup.
- `tests/worker/test_workflow.py::test_bad_failure_converter` — Intentionally broken failure conversion creates workflow-task failures; reusing the broken converter makes corpus validation fail rather than yielding a stable positive replay case.

### Telemetry configuration work

- `tests/contrib/opentelemetry/test_meter_provider.py::test_replay_safe_meter_provider_records_query_during_replay` — Worker tracing/plugin configuration and process-global telemetry providers must be reproduced without live span readers/fixtures.
- `tests/contrib/opentelemetry/test_opentelemetry.py::test_workflow_signal_with_start_propagates_trace_headers` — Worker tracing/plugin configuration and process-global telemetry providers must be reproduced without live span readers/fixtures.
- `tests/contrib/opentelemetry/test_opentelemetry.py::test_opentelemetry_tracing` — Worker tracing/plugin configuration and process-global telemetry providers must be reproduced without live span readers/fixtures.
- `tests/contrib/opentelemetry/test_opentelemetry.py::test_opentelemetry_tracing_update_with_start` — Worker tracing/plugin configuration and process-global telemetry providers must be reproduced without live span readers/fixtures.
- `tests/contrib/opentelemetry/test_opentelemetry.py::test_opentelemetry_tracing_nexus` — Worker tracing/plugin configuration and process-global telemetry providers must be reproduced without live span readers/fixtures.
- `tests/contrib/opentelemetry/test_opentelemetry.py::test_opentelemetry_always_create_workflow_spans` — Worker tracing/plugin configuration and process-global telemetry providers must be reproduced without live span readers/fixtures.
- `tests/contrib/opentelemetry/test_opentelemetry.py::test_opentelemetry_benign_exception` — Worker tracing/plugin configuration and process-global telemetry providers must be reproduced without live span readers/fixtures.
- `tests/contrib/opentelemetry/test_opentelemetry.py::test_opentelemetry_baggage_propagation_basic` — Worker tracing/plugin configuration and process-global telemetry providers must be reproduced without live span readers/fixtures.
- `tests/contrib/opentelemetry/test_opentelemetry.py::test_opentelemetry_baggage_propagation_local_activity` — Worker tracing/plugin configuration and process-global telemetry providers must be reproduced without live span readers/fixtures.
- `tests/contrib/opentelemetry/test_opentelemetry.py::test_opentelemetry_baggage_propagation_with_retries` — Worker tracing/plugin configuration and process-global telemetry providers must be reproduced without live span readers/fixtures.
- `tests/contrib/opentelemetry/test_opentelemetry.py::test_opentelemetry_context_restored_after_activity` — Worker tracing/plugin configuration and process-global telemetry providers must be reproduced without live span readers/fixtures.
- `tests/contrib/opentelemetry/test_opentelemetry.py::test_opentelemetry_interceptor_works_if_no_context` — Worker tracing/plugin configuration and process-global telemetry providers must be reproduced without live span readers/fixtures.
- `tests/contrib/opentelemetry/test_opentelemetry.py::test_opentelemetry_context_restored_after_activation_thread_change` — Worker tracing/plugin configuration and process-global telemetry providers must be reproduced without live span readers/fixtures.
- `tests/contrib/opentelemetry/test_opentelemetry_plugin.py::test_otel_tracing_basic` — Worker tracing/plugin configuration and process-global telemetry providers must be reproduced without live span readers/fixtures.
- `tests/contrib/opentelemetry/test_opentelemetry_plugin.py::test_workflow_signal_with_start_propagates_trace_headers` — Worker tracing/plugin configuration and process-global telemetry providers must be reproduced without live span readers/fixtures.
- `tests/contrib/opentelemetry/test_opentelemetry_plugin.py::test_opentelemetry_comprehensive_tracing` — Worker tracing/plugin configuration and process-global telemetry providers must be reproduced without live span readers/fixtures.
- `tests/contrib/opentelemetry/test_opentelemetry_plugin.py::test_otel_tracing_with_added_spans` — Worker tracing/plugin configuration and process-global telemetry providers must be reproduced without live span readers/fixtures.
- `tests/contrib/opentelemetry/test_opentelemetry_plugin.py::test_otel_tracing_workflow_task_failure` — Worker tracing/plugin configuration and process-global telemetry providers must be reproduced without live span readers/fixtures.
- `tests/contrib/opentelemetry/test_opentelemetry_plugin.py::test_otel_tracing_workflow_failure` — Worker tracing/plugin configuration and process-global telemetry providers must be reproduced without live span readers/fixtures.
- `tests/contrib/opentelemetry/test_opentelemetry_plugin.py::test_otel_tracing_rejected_update_and_failed_query` — Worker tracing/plugin configuration and process-global telemetry providers must be reproduced without live span readers/fixtures.
- `tests/contrib/opentelemetry/test_opentelemetry_plugin.py::test_otel_tracing_reset_reapplied_update_span_id` — Worker tracing/plugin configuration and process-global telemetry providers must be reproduced without live span readers/fixtures.

### Existing test/dependency API mismatch

- `tests/nexus/test_dynamic_operation.py::test_dynamic_update_custom_cancel` — Existing test fails with pinned nexus-rpc 1.6.0: operation_handler(dynamic=True) is unsupported. No export opt-in was retained.

## Added exports

| Test definition | Retained histories in validation run |
|---|---:|
| `tests/contrib/pydantic/test_pydantic.py::test_instantiation_inside_sandbox` | 1 |
| `tests/contrib/pydantic/test_pydantic.py::test_round_trip_pydantic_objects` | 2 |
| `tests/contrib/pydantic/test_pydantic.py::test_round_trip_misc_objects` | 1 |
| `tests/contrib/pydantic/test_pydantic.py::test_clone_objects_in_sandbox` | 1 |
| `tests/contrib/pydantic/test_pydantic.py::test_complex_custom_type` | 1 |
| `tests/contrib/pydantic/test_pydantic.py::test_complex_custom_union_type` | 1 |
| `tests/contrib/pydantic/test_pydantic.py::test_pydantic_model_usage_in_workflow` | 1 |
| `tests/contrib/pydantic/test_pydantic.py::test_datetime_usage_in_workflow` | 1 |
| `tests/contrib/pydantic/test_pydantic.py::test_pydantic_model_with_strict_field_inside_sandbox` | 1 |
| `tests/contrib/pydantic/test_pydantic.py::test_no_type_annotations` | 1 |
| `tests/contrib/pydantic/test_pydantic.py::test_validation_error` | 1 |
| `tests/contrib/workflow_streams/test_closed_streams.py::test_workflow_streams_read_after_terminal_cold_replay` | 5 |
| `tests/contrib/workflow_streams/test_closed_streams.py::test_workflow_streams_closed_retention_and_pagination` | 8 |
| `tests/contrib/workflow_streams/test_closed_streams.py::test_workflow_streams_accepted_poll_drains_unread_tail` | 1 |
| `tests/contrib/workflow_streams/test_closed_streams.py::test_workflow_streams_query_is_immediate_while_draining` | 1 |
| `tests/contrib/workflow_streams/test_closed_streams.py::test_workflow_streams_closed_explicit_run_after_workflow_id_reuse` | 2 |
| `tests/contrib/workflow_streams/test_closed_streams.py::test_workflow_streams_missing_query_and_configured_query_rejection` | 2 |
| `tests/contrib/workflow_streams/test_workflow_streams.py::test_activity_publish_and_subscribe` | 1 |
| `tests/contrib/workflow_streams/test_workflow_streams.py::test_structured_type_round_trip` | 1 |
| `tests/contrib/workflow_streams/test_workflow_streams.py::test_subscribe_default_decode_and_raw_value` | 1 |
| `tests/contrib/workflow_streams/test_workflow_streams.py::test_topic_handle_workflow_side_publish_and_subscribe` | 1 |
| `tests/contrib/workflow_streams/test_workflow_streams.py::test_topic_handle_uniqueness_on_workflow_stream` | 1 |
| `tests/contrib/workflow_streams/test_workflow_streams.py::test_topic_filtering` | 1 |
| `tests/contrib/workflow_streams/test_workflow_streams.py::test_subscribe_from_offset_and_per_item_offsets` | 1 |
| `tests/contrib/workflow_streams/test_workflow_streams.py::test_per_item_offsets_with_topic_filter` | 1 |
| `tests/contrib/workflow_streams/test_workflow_streams.py::test_poll_truncated_offset_returns_application_error` | 1 |
| `tests/contrib/workflow_streams/test_workflow_streams.py::test_truncate_past_end_raises_application_error` | 1 |
| `tests/contrib/workflow_streams/test_workflow_streams.py::test_subscribe_recovers_from_truncation` | 1 |
| `tests/contrib/workflow_streams/test_workflow_streams.py::test_truncate_during_waiting_poll_raises_truncated_offset` | 1 |
| `tests/contrib/workflow_streams/test_workflow_streams.py::test_workflow_and_activity_publish_interleaved` | 1 |
| `tests/contrib/workflow_streams/test_workflow_streams.py::test_priority_flush` | 1 |
| `tests/contrib/workflow_streams/test_workflow_streams.py::test_iterator_cancellation` | 1 |
| `tests/contrib/workflow_streams/test_workflow_streams.py::test_activity_subscription_propagates_cancellation` | 1 |
| `tests/contrib/workflow_streams/test_workflow_streams.py::test_context_manager_flushes_on_exit` | 1 |
| `tests/contrib/workflow_streams/test_workflow_streams.py::test_explicit_flush_barrier` | 1 |
| `tests/contrib/workflow_streams/test_workflow_streams.py::test_concurrent_subscribers` | 1 |
| `tests/contrib/workflow_streams/test_workflow_streams.py::test_max_batch_size` | 1 |
| `tests/contrib/workflow_streams/test_workflow_streams.py::test_replay_safety` | 1 |
| `tests/contrib/workflow_streams/test_workflow_streams.py::test_flush_retry_preserves_items_after_failures` | 1 |
| `tests/contrib/workflow_streams/test_workflow_streams.py::test_background_flusher_retries_failed_signal` | 2 |
| `tests/contrib/workflow_streams/test_workflow_streams.py::test_flush_raises_after_max_retry_duration` | 1 |
| `tests/contrib/workflow_streams/test_workflow_streams.py::test_dedup_rejects_duplicate_signal` | 1 |
| `tests/contrib/workflow_streams/test_workflow_streams.py::test_double_init_raises` | 1 |
| `tests/contrib/workflow_streams/test_workflow_streams.py::test_workflow_stream_outside_init_raises` | 1 |
| `tests/contrib/workflow_streams/test_workflow_streams.py::test_truncate_stream` | 1 |
| `tests/contrib/workflow_streams/test_workflow_streams.py::test_ttl_pruning_in_get_stream_state` | 1 |
| `tests/contrib/workflow_streams/test_workflow_streams.py::test_continue_as_new_properly_typed` | 2 |
| `tests/contrib/workflow_streams/test_workflow_streams.py::test_continue_as_new_helper` | 2 |
| `tests/contrib/workflow_streams/test_workflow_streams.py::test_subscribe_retries_while_draining` | 2 |
| `tests/contrib/workflow_streams/test_workflow_streams.py::test_cross_workflow_stream` | 2 |
| `tests/contrib/workflow_streams/test_workflow_streams.py::test_standalone_activity_publish` | 1 |
| `tests/contrib/workflow_streams/test_workflow_streams.py::test_standalone_activity_subscribe` | 1 |
| `tests/contrib/workflow_streams/test_workflow_streams.py::test_poll_more_ready_when_response_exceeds_size_limit` | 1 |
| `tests/contrib/workflow_streams/test_workflow_streams.py::test_subscribe_iterates_through_more_ready` | 1 |
| `tests/contrib/workflow_streams/test_workflow_streams.py::test_cross_namespace_nexus_stream` | 2 |
| `tests/nexus/test_dynamic_creation_of_user_handler_classes.py::test_run_nexus_service_from_programmatically_created_service_handler` | 2 |
| `tests/nexus/test_nexus_client_updates.py::test_nexus_client_updates_when_worker_client_changes` | 1 |
| `tests/nexus/test_nexus_handler_callbacks.py::test_completion_callback_delivers_success` | 1 |
| `tests/nexus/test_nexus_handler_callbacks.py::test_completion_callback_delivers_failure` | 1 |
| `tests/nexus/test_nexus_handler_callbacks.py::test_completion_callback_delivers_cancellation_and_termination` | 2 |
| `tests/nexus/test_nexus_handler_callbacks.py::test_multiple_completion_callbacks_on_operation` | 1 |
| `tests/nexus/test_nexus_handler_callbacks.py::test_raw_value_completion_handler_for_multiple_operations` | 2 |
| `tests/nexus/test_nexus_handler_callbacks.py::test_temporal_operation_completion_handler_starts_activity` | 1 |
| `tests/nexus/test_nexus_handler_callbacks.py::test_temporal_operation_completion_handler_starts_workflow` | 2 |
| `tests/nexus/test_nexus_handler_callbacks.py::test_completion_callback_by_name_with_codec` | 2 |
| `tests/nexus/test_nexus_handler_callbacks.py::test_completion_callback_typed_handler_with_codec` | 1 |
| `tests/nexus/test_nexus_worker_shutdown.py::test_nexus_worker_shutdown` | 1 |
| `tests/nexus/test_nexus_worker_shutdown.py::test_nexus_worker_shutdown_graceful` | 1 |
| `tests/nexus/test_nexus_worker_shutdown.py::test_sync_nexus_operation_worker_shutdown_graceful` | 1 |
| `tests/nexus/test_nexus_worker_shutdown.py::test_is_worker_shutdown` | 1 |
| `tests/nexus/test_signal_link_propagation_e2e.py::test_sync_signal_operation_links` | 2 |
| `tests/nexus/test_signal_link_propagation_e2e.py::test_async_signal_operation_links` | 2 |
| `tests/nexus/test_signal_link_propagation_e2e.py::test_standalone_sync_signal_operation_links` | 1 |
| `tests/nexus/test_signal_link_propagation_e2e.py::test_standalone_async_signal_operation_links` | 1 |
| `tests/nexus/test_signal_link_propagation_e2e.py::test_start_from_handler_attaches_on_conflict_options` | 1 |
| `tests/nexus/test_standalone_operations.py::test_start_async_operation_and_poll_result` | 1 |
| `tests/nexus/test_standalone_operations.py::test_started_workflow_has_link_to_standalone_nexus_operation` | 1 |
| `tests/nexus/test_standalone_operations.py::test_describe_operation` | 1 |
| `tests/nexus/test_standalone_operations.py::test_cancel_operation` | 1 |
| `tests/nexus/test_standalone_operations.py::test_terminate_operation` | 0 |
| `tests/nexus/test_standalone_operations.py::test_list_operations` | 3 |
| `tests/nexus/test_standalone_operations.py::test_count_operations` | 0 |
| `tests/nexus/test_standalone_operations.py::test_get_nexus_operation_handle` | 1 |
| `tests/nexus/test_standalone_operations.py::test_id_conflict_policy_use_existing` | 1 |
| `tests/nexus/test_standalone_operations.py::test_id_conflict_policy_fail` | 0 |
| `tests/nexus/test_temporal_operation.py::test_temporal_operation_start_workflow` | 2 |
| `tests/nexus/test_temporal_operation.py::test_temporal_operation_update_workflow` | 7 |
| `tests/nexus/test_temporal_operation.py::test_temporal_operation_update_workflow_delayed` | 2 |
| `tests/nexus/test_temporal_operation.py::test_start_workflow_update_rejects_non_accepted_wait_for_stage` | 2 |
| `tests/nexus/test_temporal_operation.py::test_temporal_operation_query_workflow` | 2 |
| `tests/nexus/test_temporal_operation.py::test_temporal_operation_cancel_workflow` | 2 |
| `tests/nexus/test_temporal_operation.py::test_customized_temporal_operation_cancel_workflow` | 1 |
| `tests/nexus/test_temporal_operation.py::test_temporal_operation_double_start_raises_handler_err` | 2 |
| `tests/nexus/test_temporal_operation.py::test_temporal_operation_concurrent_start_raises_handler_err` | 2 |
| `tests/nexus/test_temporal_operation.py::test_temporal_operation_failed_start_allows_retry` | 3 |
| `tests/nexus/test_temporal_operation.py::test_temporal_operation_mixed_start_raises_handler_err` | 1 |
| `tests/nexus/test_temporal_operation.py::test_temporal_operation_double_signal_raises_handler_err` | 1 |
| `tests/nexus/test_temporal_operation.py::test_temporal_operation_concurrent_signal_raises_handler_err` | 1 |
| `tests/nexus/test_temporal_operation.py::test_sync_operation_signals_not_limited` | 1 |
| `tests/nexus/test_temporal_operation.py::test_temporal_operation_failed_signal_allows_retry` | 1 |
| `tests/nexus/test_temporal_operation.py::test_temporal_operation_signal_deduped_across_handler_retry` | 2 |
| `tests/nexus/test_temporal_operation.py::test_temporal_operation_sync_result` | 1 |
| `tests/nexus/test_temporal_operation.py::test_temporal_operation_direct_result` | 2 |
| `tests/nexus/test_temporal_operation.py::test_temporal_operation_overloads` | 10 |
| `tests/nexus/test_temporal_operation.py::test_temporal_operation_includes_token_in_callback` | 2 |
| `tests/nexus/test_use_existing_conflict_policy.py::test_multiple_operation_invocations_can_connect_to_same_handler_workflow` | 2 |
| `tests/nexus/test_workflow_caller.py::test_sync_operation_happy_path` | 1 |
| `tests/nexus/test_workflow_caller.py::test_nexus_info_includes_namespace` | 1 |
| `tests/nexus/test_workflow_caller.py::test_workflow_run_operation_happy_path` | 2 |
| `tests/nexus/test_workflow_caller.py::test_workflow_run_operation_headers` | 2 |
| `tests/nexus/test_workflow_caller.py::test_sync_response` | 16 |
| `tests/nexus/test_workflow_caller.py::test_async_response` | 24 |
| `tests/nexus/test_workflow_caller.py::test_untyped_caller` | 24 |
| `tests/nexus/test_workflow_caller.py::test_service_interface_and_implementation_names` | 5 |
| `tests/nexus/test_workflow_caller.py::test_workflow_run_operation_can_execute_workflow_before_starting_backing_workflow` | 3 |
| `tests/nexus/test_workflow_caller.py::test_nexus_operation_summary` | 1 |
| `tests/nexus/test_workflow_caller.py::test_workflow_run_operation_overloads` | 10 |
| `tests/nexus/test_workflow_caller.py::test_workflow_caller_custom_metrics` | 1 |
| `tests/nexus/test_workflow_caller.py::test_workflow_caller_buffered_metrics` | 1 |
| `tests/nexus/test_workflow_caller.py::TestAsyncAndNonAsyncCancel::test_task_executor_operation_cancel_method` | 2 |
| `tests/nexus/test_workflow_caller.py::test_request_deadline_is_accessible_in_operation` | 1 |
| `tests/nexus/test_workflow_caller_error_chains.py::test_errors_raised_by_nexus_operation` | 7 |
| `tests/nexus/test_workflow_caller_errors.py::test_nexus_operation_is_retried` | 4 |
| `tests/nexus/test_workflow_caller_errors.py::test_nexus_operation_fails_without_retry_as_handler_error` | 3 |
| `tests/nexus/test_workflow_caller_errors.py::test_error_raised_by_timeout_of_nexus_start_operation` | 2 |
| `tests/nexus/test_workflow_caller_errors.py::test_error_raised_by_schedule_to_start_timeout_of_nexus_operation` | 1 |
| `tests/nexus/test_workflow_caller_errors.py::test_error_raised_by_start_to_close_timeout_of_nexus_operation` | 1 |
| `tests/nexus/test_workflow_caller_errors.py::test_error_raised_by_timeout_of_nexus_cancel_operation` | 1 |
| `tests/nexus/test_workflow_caller_errors.py::test_rpc_error_fails_without_retry` | 6 |
| `tests/nexus/test_workflow_caller_errors.py::test_rpc_error_is_retried` | 11 |
| `tests/nexus/test_workflow_caller_eviction.py::test_nexus_caller_eviction` | 8 |
| `tests/nexus/test_workflow_run_operation.py::test_workflow_run_operation` | 4 |
| `tests/nexus/test_workflow_run_operation.py::test_request_deadline_is_accessible_in_workflow_run_operation` | 2 |
| `tests/nexus/test_workflow_run_operation.py::test_workflow_run_operation_includes_token_in_callback` | 2 |
| `tests/test_activity.py::test_manual_completion` | 1 |
| `tests/test_activity.py::test_manual_cancellation` | 1 |
| `tests/test_activity.py::test_manual_failure` | 1 |
| `tests/test_activity.py::test_manual_heartbeat` | 1 |
| `tests/test_activity.py::test_terminate` | 1 |
| `tests/test_runtime.py::test_different_runtimes` | 1 |
| `tests/test_runtime.py::test_prometheus_histogram_bucket_overrides` | 1 |
| `tests/test_runtime.py::test_opentelemetry_histogram_bucket_overrides` | 1 |
| `tests/testing/test_timeskipping_v2.py::test_skip_full_run` | 1 |
| `tests/testing/test_timeskipping_v2.py::test_with_time_skipping_disabled` | 1 |
| `tests/testing/test_timeskipping_v2.py::test_fast_forward_with_resume` | 1 |
| `tests/testing/test_timeskipping_v2.py::test_partial_fast_forward_then_unbounded` | 1 |
| `tests/testing/test_timeskipping_v2.py::test_child_workflow_propagates_time_skipping` | 2 |
| `tests/testing/test_timeskipping_v2.py::test_child_workflow_with_propagation_disabled` | 2 |
| `tests/testing/test_timeskipping_v2.py::test_timeskipper_wrapping_local_env_client` | 1 |
| `tests/testing/test_timeskipping_v2.py::test_fast_forward_returns_false_when_workflow_terminates_first` | 1 |
| `tests/testing/test_timeskipping_v2.py::test_fast_forward_accepts_float_duration` | 1 |
| `tests/testing/test_timeskipping_v2.py::test_fast_forward_spans_retries` | 2 |
| `tests/testing/test_timeskipping_v2.py::test_fast_forward_spans_continue_as_new` | 3 |
| `tests/testing/test_timeskipping_v2.py::test_fast_forward_spans_cron_restarts` | 2 |
| `tests/testing/test_timeskipping_v2.py::test_signal_with_start_stamps_time_skipping_config` | 1 |
| `tests/testing/test_timeskipping_v2.py::test_update_with_start_stamps_time_skipping_config` | 1 |
| `tests/testing/test_timeskipping_v2.py::test_get_time_skipping_info_during_workflow` | 1 |
| `tests/testing/test_timeskipping_v2.py::test_get_time_skipping_info_returns_none_when_ts_never_enabled` | 1 |
| `tests/testing/test_timeskipping_v2.py::test_max_session_skip_count_stamped_by_env` | 1 |
| `tests/testing/test_timeskipping_v2.py::test_transition_event_payload` | 1 |
| `tests/testing/test_timeskipping_v2.py::test_child_workflow_started_event_has_state_propagation` | 2 |
| `tests/testing/test_timeskipping_v2.py::test_fast_forward_exceeds_execution_timeout` | 1 |
| `tests/testing/test_timeskipping_v2.py::test_overriding_fast_forward_raises_on_original` | 1 |
| `tests/testing/test_workflow.py::test_workflow_env_time_skipping_basic` | 0 |
| `tests/testing/test_workflow.py::test_workflow_env_time_skipping_manual` | 0 |
| `tests/testing/test_workflow.py::test_workflow_env_time_skipping_heartbeat_timeout` | 0 |
| `tests/testing/test_workflow.py::test_workflow_env_time_skipping_disabled` | 0 |
| `tests/testing/test_workflow.py::test_workflow_env_assert` | 2 |
| `tests/testing/test_workflow_ts_v2.py::test_workflow_env_time_skipping_basic_v2` | 1 |
| `tests/testing/test_workflow_ts_v2.py::test_workflow_env_time_skipping_manual_v2` | 1 |
| `tests/testing/test_workflow_ts_v2.py::test_workflow_env_time_skipping_disabled_v2` | 2 |
| `tests/testing/test_workflow_ts_v2.py::test_workflow_env_time_skipping_basic_via_update_v2` | 1 |
| `tests/worker/test_activity_method_annotations.py::test_activity_method_with_annotated_self` | 1 |
| `tests/worker/test_breakpoint_hang.py::test_workflow_runs_on_pool_thread_without_debug_mode` | 1 |
| `tests/worker/test_breakpoint_hang.py::test_workflow_runs_on_main_thread_in_debug_mode` | 1 |
| `tests/worker/test_payload_size_limits.py::test_payload_size_warning_forwarded` | 1 |
| `tests/worker/test_payload_size_limits.py::test_memo_size_warning_forwarded` | 1 |
| `tests/worker/test_poller_auto_enroll.py::test_poller_autoscaling_auto_enroll` | 1 |
| `tests/worker/test_replayer.py::test_replayer_workflow_not_registered` | 1 |
| `tests/worker/test_worker.py::test_workflows_can_use_default_versioning_behavior` | 1 |
| `tests/worker/test_worker.py::test_worker_deployment_config_without_versioning` | 1 |
| `tests/worker/test_worker.py::test_workflows_can_use_versioning_override` | 1 |
| `tests/worker/test_worker.py::test_child_workflows_can_use_versioning_override` | 16 |
| `tests/worker/test_workflow.py::test_workflow_logging` | 2 |
| `tests/worker/test_workflow.py::test_workflow_stack_trace` | 2 |
| `tests/worker/test_workflow.py::test_workflow_enhanced_stack_trace` | 2 |
| `tests/worker/test_workflow.py::test_workflow_external_enhanced_stack_trace` | 1 |
| `tests/worker/test_workflow.py::test_workflow_cancel_signal_and_timer_fired_in_same_task_ts_v1` | 0 |
| `tests/worker/test_workflow.py::test_workflow_cancel_signal_and_timer_fired_in_same_task_ts_v2` | 1 |
| `tests/worker/test_workflow.py::test_workflow_replace_worker_client` | 2 |
| `tests/worker/test_workflow.py::test_workflow_missing_local_activity_but_dynamic` | 1 |
| `tests/worker/test_workflow.py::test_activity_pause_cancellation_details` | 1 |
| `tests/worker/test_workflow.py::test_activity_pause_unpause` | 1 |
| `tests/worker/test_workflow.py::test_external_activity_cancellation_details` | 1 |
| `tests/worker/test_workflow.py::test_disable_logger_sandbox` | 1 |
