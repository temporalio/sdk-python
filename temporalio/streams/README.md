# Streams

> This package is experimental. Its API can change.

Configure Stores with `stream_config=temporalio.streams.StreamConfig(stores=[...])`. Use
`create_stream` or `get_stream` on the client or in `temporalio.streams.workflow` to get a
`Stream`. The `temporalio.streams` package explains Stores, Producers, attempts, request ids,
sequences, fencing and offsets.

## Keep a Producer across attempts

`current_producer()` returns the running Activity attempt's Producer. To keep it in a
later attempt, store it and pass it back as `append(..., producer=...)`. Heartbeat
details come back without a type hint, so heartbeat the Producer as a payload and
convert it back with the `Producer` type:

```python
from temporalio import activity
from temporalio.streams import Producer, current_producer

activity.heartbeat(activity.payload_converter().to_payload(current_producer()))

# In a later attempt:
details = activity.info().heartbeat_details
if details:
    producer = activity.payload_converter().from_payload(details[0], Producer)
```

A `WorkflowProducer` includes `workflow_task_id` so readers can distinguish
retries from separate Workflow Tasks. Core sets it to the started event ID of the
last completed Workflow Task, or zero for the first task. Each retry has its own
`attempt`.

## Read a Stream

A read needs a body type to decode the Records, so pass `body_type=` or a typed ref
such as `StreamRef[str](id=...)` to `get_stream`:

```python
from temporalio.streams import StreamRef

stream = client.get_stream(StreamRef[str](id="orders"))
last_offset = b""  # Or use the offset of the last Record you handled.
records = stream.read(after_offset=last_offset)
async for record in records:
    await handle(record.body)
    last_offset = record.offset
```

A ref without a body type raises `TypeError` when read. A Stream from `create_stream`
without a body type accepts any body.

`read` returns an async iterator of the Records after `after_offset`. At the end of the
Stream, it waits for the next Record with no time limit. To close the iterator, call
`await records.aclose()`.

To read only the Records that a Stream has now, call `describe` and stop at its
`last_offset`. If the Stream is empty or you already read up to that offset, skip the
read, because it would wait for a new Record:

```python
last_offset = b""  # Or use the offset of the last Record you handled.
end = (await stream.describe()).last_offset
if end and end != last_offset:
    async for record in stream.read(after_offset=last_offset):
        await handle(record.body)
        last_offset = record.offset
        if last_offset == end:
            break
```

- The read starts with the first `anext`. `read` itself doesn't call the Store.
- `max_records` and `max_bytes` limit each page. They don't limit how many Records the
  iterator returns.
- To limit the wait for a Record, use `await asyncio.wait_for(anext(records), 30)`. A
  timeout doesn't lose or repeat a Record. The next `anext` continues after the last
  Record that the iterator returned.
- If the Store refuses the read, `anext` raises a `StreamError` with a reason such as
  `NOT_FOUND`. To read again from the same offset, call `anext` again.
- If a body doesn't convert to the body type, `anext` raises the error of the converter.
  The next `anext` tries the same Record again. To get past it, start a new `read` with
  another body type, after the offset of the last Record that you received.
- Calling `anext` or `aclose` while another `anext` of the same iterator is running
  raises `RuntimeError`. To close the iterator then, cancel the pending `anext` and
  await it first.

### Read in client and Activity code

- The iterator reads one page at a time from the Store. `rpc_metadata` and `rpc_timeout`
  apply to the request of each page. One `anext` can make several requests, so
  `rpc_timeout` doesn't limit how long it waits.
- During a Store outage, `anext` raises a `StreamError` with the reason
  `STORE_UNAVAILABLE`. Wait before you call `anext` again.
- A `break` out of `async for` leaves nothing open in the Store.

### Read in Workflow code

Get the Stream with `get_stream` of `temporalio.streams.workflow`. Its `read` doesn't
take `rpc_metadata` or `rpc_timeout`. You can't read in a Query handler or an Update
validator.

- The first `anext` opens a subscription in Core. If no Record arrives for a short time,
  the Workflow Task completes while the run is still waiting. When the next Record
  arrives, the Store tells the SDK, and the SDK wakes the run.
- During a Store outage, `anext` doesn't raise an error. The SDK waits on a Timer and
  then reads again.
- If a body doesn't convert, the error of the converter fails the Workflow Task by
  default.
- A `break` out of `async for` leaves the subscription open until the run ends. The
  iterator keeps the unread Records of its page, and the next `anext` continues with
  them. If no `anext` awaits the subscription when the Workflow Task completes, Core
  drops the Records that it read ahead. It reads them again when an `anext` needs them.
  To end the subscription before the run ends, call `await records.aclose()` or use
  `contextlib.aclosing`.
- If the Stream expires while the run waits between Workflow Tasks, the run doesn't wake
  up. `anext` raises the refusal in the next Workflow Task. If the Stream can expire,
  use a timeout on `anext`.
