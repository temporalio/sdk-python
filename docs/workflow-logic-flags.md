# Workflow logic flags

This document lists each workflow logic flag in the Python SDK and the behavior that changes when the flag is enabled. Each section compares a run with the flag disabled to a run with the flag enabled.

A run that records a flag keeps the flagged behavior for the rest of its life, including on replay. A run that does not record a flag keeps the disabled behavior.

| Flag | Name                                               | Added                     | Default                           | Changes                                                                        |
| ---- | -------------------------------------------------- | ------------------------- | --------------------------------- | ------------------------------------------------------------------------------ |
| 1    | `RAISE_ON_CANCELLING_COMPLETED_ACTIVITY`           | 1.13.0                    | Applies to all new runs           | Cancelling an activity whose result already arrived                            |
| 2    | `PROCESS_WORKFLOW_ACTIVATION_JOBS_AS_SINGLE_BATCH` | 1.31.0                    | Off. On by default in 1.36.0 only | Job order, and cancellation versus results                                     |
| 3    | `DECODE_DATETIME_PROXIES`                          | 1.37.0                    | Off                               | `datetime` type hints in sandboxed workflows                                   |
| 4    | `APPLY_ACTIVATION_JOBS_BEFORE_RUNNING_TASKS`       | 2026-11-30 (not released) | Off                               | Job order, and cancellation versus results, without the side effects of flag 2 |

## Flag 1: `RAISE_ON_CANCELLING_COMPLETED_ACTIVITY`

Added in 1.13.0. Every new run gets this behavior when the case occurs. Only histories from before 1.13.0 keep the disabled behavior.

**Scenario.** Workflow code awaits an activity. The activity result arrives, and in the same workflow task, the task that awaits the activity is cancelled. "The same workflow task" means that the events reach the worker in one activation.

|                                  | Disabled                                                                           | Enabled                         |
| -------------------------------- | ---------------------------------------------------------------------------------- | ------------------------------- |
| What the await does              | Returns the activity result                                                        | Raises `asyncio.CancelledError` |
| What happens to the cancellation | It is lost. Later awaits in the task do not see it.                                | The workflow code sees it.      |
| Commands                         | A request to cancel the activity, which has no effect because the activity is done | None for the activity           |

## Flags 2 and 4: activation job order

### Flag 2: `PROCESS_WORKFLOW_ACTIVATION_JOBS_AS_SINGLE_BATCH`

Added in 1.31.0. On by default in 1.36.0. Removed from the defaults in 1.36.1. Runs that recorded it in 1.36.0 keep its behavior.

### Flag 4: `APPLY_ACTIVATION_JOBS_BEFORE_RUNNING_TASKS`

Added on 2026-11-30, not released. Off by default.

Flag 4 uses the same job order as flag 2. It sends cancellation only to the task that receives it, so it does not cancel shielded waits or handler waits. It also sends a cancel request for a child or Nexus operation that starts in the same workflow task as the cancellation.

A run uses flag 2 or flag 4, never both. A run that recorded one flag keeps it. A new run on a worker that has both flags uses flag 4.

### Job order

"The same workflow task" means that the events reach the worker in one activation.

|                                                                                                                              | Disabled                                                                                                                                                                                      | Flag 2                                                                                                    | Flag 4         |
| ---------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------- | -------------- |
| Order inside one workflow task                                                                                               | The worker runs workflow code in steps. First patches, then signals and updates, then everything else (timers, activity and child results, cancellation). Workflow code runs after each step. | The worker applies every job in the same order, then runs workflow code once.                             | Same as flag 2 |
| What a signal or update handler sees                                                                                         | The state before the other jobs of the workflow task are applied                                                                                                                              | The state after every job of the workflow task is applied, for example a random seed update after a reset | Same as flag 2 |
| A condition and its timeout in the same workflow task (the signal that makes the condition true arrives with the timer fire) | The condition wins, because the signal handler runs first                                                                                                                                     | The timeout wins                                                                                          | Same as flag 2 |

### Cancellation versus a ready result

All rows describe a workflow cancellation that arrives in the same workflow task as the other event. "The same workflow task" means that the events reach the worker in one activation.

