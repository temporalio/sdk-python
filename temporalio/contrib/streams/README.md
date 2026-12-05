# Stream helpers

> This package is experimental. Its API can change.

`temporalio.contrib.streams` supports the SDK's Stream API. Configure Stores with
`stream_config=temporalio.streams.StreamConfig(stores=[...])`. Use `create_stream` or `get_stream`
on the client or `temporalio.workflow` to get a `Stream`.

`temporalio.contrib.workflow_streams` is a separate API that stores events in
Workflow state.

## `BufferedAppender`

Use `BufferedAppender` in client or Activity code to combine frequent appends.

```python
from temporalio.contrib.streams import BufferedAppender

async with BufferedAppender(stream) as tokens:
    async for token in model_tokens():
        tokens.append(token)
```

`append` returns immediately. When no write is active, the appender starts one on
the next turn of the event loop with the buffered Records. Records that arrive
during a write form the next batch. Writes are sequential.

`async with` flushes before exit. Without it, call `await tokens.flush()` before
the Activity ends. Otherwise the last write can run after the Activity ends, even
after a write of a later attempt, and nobody gets its error.

The buffer has no size limit. Await `flush()` periodically if the producer is
faster than the Store. Set the appender's `max_batch_records` to stay within the
client's batch count limit. The client's byte limits still apply.

A failed batch stops later writes. Later `append` and `flush` calls raise that
error, or `RuntimeError` if the write was cancelled. `unwritten` counts Records
in the failed batch and the remaining buffer. The Store may have accepted the
failed batch if only its response was lost.

Workflow code batches values in one Stream `append` call.

## Store a Producer

`current_producer()` returns the running Activity attempt's Producer. Use
`as_producer` to restore it from heartbeat details. Pass the restored value as
`append(..., producer=...)` when resumed work must retain that Producer.

A `WorkflowProducer` includes `workflow_task_id` so readers can distinguish
retries from separate Workflow Tasks. The SDK sets it to the started event ID of the
last completed Workflow Task, or zero for the first task. Each retry has its own
`attempt`.

## Read a Stream

Pass `body_type=` or a typed ref such as `StreamRef[str](id=...)` to `get_stream`.
A ref without a body type raises `TypeError` when read. A Stream from
`create_stream` without a body type accepts any body.

A Stream has no close. Stop at the application's terminal Record or cancel the
iterator. `read` and `read_pages` continue after empty pages. `read_pages` yields
those pages. `read_page` returns one page and has no default wait.

With no `wait`, an iterator requests its first page immediately. Later requests
wait up to one minute. An explicit `wait` applies to every page. Zero disables
waiting, so an idle Stream produces repeated empty pages. Client iterators yield
to the event loop between them so cancellation can run.

A positive `rpc_timeout` caps client and Activity waits below the timeout. An
Activity that heartbeats between Records needs a shorter `wait` than its
heartbeat timeout, or a separate heartbeat task.

## Workflow calls

- Appends are at-least-once. A Workflow Task retry can write its batch again.
- Store outages and missing Stores fail the Workflow Task. Workflow code cannot suppress those failures.
- Create and describe calls use Local Activities and pass through Worker interceptors.
- Await each call before the Workflow completes. Calls left pending can be dropped.

## Workflow reads

A waiting read can delay Signal handling until it returns or the Worker's
`stream_read_time` expires. At that limit, `read_page` returns an empty page.
Iterators can continue across Workflow Tasks. Each page adds a result to History,
so short waits on an idle Stream can make History grow quickly.

Live pages default to 256 Records and 4 MiB, with a 16 MiB byte cap. A live read
fails if a Record exceeds `StreamConfig.max_record_bytes`. Replay preserves
recorded successes if the limits decrease.

Replay reads the original Records from the Store again and checks their contents.
Retention must cover the Workflow's life and any later replay, query or reset.
Values in Workflow state do not remove this Store dependency.

A body that doesn't match the declared type fails the Workflow Task.