- A page has up to 256 Records. If Workflow code runs for 2 seconds without waiting for
  something, such as a Timer, the SDK fails the Workflow Task as a potential deadlock.
  An `anext` that returns the next Record of a page doesn't wait. If your code does much
  work for each Record, pass a lower `max_records`.

A read in Workflow code has these requirements:

- The Store implements `due_watches` and `remove_watches` (see `StreamStore`). Without
  them, the read fails the Workflow Task.
- The server supports standalone Activities. Core uses one to run the notifier, which
  wakes the waiting runs. A Worker with Workflows runs one more Activity poller for each
  Store with watches, even if its Workflows only append.
- The Store keeps the Records for as long as you replay the runs that read them. A
  replay reads the same Records from the Store again. If a Record is missing, or its
  offset or body changed, the Workflow Task fails.

Some advice for Workflows that read:

- Pass the Stream id in the Workflow input, because a replay must read the same Stream.
- When `workflow.info().is_continue_as_new_suggested()` returns true, continue as new
  and pass the last offset to the new run. A replay reads all the Records of the run
  again, so the SDK also suggests it after a run has read many Records.
- If the Workflow waits for a reply to Records that it appended, flush them first. If
  the Store refuses the append, the flush raises an error. Without the flush, the
  Workflow could wait for a reply that can't arrive.

## Intercept Stream calls

Stream calls go to a Store, not to the server, so a client `OutboundInterceptor` gets
them in their own hooks. These are `start_create_stream`, `start_append_records`,
`start_flush_stream`, `start_read_records` and `start_describe_stream`. Each one takes
the typed request of its call. All of them except `start_append_records` and
`start_read_records` return the typed response. A `WorkflowOutboundInterceptor` has the
same hooks for Workflow code.

- `start_append_records` returns nothing, because an append doesn't wait for the Store.
- `start_read_records` runs once per `read`, not once per page. It returns an iterator
  that an interceptor can wrap. The SDK chooses how long to wait for each page and
  ignores the `wait` of the request.
- `start_flush_stream` gets no `rpc_metadata` or `rpc_timeout`, because a flush makes no
  Store call.
- Stream calls don't reach `start_nexus_operation` or the other generic Nexus hooks.
- In a client, each call of the next interceptor for a create has a new request id. If
  the first call creates the Stream but its response is lost, a second call raises
  `ALREADY_EXISTS`. With `StreamIdConflictPolicyUseExisting`, the second call returns
  the existing Stream with `created=False`.
- Don't call the next interceptor twice for an append. Each call gets a new request id,
  so the Store writes the Records twice.

## Client and Activity appends

- An append doesn't wait for a flush. The SDK encodes its Records and then calls the
  Store. The append stays pending until the Store responds. The SDK doesn't retry a
  failed append, and a refusal doesn't stop the appends after it.
- A flush waits for the appends before it. It raises the first failure among them that
  no flush raised. Otherwise it returns the last offset that the Store returned for this
  Producer and Stream. `last_offset` is `None` if the client has no such offset.
- A flush waits only for the appends of its Producer. If you pass `producer=` to
  `append`, pass the same Producer to `flush`.
- A flush has no timeout. To stop the wait, cancel the flush, such as with
  `asyncio.timeout()`. The SDK then drops the pending appends of the Producer to the
  Stream, the newest first. The next flush raises an error for the drop.
- If the Store call of an append takes longer than its `rpc_timeout`, the SDK drops that
  append, and each pending append that the Producer made to the Stream after it. It drops
  the newest first. The next flush raises an error for the drop.
- The Store can still write a dropped append, if it already sent the request for it.
- A client or an Activity can't append with the Producer of a Workflow Task. Only Core
  sets the `sequence` that such an append needs, so the next flush raises
  `INVALID_ARGUMENT`.
- Outside an Activity, all asyncio tasks that use a client share its default Producer.
  If one of them cancels a waiting flush, the SDK drops the pending appends of all of
  them to the Stream. Appends with another `producer=` go on.
- Flush before an Activity ends. If an attempt ends without a flush, the Worker logs a
  warning for each Stream that has a failed append of the attempt. If an append to the
  Stream is still pending, it goes on, and the Worker logs no failure for that Stream,
  not even one from before the end of the attempt. A flush with the same Producer still
  raises the failure, unless the client dropped it to make room for another Producer.
  For an append with another `producer=`, the Worker logs nothing, and only a flush with
  that Producer raises the failure.
- The Worker doesn't clean up after an Activity that completes asynchronously, after an
  Activity in a process pool, or after a task that outlives its Activity attempt. Their
  failed appends stay in the client until a flush raises the failure.
- A client keeps at most 1,024 append lines, one for each Stream and Producer with its
  attempt. To make room for a new line, it drops the least recently used line that has
  no pending append and no failure that no flush raised. If there is no such line,
  `append` raises a `RuntimeError`. A dropped line loses its last offset.
