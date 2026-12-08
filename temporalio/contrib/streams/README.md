# Stream helpers

> This package is experimental. Its API can change.

`temporalio.contrib.streams` has helpers for the SDK's Stream API. Configure Stores with
`stream_config=temporalio.streams.StreamConfig(stores=[...])`. Use `create_stream` or `get_stream`
on the client or `temporalio.workflow` to get a `Stream`. The `temporalio.streams` module explains
Stores, Producers, attempts, request ids, fencing and offsets.

## Store a Producer

`current_producer()` returns the running Activity attempt's Producer. Use
`as_producer` to restore it from heartbeat details. Pass the restored value as
`append(..., producer=...)` when resumed work must keep that Producer.

## Read a Stream

A read needs a body type to decode the Records, so pass `body_type=` or a typed ref
such as `StreamRef[str](id=...)` to `get_stream`. A ref without a body type raises
`TypeError` when read. A Stream from `create_stream` without a body type accepts any
body.

With no `wait`, an iterator asks for its first page right away, then waits up to a
minute for each later page, so a reader at the end of a Stream doesn't busy-loop. An
explicit `wait` applies to every page, and a wait of zero returns one empty page after
another on an idle Stream.

A positive `rpc_timeout` caps the wait of client and Activity reads below that
timeout, so the Store can answer before the timeout fails the read. An Activity that
heartbeats between Records needs a `wait` shorter than its heartbeat timeout, or a
separate heartbeat task.
