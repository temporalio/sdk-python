# Stream helpers

> This package is experimental. Its API can change.

`temporalio.contrib.streams` has helpers for the SDK's Stream API. Configure Stores with
`stream_config=temporalio.streams.StreamConfig(stores=[...])`. Use `create_stream` or `get_stream`
on the client or `temporalio.workflow` to get a `Stream`. The `temporalio.streams` module explains
Stores, Producers, attempts, request ids, fencing and offsets.

## Keep a Producer across attempts

`current_producer()` returns the running Activity attempt's Producer. To keep it in a
later attempt, store it and pass it back as `append(..., producer=...)`. Heartbeat
details come back without a type hint, so heartbeat the Producer as a payload and
convert it back with the `Producer` type:

```python
converter = activity.payload_converter()
activity.heartbeat(converter.to_payload(current_producer()))

# In a later attempt:
details = activity.info().heartbeat_details
producer = converter.from_payload(details[0], Producer) if details else None
```

## Read a Stream

A read needs a body type to decode the Records, so pass `body_type=` or a typed ref
such as `StreamRef[str](id=...)` to `get_stream`. A ref without a body type raises
`TypeError` when read. A Stream from `create_stream` without a body type accepts any
body.
