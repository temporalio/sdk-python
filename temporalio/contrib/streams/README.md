# Stream helpers

> This package is experimental. Its API can change.

`temporalio.contrib.streams` has helpers for the SDK's Stream API. Configure Stores with
`stream_config=temporalio.streams.StreamConfig(stores=[...])`. Use `create_stream` or `get_stream`
on the client or `temporalio.workflow` to get a `Stream`. The `temporalio.streams` module explains
Stores, Producers, attempts, request ids, fencing and offsets.

`temporalio.contrib.workflow_streams` is a separate API that stores events in
Workflow state.

## `BufferedAppender`

Each append is one Store call. `BufferedAppender` turns the frequent appends of client or Activity
code into fewer, larger calls.

```python
from temporalio.contrib.streams import BufferedAppender

async with BufferedAppender(stream) as tokens:
    async for token in model_tokens():
        tokens.append(token)
```

`append` returns immediately. When no write is running, the appender starts one on
the next turn of the event loop with the buffered Records. Records that arrive
during a write form the next batch. Writes run one at a time, so Records keep their
order.

`async with` flushes before exit. Without it, call `await tokens.flush()` before
the Activity ends. Otherwise the last write can run after the Activity ends, even
after a write of a later attempt, and nobody gets its error.

The buffer has no size limit. Await `flush()` from time to time if the code appends
faster than the Store writes. Set the appender's `max_batch_records` to stay within the
client's batch count limit. The client's byte limits still apply.

A failed batch stops later writes, so readers never see a gap. Later `append` and
`flush` calls raise that error, or `RuntimeError` if the write was cancelled.
`unwritten` counts the Records in the failed batch and the buffer behind it. The
Store may still have the failed batch, if only its answer got lost.

Workflow code doesn't use the appender. It passes all its values to one `append` call.

## Store a Producer

`current_producer()` returns the running Activity attempt's Producer. Use
`as_producer` to restore it from heartbeat details. Pass the restored value as
`append(..., producer=...)` when resumed work must keep that Producer.

## Read a Stream

A read needs a body type to decode the Records, so pass `body_type=` or a typed ref
such as `StreamRef[str](id=...)` to `get_stream`. A ref without a body type raises
`TypeError` when read. A Stream from `create_stream` without a body type accepts any
body.

A Stream has no close, so a reader can't tell that no more Records will come. Stop
at a last Record that the application defines, or cancel the iterator. `read` and
`read_pages` go on after empty pages, and `read_pages` yields them. `read_page`
returns one page and has no default wait.

With no `wait`, an iterator asks for its first page immediately, then waits up to
one minute for each later page, so a reader at the end of a Stream doesn't poll in a
busy loop. An explicit `wait` applies to every page. A wait of zero doesn't wait, so
an idle Stream gives one empty page after another. A client iterator yields to the
event loop only when its Store call does. So with a wait of zero, a Store that answers
without awaiting anything, such as `MemoryStreamStore`, can keep the loop busy on an
idle Stream.

A positive `rpc_timeout` caps the wait of client and Activity reads below that
timeout, so the Store can answer before the timeout fails the read. An Activity that
heartbeats between Records needs a `wait` shorter than its heartbeat timeout, or a
separate heartbeat task.
