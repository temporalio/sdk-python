Core: Task polls now measure the 60-second grace for non-retryable errors from the first such error, not from the start of the poll. An error ending a long poll no longer stops the worker at once.
Core: Avoid an extra task poll when shutdown races with a task slot becoming available.
Core: A cancellation request for an already terminated Child Workflow no longer fails the parent Workflow Task.
Core: Canceling an external Workflow Signal whose delivery has already failed no longer fails the sending Workflow Task.
Core: Cancelling a child workflow after it has continued-as-new now requests cancellation of the child's latest run rather than the original run, so the cancellation takes effect.