| Event in the same workflow task                                                 | Disabled                                                                                                          | Flag 2                                                                                                                                  | Flag 4                                                                                   |
| ------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------- |
| A `workflow.wait_condition()` condition becomes true                            | The wait returns                                                                                                  | The wait raises `asyncio.CancelledError`                                                                                                | Same as flag 2                                                                           |
| A child workflow result                                                         | The await returns the result                                                                                      | The await raises `asyncio.CancelledError`                                                                                               | Same as flag 2                                                                           |
| A Nexus operation result                                                        | The await returns the result                                                                                      | The await raises `asyncio.CancelledError`                                                                                               | Same as flag 2                                                                           |
| A signal to an external or child workflow completes                             | The signal call returns. The workflow does not see the cancellation.                                              | The signal call raises `asyncio.CancelledError`                                                                                         | Same as flag 2                                                                           |
| A child workflow or Nexus operation starts                                      | The start raises, and the SDK sends a cancel request to the child or operation                                    | The start raises, and the SDK sends no cancel request. The child or operation keeps running, and the caller has no handle to cancel it. | The start raises, and the SDK sends a cancel request to the child or operation           |
| A child workflow starts, and its result (for example a termination) arrives too | The start raises, and the SDK sends a cancel request. Core fails every workflow task with a nondeterminism error. | The start raises, and the SDK sends no cancel request                                                                                   | The start raises, and the SDK sends no cancel request, because the child is already done |

### Waits that the cancellation did not reach

| Scenario                                                                                                                                      | Disabled                           | Flag 2                                                                | Flag 4                             |
| --------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------- | --------------------------------------------------------------------- | ---------------------------------- |
| A `workflow.wait_condition()` behind `asyncio.shield`, whose condition becomes true after the workflow is cancelled                           | The wait finishes without an error | Raises `asyncio.CancelledError`                                       | The wait finishes without an error |
| A `workflow.wait_condition()` in a signal or update handler, or in another task, whose condition becomes true after the workflow is cancelled | The wait finishes without an error | Raises `asyncio.CancelledError`, although that task was not cancelled | The wait finishes without an error |
| The same wait with a timeout that expires after the workflow is cancelled                                                                     | Raises `asyncio.TimeoutError`      | Raises `asyncio.CancelledError`                                       | Raises `asyncio.TimeoutError`      |

### Other changes

The first three rows describe events in the same workflow task. "The same workflow task" means that the events reach the worker in one activation.

| Scenario                                                                                                        | Disabled                                                                                    | Flag 2                                                                                                                                                    | Flag 4                                                                                                                         |
| --------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------ |
| User code cancels a child workflow or Nexus operation handle in the workflow task that delivers its result      | Awaiting the handle returns the result                                                      | Awaiting the handle can raise `asyncio.CancelledError`                                                                                                    | Same as flag 2                                                                                                                 |
| A signal handler finishes, and the main code calls `workflow.all_handlers_finished()` in the same workflow task | Returns `True`                                                                              | Can return `False`, because the handler's done callback has not run yet. `await workflow.wait_condition(workflow.all_handlers_finished)` works with both. | Same as flag 2                                                                                                                 |
| Applying a job fails the workflow, for example an activity result that cannot decode to its type                | Signal and update handlers in the same workflow task run first, and their commands are sent | Signal and update handlers in the same workflow task do not run                                                                                           | Same as flag 2                                                                                                                 |
| `workflow.wait_condition()` with a timeout, on Python 3.11                                                      | The timer uses the exact timeout                                                            | The timer uses the exact timeout                                                                                                                          | The timer rounds to the nearest millisecond, as on Python 3.12 and later. A timeout under 0.5 ms can give a zero-length timer. |

## Flag 3: `DECODE_DATETIME_PROXIES`

Added in 1.37.0. Off by default.

**Scenario.** A sandboxed workflow decodes a payload to a `datetime` type hint. Inside the sandbox, `datetime` is a proxy object, not the real type.

| Payload                                                                                    | Disabled                                                                                                                                                        | Enabled                                                                           |
| ------------------------------------------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------- |
| Workflow input with a `datetime` parameter                                                 | Decoding fails with "Unserializable type during conversion". The workflow task fails, or the workflow fails if the error is one of its failure exception types. | Decodes to `datetime`                                                             |
| Signal input with a `datetime` parameter                                                   | Decoding fails, and the worker drops the signal with a warning                                                                                                  | Decodes to `datetime`, and the handler runs                                       |
| Query input with a `datetime` parameter                                                    | Decoding fails, and the query fails                                                                                                                             | Decodes to `datetime`. Queries follow the flag that the run's workflow tasks use. |
| Typed memo values, dataclass fields and list items of type `datetime`                      | Decoding fails                                                                                                                                                  | Decodes to `datetime`                                                             |
| Any of the above in an unsandboxed workflow, or with the module passed through the sandbox | Decodes to `datetime`                                                                                                                                           | No change                                                                         |
