Core: Opted-in ordinary activities can run before Workflow Task completion with ordered command and event reporting. Core retries within the Workflow Task budget and hands unfinished attempts to the server.
Core: Workers can opt into Workflow Task leases. Core uses a lease only when the Server grants it on the current task; otherwise normal Workflow Task deadlines and heartbeating apply. Core commits speculative work when a configured limit or external input requires it, and discards it when the Server invalidates the attempt.
Core: Cancellation of a speculative Activity can be recorded in the same Workflow Task as the result that triggered it.
Core: Core preserves the last heartbeat time and details when handing off a running speculative Activity, then uses the normal Activity heartbeat path with the adopted task token.
Core: Core routes push cancellation to a running Activity after handoff, even if the Activity does not heartbeat again.
Core: Pending speculative Timers hand off to the server when a Workflow Task checkpoints.
Core: Core serializes speculative results with workflow activations and freezes Activity ownership before sending a Workflow Task checkpoint.
Core: Patch markers and Memo or Search Attribute upserts no longer force a Workflow Task checkpoint during speculative execution.
Core: Core preserves Local Activity markers in order with speculative results so serial execution can continue in the same Workflow Task.
Core: Core retains runs with uncommitted speculative work even when the worker is configured with a zero-sized workflow cache.
Core: Core discards unfinished speculative Activities when their Workflow closes instead of handing them off.
Core: Core stops speculative Activity retries past Schedule-to-Close and records why retries stopped, using the Server's case-sensitive failure classification.
Core: Workers can opt in to omitting inputs from checkpoints for speculative Activities whose terminal result commits in the same Workflow Task as their schedule.
