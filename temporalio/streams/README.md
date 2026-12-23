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

page = await client.get_stream(StreamRef[str](id="orders")).read_page()
```

A ref without a body type raises `TypeError` when read. A Stream from `create_stream`
without a body type accepts any body.

## Intercept Stream calls

Stream calls go to a Store, not to the server, so a client `OutboundInterceptor` gets
them in their own hooks. These are `start_create_stream`, `start_append_records`,
`start_flush_stream`, `start_read_records` and `start_describe_stream`. Each one takes
the typed request of its call and returns the typed response. `start_append_records`
returns nothing, because an append doesn't wait for its result. A flush makes no Store
call, so its hook gets no `rpc_metadata` or `rpc_timeout`. Stream calls don't reach
`start_nexus_operation` or the other generic Nexus hooks.

To retry a create, call the next interceptor again in the same hook. The SDK keeps the
request id for the whole create call, so the Store can skip a write that it already
made when only its answer got lost. Don't pass an append on twice. Each pass gets a new
request id, so the Store writes the Records twice.

## Client and Activity appends

- An append calls the Store immediately, and the appends of a Producer wait for the
  Store until it responds. A flush waits for the appends before it. It raises the first
  failure among them that no flush raised, or returns the last offset.
- A flush has no timeout. To stop the wait, cancel the flush, such as with
  `asyncio.timeout()`. The SDK then drops the pending appends of the Producer to the
  Stream, the newest first, and the next flush raises the drop.
- The `rpc_timeout` of an append bounds its Store call. When it runs out, the SDK
  drops that append and the later pending appends of the Producer to the Stream, the
  newest first. The next flush raises the drop.
- A client or an Activity can't append with the Producer of a Workflow Task. Only Core
  sets the `sequence` that such an append needs, so the next flush raises
  `INVALID_ARGUMENT`.
- Outside an Activity, one client is one Producer. A cancelled flush then drops the
  pending appends of every asyncio task that appends to the Stream through that client.
- The SDK doesn't limit the bytes of pending appends. During a Store outage they stay
  in memory, so flush often or pass an `rpc_timeout`.

## Workflow calls

- Appends are at-least-once. A Workflow Task retry can write its appends again, as a
  later attempt of the same Producer. After an eviction, the next Workflow Task sends
  the appends that have no result again. Each one has the `sequence` of its first call,
  so the Store doesn't write it twice.
- Core calls the Store for each append immediately. A pending append doesn't hold the
  Workflow Task, and a refused append fails no Workflow Task. Only the next flush of
  its Stream raises the refusal.
- A flush keeps the Workflow Task open until each append before it has a result. It
  raises `STORE_UNAVAILABLE` when the oldest pending append of its Stream has been the
  oldest for the `outage_deadline` of `WorkflowStreamStoreConfig`. The appends stay
  pending, so retry with another flush after a Timer, not with another append.
- The Store writes the appends of a Workflow Task to a Stream in order. So after a
  refused append, it can refuse the later ones with `OUT_OF_SEQUENCE`. A flush raises
  only the first refusal, and Workflow code can append the Records again after it. If
  the open Workflow Task appended to the Stream, Core starts a new Workflow Task before
  the flush raises, so the Store takes the new appends.
- If other appends to a Store are pending and new ones would pass its
  `max_pending_append_bytes`, Core holds the new ones and keeps the Workflow Task
  open. If they don't fit by the Workflow Task heartbeat, Core fails the Workflow
  Task, and Workflow code gets no error.
- A Store outage during a create or a describe raises a `RuntimeError`, and a call
  with no Store to go to raises a `ValueError`. Like any other error of Workflow code,
  they fail the Workflow Task unless Workflow code catches them or the Workflow's
  failure exception types include them. An error that the Store selector raises
  reaches Workflow code as it is.
- Core has no command for create and describe, so they run as Local Activities and
  pass through Worker interceptors.
- Flush before the Workflow completes. Core sends the command that ends the Workflow
  immediately, and drops the appends that have no result.
- A read from Workflow code raises `NotImplementedError`.