- The SDK doesn't limit the bytes of pending appends. During a Store outage they stay
  in memory, so flush often or pass an `rpc_timeout`.

## Workflow calls

- `append` doesn't wait for the Store. The append is pending until the Store wrote it.
  Core completes the Workflow Task without waiting for pending appends, unless new
  appends don't fit under `max_pending_append_bytes`.
- `read` returns an iterator that waits for Records (see "Read in Workflow code").
- `flush` keeps the Workflow Task open until the Store wrote each append before it. It
  returns the last offset.
- The Store writes the appends of a run to a Stream in the order of the calls, also
  across Workflow Tasks.

### A refused append

```python
stream.append(a)
stream.append(b)
await stream.flush()
```

Suppose the Store refuses `a`, such as with `NOT_FOUND` for a Stream that doesn't exist.

1. `a` stays pending, and `b` waits for it. The Store doesn't write `b` before `a`.
2. The flush raises the refusal as a `StreamError`. The Workflow Task doesn't fail.
3. Workflow code fixes the cause and flushes again.
4. Core sends `a` again, and then `b`. The flush returns.

Don't append `a` or `b` again after the failed flush. Both are still pending, so the Store
would write them twice.

Even if Workflow code doesn't flush again, Core retries the refused append. The first
retry comes after 1 second, and the delay doubles after each refusal, up to 1 minute. A
new flush ends the delay. Core also logs a warning for the refused append.

If the Store doesn't respond to the oldest pending append within
`WorkflowStreamStoreConfig.outage_deadline`, a flush raises `STORE_UNAVAILABLE`. The
appends stay pending then too, so flush again after a Timer.

This loop creates a missing Stream, and waits for the end of an outage:

```python
from datetime import timedelta

from temporalio import workflow
from temporalio.api.enums.v1 import StreamErrorReason
from temporalio.nexus.system.stream_service import StreamIdConflictPolicy
from temporalio.streams import StreamError
from temporalio.streams.workflow import create_stream

stream.append(order)
delay = timedelta(seconds=30)
while True:
    try:
        offset = (await stream.flush()).last_offset
        break
    except StreamError as err:
        if err.reason == StreamErrorReason.STREAM_ERROR_REASON_NOT_FOUND:
            # Another Workflow can create the Stream first, so take an existing one.
            policy = StreamIdConflictPolicy.StreamIdConflictPolicyUseExisting
            await create_stream(id="orders", body_type=str, id_conflict_policy=policy)
            continue
        if err.reason != StreamErrorReason.STREAM_ERROR_REASON_STORE_UNAVAILABLE:
            raise
    # The append is still pending, so flush again instead of appending the order again.
    # Without the Timer, the flush fails immediately until the service is back.
    await workflow.sleep(delay)
    delay = min(delay * 2, timedelta(minutes=10))
```

### If the Store keeps refusing an append

Core sends no other append of the run to the Stream until the Store accepts the refused
one. To drop the pending appends, Workflow code can do one of these:

- Continue-As-New. Core drops the pending appends, and the new run starts with none.
- Fail the Workflow Task that made the refused append, while it is still open. Core
  drops the pending appends of the failed attempt, and the retry makes its appends again
  as a new attempt. If that Workflow Task already completed, the refused append stays
  pending, even if a later Workflow Task fails.

An uncaught `StreamError` fails the Workflow. To fail only the Workflow Task, raise
another error, such as `raise RuntimeError("retry the Workflow Task") from err`.

### Other rules

- Flush before the Workflow completes or continues as new. When Workflow code ends the
  run, Core doesn't wait for the pending appends. It drops them, so their Records can be
  missing from the Stream. The Store can still write a dropped append, if it already
  sent the request for it.
- An append with no value, or one that is over a limit of `StreamConfig`, fails the
  Workflow Task with the cause `WORKFLOW_TASK_FAILED_CAUSE_STREAM_FAILURE`. Workflow
  code can't catch this failure. Each retry fails too, until a Worker with fixed code or
  higher limits runs the Workflow Task.
- If other appends to a Store are pending and new ones would pass its
  `max_pending_append_bytes`, Core waits to send the new ones and keeps the Workflow
  Task open. If they still don't fit at the Workflow Task heartbeat, Core fails the
  Workflow Task with the same cause. A flush can still raise the failure of an append
  that Core already sent.
- Appends are at-least-once. A Workflow Task retry can write its appends again, as a
  later attempt of the same Producer.
- Core has no command for create and describe, so they run as Local Activities and pass
  through Worker interceptors. During a Store outage, they raise a `RuntimeError`.
- A Stream call raises a `ValueError` if the Worker has no Store for it. Like the
  `RuntimeError` of an outage, this error fails the Workflow Task, unless Workflow code
  catches it or the Workflow's failure exception types include it.
- Exceptions from the Store selector propagate to Workflow code.
