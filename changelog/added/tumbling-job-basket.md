Add flag-controlled workflow activation processing (workflow logic flag 4). With the flag, signal and update handlers no longer run before other jobs delivered in the same workflow task. The flag remains disabled by default in this release.
With flag 4, cancellation takes priority over a condition, child workflow result or Nexus operation result that becomes ready in the same workflow task.
Unlike flag 2, flag 4 cancels only the task that receives the cancellation. A `workflow.wait_condition()` call that is shielded or in another task, such as a signal or update handler, can therefore finish after cancellation.
With flag 4, a signal to an external or child workflow raises `asyncio.CancelledError` when it completes in the same workflow task as a workflow cancellation. Previously, a successful signal call returned and the workflow did not see the cancellation.
With flag 4, cancelling a child workflow or Nexus operation handle in the workflow task that delivers its result can take priority over the result. Awaiting the handle then raises `asyncio.CancelledError` instead of returning the result.
With flag 4, `workflow.all_handlers_finished()` can return `False` more often in the workflow task where a signal handler finishes. Use `await workflow.wait_condition(workflow.all_handlers_finished)` instead.
With flag 4, signal and update handlers do not run if applying another job in the same workflow task fails the workflow.
With flag 4 on Python 3.11, `workflow.wait_condition()` timeouts round to the nearest millisecond, as on Python 3.12 and later.
