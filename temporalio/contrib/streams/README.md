# Stream helpers

> This package is experimental. Its API can change.

`temporalio.contrib.streams` has helpers for the SDK's Stream API. Configure Stores with
`stream_config=temporalio.streams.StreamConfig(stores=[...])`. Use `create_stream` or `get_stream`
on the client or `temporalio.workflow` to get a `Stream`. The `temporalio.streams` module explains
Stores, Producers, attempts, request ids, fencing and offsets.

`temporalio.contrib.workflow_streams` is a separate API that stores events in
Workflow state.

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
