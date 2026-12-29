# Workflow logic flags

This document lists each workflow logic flag in the Python SDK and the behavior that changes when the flag is enabled. Each section compares a run with the flag disabled to a run with the flag enabled.

A run that records a flag keeps the flagged behavior for the rest of its life, including on replay. A run that does not record a flag keeps the disabled behavior.

| Flag | Name                                               | Added                     | Default                                  | Changes                                             |
| ---- | -------------------------------------------------- | ------------------------- | ---------------------------------------- | --------------------------------------------------- |
| 1    | `RAISE_ON_CANCELLING_COMPLETED_ACTIVITY`           | 1.13.0                    | On for all new runs since 1.14.0         | Cancelling an activity whose result already arrived |
| 2    | `PROCESS_WORKFLOW_ACTIVATION_JOBS_AS_SINGLE_BATCH` | 1.31.0                    | Deprecated. On by default in 1.36.0 only | Replaced by flag 4                                  |
| 3    | `DECODE_DATETIME_PROXIES`                          | 1.37.0                    | Off                                      | `datetime` type hints in sandboxed workflows        |
| 4    | `APPLY_ACTIVATION_JOBS_BEFORE_RUNNING_TASKS`       | 2026-11-30 (not released) | Off                                      | Job order, and cancellation versus results          |

## Flag 1: `RAISE_ON_CANCELLING_COMPLETED_ACTIVITY`

Added in 1.13.0. In 1.13.0, the SDK used the flag only to replay histories that already held it, and new runs did not record it. Since 1.14.0, every new run gets this behavior when the case occurs. Histories recorded by 1.13.0 or earlier keep the disabled behavior.

**Scenario.** Workflow code awaits an activity. The activity result arrives, and in the same workflow task, the task that awaits the activity is cancelled. "The same workflow task" means that the events reach the worker in one activation.

|                                  | Disabled                                                                           | Enabled                         |
| -------------------------------- | ---------------------------------------------------------------------------------- | ------------------------------- |
| What the await does              | Returns the activity result                                                        | Raises `asyncio.CancelledError` |
| What happens to the cancellation | It is lost. Later awaits in the task do not see it.                                | The workflow code sees it.      |
| Commands                         | A request to cancel the activity, which has no effect because the activity is done | None for the activity           |

## Flag 2: `PROCESS_WORKFLOW_ACTIVATION_JOBS_AS_SINGLE_BATCH` (deprecated)

Added in 1.31.0. On by default in 1.36.0. Removed from the defaults in 1.36.1. Flag 4 replaces it.

Runs that recorded flag 2 keep its behavior, including on replay, and never record flag 4. Only SDK 1.36.0 recorded flag 2 on new runs.

Flag 2 behaves like flag 4, with these differences:

- A `workflow.wait_condition()` that started before the workflow was cancelled raises `asyncio.CancelledError` when it finishes, in any task. This includes waits behind `asyncio.shield` and waits in signal or update handlers, even though those tasks were not cancelled. A timed wait whose timeout expires after the cancellation also raises `asyncio.CancelledError`, not `asyncio.TimeoutError`.
- A child workflow or Nexus operation start can resolve in the same workflow task as the cancellation. The start then raises, and the SDK sends no cancel request. The child or operation keeps running, and the caller has no handle to cancel it.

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

## Flag 4: `APPLY_ACTIVATION_JOBS_BEFORE_RUNNING_TASKS`

Added on 2026-11-30, not released. Off by default.

A new run on a worker that has both flag 2 and flag 4 uses flag 4. A run never uses both.

### Job order

"The same workflow task" means that the events reach the worker in one activation.

|                                                                                                                              | Disabled                                                                                                                                                                                      | Enabled                                                                                                   |
| ---------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------- |
| Order inside one workflow task                                                                                               | The worker runs workflow code in steps. First patches, then signals and updates, then everything else (timers, activity and child results, cancellation). Workflow code runs after each step. | The worker applies every job in the same order, then runs workflow code once.                             |
| What a signal or update handler sees                                                                                         | The state before the other jobs of the workflow task are applied                                                                                                                              | The state after every job of the workflow task is applied, for example a random seed update after a reset |
| A condition and its timeout in the same workflow task (the signal that makes the condition true arrives with the timer fire) | The condition wins, because the signal handler runs first                                                                                                                                     | The timeout wins                                                                                          |
| Applying a job fails the workflow, for example an activity result that cannot decode to its type                             | Signal and update handlers in the same workflow task run first, and their commands are sent                                                                                                   | Signal and update handlers in the same workflow task do not run                                           |

### Cancellation versus a ready result

Each row describes a cancellation that arrives in the same workflow task as another event. In all rows except the last, it is a workflow cancellation. "The same workflow task" means that the events reach the worker in one activation.

| Event in the same workflow task                                                                            | Disabled                                                                                                          | Enabled                                                                                  |
| ---------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------- |
| A `workflow.wait_condition()` condition becomes true                                                       | The wait returns                                                                                                  | The wait raises `asyncio.CancelledError`                                                 |
| A child workflow result                                                                                    | The await returns the result                                                                                      | The await raises `asyncio.CancelledError`                                                |
| A Nexus operation result                                                                                   | The await returns the result                                                                                      | The await raises `asyncio.CancelledError`                                                |
| A signal to an external or child workflow completes                                                        | The signal call returns. The workflow does not see the cancellation.                                              | The signal call raises `asyncio.CancelledError`                                          |
| A child workflow or Nexus operation starts                                                                 | The start raises, and the SDK sends a cancel request to the child or operation                                    | The start raises, and the SDK sends a cancel request to the child or operation           |
| A child workflow starts, and its result (for example a termination) arrives too                            | The start raises, and the SDK sends a cancel request. Core fails every workflow task with a nondeterminism error. | The start raises, and the SDK sends no cancel request, because the child is already done |
| User code cancels a child workflow or Nexus operation handle in the workflow task that delivers its result | Awaiting the handle returns the result                                                                            | Awaiting the handle can raise `asyncio.CancelledError`                                   |
