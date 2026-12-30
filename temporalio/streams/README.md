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
async for record in stream.read(after_offset=last_offset):
    await handle(record.body)
    last_offset = record.offset
```

A ref without a body type raises `TypeError` when read. A Stream from `create_stream`
without a body type accepts any body.

`read` returns an async iterator of the Records after an offset, which also has an
`aclose` method. It waits for the next Record as long as it takes, because a Stream has
no end.

To read only the Records that a Stream has now, stop at the last offset that `describe`
returns. Skip the read if there is no Record after your offset, because it would wait:

```python
end = (await stream.describe()).last_offset
if end and end != last_offset:
    async for record in stream.read(after_offset=last_offset):
        await handle(record.body)
        last_offset = record.offset
        if last_offset == end:
            break
```

- `read` itself makes no call. The first `anext` does.
- `max_records` and `max_bytes` limit one page, not the whole read.
- For a timeout, use `asyncio.wait_for(anext(records), 30)`. The next `anext` continues
  with the next Record, so a timeout loses no Record and repeats none.
- If the Store refuses the read, such as with `NOT_FOUND`, `anext` raises a `StreamError`.
  The next `anext` reads again after the last Record that the iterator returned.
- If a body doesn't convert to the body type, `anext` raises the error of the converter,
  and raises it again on each later call. To get past the Record, start a `read` with
  another body type.
- While an `anext` of an iterator waits, a second `anext` and an `aclose` of it raise
  `RuntimeError`. To close it then, cancel the `anext` and await it first.

### Read in client and Activity code

- The iterator reads one page at a time from the Store. `rpc_metadata` and `rpc_timeout`
  apply to the call of each page, so `rpc_timeout` doesn't limit how long `anext` waits.
- During an outage of the storage service, `anext` raises a `StreamError` with
  `STORE_UNAVAILABLE`. Wait before the next `anext`.
- A `break` out of `async for` leaves nothing open in the Store.

### Read in Workflow code

Get the Stream with `get_stream` of `temporalio.streams.workflow`. Its `read` has no
`rpc_metadata` and no `rpc_timeout`.

- The first `anext` opens a subscription in Core. While a run waits for a Record, it has no
  Workflow Task after a short time. The Store then tells the SDK about the next Record,
  and the SDK wakes the run.
- During an outage of the storage service, `anext` raises nothing. The SDK starts a Timer
  and reads again after it.
- By default, a body that doesn't convert fails the Workflow Task.
- A `break` out of `async for` leaves the subscription open, which costs nothing. It ends
  with the run. `await records.aclose()` ends it earlier.
- If the Stream expires while the run waits for a Record, nothing wakes the run. It gets
  the refusal only in its next Workflow Task. If the Stream can expire, use a timeout on
  `anext`.
- An activation of Workflow code that takes 2 seconds fails the Workflow Task. A page has
  up to 256 Records. If the code does much work for each Record without an `await` on a
  Timer or a call, pass a lower `max_records`.

Workflow code can't read in a query handler or in an Update validator.

A read in Workflow code has these requirements:

- The Store has `due_watches` and `remove_watches` (see `StreamStore`). Without them, the
  read fails the Workflow Task.
- The server has standalone Activities, because the SDK runs the notifier that wakes the
  runs in one. A Worker with Workflows runs one more Activity poller for each Store with
  watches, also if its Workflows only append.
- The retention of the Stream outlives each run that reads it. A replay reads the same
  Records from the Store again. If they are gone, the Workflow Task fails.

Some advice for Workflows that read:

- Pass the Stream id in the Workflow input. A replay must read the same Stream.
- A replay reads all the Records of the run again. So continue as new when
  `workflow.info().is_continue_as_new_suggested()` is true, and pass the last offset to
  the new run. Many read Records also make the SDK suggest it.
- If the Workflow waits for a reply to Records that it appended, flush them first. The
  flush raises a refusal, and without it the Workflow could wait for a reply that can't
  come.

## Intercept Stream calls

Stream calls go to a Store, not to the server, so a client `OutboundInterceptor` gets
them in their own hooks. These are `start_create_stream`, `start_append_records`,
`start_flush_stream`, `start_read_records` and `start_describe_stream`. Each one takes
the typed request of its call and returns the typed response. A
`WorkflowOutboundInterceptor` has the same hooks for Workflow code.

- `start_append_records` returns nothing, because an append doesn't wait for its result.
- `start_read_records` runs one time per `read`, not for each page. It returns the
  iterator of the read, which an interceptor can wrap. The SDK sets the wait of each page
  and ignores a `wait` in the request.
- `start_flush_stream` gets no `rpc_metadata` or `rpc_timeout`, because a flush makes no
  Store call.
- Stream calls don't reach `start_nexus_operation` or the other generic Nexus hooks.
- In a client, each call of the next interceptor for a create is a new create. Suppose the
  first call made the Stream and only its response got lost. Then a second call raises
  `ALREADY_EXISTS`, or returns the Stream with `created=False` if the policy is
  `StreamIdConflictPolicyUseExisting`.
- Don't call the next interceptor twice for an append. Each call gets a new request id,
  so the Store writes the Records twice.

## Client and Activity appends

- An append calls the Store immediately, and stays pending until the Store responds.
- A flush waits for the appends before it. It raises the first failure among them that
  no flush raised, or returns the last offset.
- A flush has no timeout. To stop the wait, cancel the flush, such as with
  `asyncio.timeout()`. The SDK then drops the pending appends of the Producer to the
  Stream, the newest first. The next flush raises an error for the drop.
- If the Store call of an append takes longer than its `rpc_timeout`, the SDK drops that
  append, and each pending append that the Producer made to the Stream after it. It drops
  the newest first. The next flush raises an error for the drop.
- A client or an Activity can't append with the Producer of a Workflow Task. Only Core
  sets the `sequence` that such an append needs, so the next flush raises
  `INVALID_ARGUMENT`.
- Outside an Activity, one client is one Producer. If you cancel a flush there, the SDK
  drops the pending appends of every asyncio task that appends to the Stream through
  that client.
- The SDK doesn't limit the bytes of pending appends. During a Store outage they stay
  in memory, so flush often or pass an `rpc_timeout`.

## Workflow calls

- `append` doesn't wait for the Store. The append is pending until the Store wrote it,
  and a pending append doesn't keep the Workflow Task open.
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

Without a new flush, Core sends the refused append again after a backoff. The backoff is
1 second at first, and doubles up to 1 minute. Core also logs a warning for the refusal.

If the Store has no response for the oldest pending append within the `outage_deadline`
of `WorkflowStreamStoreConfig`, a flush raises `STORE_UNAVAILABLE`. The appends stay
pending then too, so flush again after a Timer.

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

### A refusal that stays

If the cause of a refusal stays, the Store writes no more appends of the run to the
Stream. Workflow code has two ways out:

- Continue-As-New. Core drops the pending appends, and the new run starts with none.
- Fail the Workflow Task. Core drops the pending appends of the failed attempt, and the
  retry makes its appends again as a new attempt. This works only while the Workflow
  Task that made the refused append is open. If that Workflow Task completed, the
  refused append stays pending through each retry.

An uncaught `StreamError` fails the Workflow. To fail only the Workflow Task, raise
another error, such as `raise RuntimeError("retry the Workflow Task") from err`.

### Other rules

- Flush before the Workflow completes. When Workflow code ends the Workflow, Core doesn't
  wait for the pending appends. It drops them, so their Records can be missing from the
  Stream.
- If an append has no value or is over a limit of `StreamConfig`, Core fails the
  Workflow Task with the cause `WORKFLOW_TASK_FAILED_CAUSE_STREAM_FAILURE`. Workflow
  code gets no error. The Workflow Task fails on each retry until a Worker with fixed
  code or higher limits runs it.
- If other appends to a Store are pending and new ones would pass its
  `max_pending_append_bytes`, Core holds the new ones and keeps the Workflow Task
  open. If they don't fit by the Workflow Task heartbeat, Core fails the Workflow
  Task with the same cause, and Workflow code gets no error. A flush can still raise the
  failure of an append that Core sent before it held the new ones.
- Appends are at-least-once. A Workflow Task retry can write its appends again, as a
  later attempt of the same Producer.
- If the Store has an outage during a create or a describe, the call raises a
  `RuntimeError`. A call with no Store to go to raises a `ValueError`. Like any other
  error of Workflow code, they fail the Workflow Task unless Workflow code catches them
  or the Workflow's failure exception types include them.
- If the Store selector raises an error, Workflow code gets that error as it is.
- Core has no command for create and describe, so they run as Local Activities and
  pass through Worker interceptors.
