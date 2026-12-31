"""Stream calls of Workflow code.

Workflow code must do the same thing each time it replays, but a Store call is I/O
whose response can change. So Workflow code doesn't call a Store itself:

* An append is a command with no result. Core sends the appends of a run to a Stream
  in order, one Store call at a time. A pending append doesn't keep the Workflow
  Task open, and an append has no separate History event. At a Workflow Task
  completion, Core records how far the Store wrote the appends to each Stream, in a
  ``core_stream_flush`` marker with ``seq`` 0. A long series of appends with no await
  goes to Core before the activation completes, so the Store gets the first ones
  while Workflow code runs.
* A flush is a command too. Core resolves it once the Store wrote each append before
  it. If the Store refuses the oldest pending one, or has an outage, Core resolves the
  flush with that failure. The appends stay pending, and Core sends a refused one
  again. Core records the result in a ``core_stream_flush`` marker in History. A
  replay takes the result from the marker and doesn't call the Store, so it writes
  nothing.
* A read is a subscription. The first ``anext`` opens it with a command. After that,
  each completion lists the subscriptions that Workflow code awaits, and Core gives a
  page of Records only to one of those.
  Core records in a marker which activation got how many Records. A replay reads the
  same Records from the Store and gets them in the same activations.
* Core has no command for create and describe, so they run as Local Activities of
  the SDK. History records their results as it does for any Local Activity.

Each append, flush and read command has the name of its Store. If the call's ref has a Store
name, it's that Store. Otherwise it's the Store that the selector picks, or the only
Store. Core fails a replay whose command has another Store. A create or describe passes
the Store name to its Local Activity, and a create returns a ref with that name, so
later calls on the Stream keep that Store.
"""

from __future__ import annotations

import asyncio
import collections
import concurrent.futures
import threading
import weakref
from collections.abc import Awaitable, Callable, Sequence
from datetime import timedelta
from typing import TYPE_CHECKING, Any, TypeVar

import google.protobuf.json_format

import temporalio.activity
import temporalio.api.failure.v1
import temporalio.api.sdk.v1 as sdk
import temporalio.api.stream.v1
import temporalio.api.streamservice.v1 as proto
import temporalio.bridge.proto.workflow_activation
import temporalio.bridge.proto.workflow_commands
import temporalio.bridge.streams
import temporalio.common
import temporalio.exceptions
import temporalio.streams
import temporalio.workflow
from temporalio.api.enums.v1 import StreamErrorReason
from temporalio.bridge.proto.workflow_activation import StreamFlushed
from temporalio.client._stream_store import (
    _check_read,
    _check_stream_id,
    _create_stream,
    _describe_stream,
    _model_from_proto,
    _model_to_proto,
    _StoreCaller,
)
from temporalio.nexus.system.stream_service import models
from temporalio.nexus.system.stream_service._item_iterator import ItemIterator
from temporalio.streams import StreamError

from ._interceptor import StartLocalActivityInput

if TYPE_CHECKING:
    from ._workflow_instance import _WorkflowInstanceImpl

_STORE_CALL_ACTIVITY = "__temporal_stream_store_call"

_HAND_OFF_APPENDS = 256
"""Appends that one activation holds before it hands its Stream commands to Core."""

_HAND_OFF_BYTES = 1024 * 1024
"""Bytes of Record bodies that one activation holds before it hands its Stream
commands to Core."""

_SUBSCRIPTION_SEQ = "stream_subscription"

_STREAM_COMMANDS = ("append_to_stream", "flush_stream")

_T = TypeVar("_T")


class _WorkflowStreams:  # pyright: ignore[reportUnusedClass]
    """The Stream calls of one Workflow run. Appends, flushes and reads become Core
    commands, and create and describe become Local Activities, because Core has no
    commands for them.
    """

    def __init__(
        self,
        instance: _WorkflowInstanceImpl,
        stream_config: temporalio.streams.StreamConfig | None,
        submit: Callable[
            [Sequence[temporalio.bridge.proto.workflow_commands.WorkflowCommand]], None
        ]
        | None,
    ) -> None:
        self._instance = instance
        self._stream_config = stream_config
        self._submit = submit
        self._flushes: dict[int, asyncio.Future[StreamFlushed]] = {}
        # Workflow code can drop an iterator without a close, and its page goes with it.
        self._reads: weakref.WeakValueDictionary[int, _StreamRead] = (
            weakref.WeakValueDictionary()
        )
        # The appends in the current completion, and the bytes of their bodies.
        self._held_appends = 0
        self._held_bytes = 0

    def start_activation(self) -> None:
        """Count the appends of a new activation from zero."""
        self._held_appends = self._held_bytes = 0

    def append(self, request: models.AppendRecordsRequest[Any]) -> None:
        """Add the command of an append. Core handles the appends and flushes of a
        Stream in command order.
        """
        instance = self._instance
        instance._assert_not_read_only("append to a Stream")
        store = self._store(request.stream_ref)
        # A Record body gets the payload converter that has no Workflow context. Core
        # adds the Producer, so the command has no Producer.
        message = _model_to_proto(
            request,
            instance._context_free_payload_converter,
            instance._context_free_failure_converter,
        )
        assert isinstance(message, sdk.AppendRecordsRequest)
        append = instance._add_command().append_to_stream
        append.seq = instance._next_seq("stream_append")
        # Core checks the Store of a command on replay.
        append.stream.id, append.stream.store = request.stream_ref.id, store.name()
        append.bodies.extend(record.body for record in message.records)
        self._hold(sum(body.ByteSize() for body in append.bodies))

    def _hold(self, size: int) -> None:
        """Count an append that waits for the completion. At a threshold, hand Core the
        Stream commands that the activation has so far. The Store then gets the first
        appends of a long series with no await while Workflow code still runs.
        """
        self._held_appends += 1
        self._held_bytes += size
        if (
            self._held_appends < _HAND_OFF_APPENDS
            and self._held_bytes < _HAND_OFF_BYTES
        ):
            return
        self._held_appends = self._held_bytes = 0
        # Core holds replayed appends until the replay ends, so a replay hands off none.
        if self._submit is None or self._instance._is_replaying:
            return
        commands = self._instance._current_completion.successful.commands
        handed: list[temporalio.bridge.proto.workflow_commands.WorkflowCommand] = []
        # Core gets each command once, so the completion keeps only the others.
        for at in reversed(range(len(commands))):
            if commands[at].WhichOneof("variant") in _STREAM_COMMANDS:
                handed.append(commands[at])
                del commands[at]
        handed.reverse()
        self._submit(handed)

    async def flush(
        self, request: models.FlushStreamRequest[Any]
    ) -> models.FlushStreamResponse:
        """Add the command of a flush, and wait for its result."""
        instance = self._instance
        instance._assert_not_read_only("flush a Stream")
        store = self._store(request.stream_ref)
        seq = instance._next_seq("stream_flush")
        flush = instance._add_command().flush_stream
        flush.seq = seq
        flush.stream.id, flush.stream.store = request.stream_ref.id, store.name()
        self._flushes[seq] = instance.create_future()
        flushed = await _wait(self._flushes[seq])
        return _model_from_proto(
            sdk.FlushStreamResponse(last_offset=flushed.last_offset),
            models.FlushStreamResponse,
            instance._context_free_payload_converter,
            instance._context_free_failure_converter,
        )

    def read(
        self,
        request: models.ReadRecordsRequest[Any],
        item_type: type[models.StreamRecord[Any]] | None,
    ) -> ItemIterator[models.StreamRecord[Any]]:
        """Return an iterator that reads a Stream. It adds no command before its first
        ``anext``.
        """
        return _StreamRead(self, request, item_type or models.StreamRecord)

    def awaited_subscriptions(self) -> list[int] | None:
        """Return the ``seq`` of each subscription that Workflow code awaits, or ``None``
        if the run never opened one.
        """
        if _SUBSCRIPTION_SEQ not in self._instance._curr_seqs:
            return None
        return [seq for seq, read in self._reads.items() if read.awaited]

    def resolve_read(
        self, job: temporalio.bridge.proto.workflow_activation.ResolveStreamRead
    ) -> None:
        """Give a result to its iterator. There is none if Workflow code closed or dropped
        the iterator in the same activation.
        """
        if read := self._reads.get(job.seq):
            read.resolve(job)

    # Each call adds its command before its first wait, so that the commands keep the
    # order of the calls.
    async def create(
        self,
        request: models.CreateStreamRequest[Any],
        output_type: type[models.CreateStreamResult[Any]] | None,
    ) -> models.CreateStreamResult[Any]:
        instance = self._instance
        instance._assert_not_read_only("start a Stream call")
        store = self._store(request.new_stream_ref)
        # A bad argument raises here, before the completion gets the command.
        _check_stream_id(request.new_stream_ref.id)
        # Each run of a chain has the same first execution run id. So if two runs of
        # the chain create the Stream, both send the same request id, and the Store
        # takes the second create for a repeat of the first one.
        answer = await self._call_store(
            store, "CreateStream", request, instance._info.first_execution_run_id
        )
        # The result has the ref with the Store name, so a replay gets the Store of
        # the first run.
        return _model_from_proto(
            sdk.CreateStreamResponse.FromString(answer),
            output_type or models.CreateStreamResult,
            instance._context_free_payload_converter,
            instance._context_free_failure_converter,
        )

    async def describe(
        self, request: models.DescribeStreamRequest[Any]
    ) -> models.DescribeStreamResponse:
        instance = self._instance
        instance._assert_not_read_only("start a Stream call")
        store = self._store(request.stream_ref)
        _check_stream_id(request.stream_ref.id)
        answer = await self._call_store(store, "DescribeStream", request, None)
        return _model_from_proto(
            proto.DescribeStreamResponse.FromString(answer),
            models.DescribeStreamResponse,
            instance._context_free_payload_converter,
            instance._context_free_failure_converter,
        )

    def _store(self, ref: models.StreamRef[Any]) -> temporalio.streams.StreamStore:
        if self._stream_config is None:
            raise ValueError(
                "Worker or Replayer has no stream_config, which every Stream call "
                "requires, also in a replay."
            )
        return self._stream_config._store_for(ref, self._instance._info.namespace)

    def resolve_flush(
        self, job: temporalio.bridge.proto.workflow_activation.ResolveStreamFlush
    ) -> None:
        flush = self._flushes.pop(job.seq, None)
        if flush is None:
            raise RuntimeError(f"Failed finding Stream flush for sequence {job.seq}")
        # Workflow code cancelled the flush. If it failed, its appends are still pending,
        # and the next flush waits for them.
        if flush.done():
            return
        if job.HasField("failed"):
            flush.set_exception(
                StreamError(job.failed.message, reason=job.failed.reason)
            )
        else:
            flush.set_result(job.flushed)

    async def _call_store(
        self,
        store: temporalio.streams.StreamStore,
        operation: str,
        request: models.CreateStreamRequest[Any] | models.DescribeStreamRequest[Any],
        request_id: str | None,
    ) -> bytes:
        """Run a create or a describe as a Local Activity, and return its encoded
        response.
        """
        instance = self._instance
        activity = instance._outbound.start_local_activity(
            StartLocalActivityInput(
                activity=_STORE_CALL_ACTIVITY,
                args=(operation, store.name(), request, request_id),
                activity_id=None,
                # A hung Store call times out after half the Workflow Task timeout,
                # before Core heartbeats the Workflow Task. With only one attempt, an
                # outage fails the call immediately. By default the error fails the
                # Workflow Task, so History gets no marker.
                schedule_to_close_timeout=instance._info.task_timeout / 2,
                schedule_to_start_timeout=None,
                start_to_close_timeout=None,
                retry_policy=temporalio.common.RetryPolicy(maximum_attempts=1),
                local_retry_threshold=None,
                cancellation_type=temporalio.workflow.ActivityCancellationType.TRY_CANCEL,
                headers={},
                summary=None,
                arg_types=None,
                ret_type=None,
            )
        )
        # Nothing awaits the Activity once Workflow code cancels its call, so read its
        # error here, or asyncio logs it as never retrieved.
        activity.add_done_callback(lambda done: done.cancelled() or done.exception())
        try:
            return await _wait(activity)
        except temporalio.exceptions.FailureError as err:
            # A Store refusal comes as the failure of the attempt. A timeout comes
            # inside an Activity failure, which has no Stream details.
            error = _stream_error_from_failure(err.failure) if err.failure else None
            if (
                error is None
                or error.reason
                == StreamErrorReason.STREAM_ERROR_REASON_STORE_UNAVAILABLE
            ):
                # This error isn't a Temporal failure, so it fails the Workflow Task
                # unless the Workflow's failure exception types include it. The next
                # attempt of the Workflow Task calls the Store again.
                raise RuntimeError(
                    f"The Stream Store '{store.name()}' didn't serve the {operation} "
                    f"call: {err.__cause__ or err}"
                ) from err
            raise error from err


class _StreamRead(ItemIterator[models.StreamRecord[Any]]):
    """The Records of a Stream after an offset, for Workflow code.

    This isn't an async generator. Python closes a dropped generator from the garbage
    collector, and a command from there would differ between a run and its replay.
    """

    def __init__(
        self,
        streams: _WorkflowStreams,
        request: models.ReadRecordsRequest[Any],
        item_type: type[models.StreamRecord[Any]],
    ) -> None:
        self._streams = streams
        self._instance = streams._instance
        self._request = request
        self._item_type = item_type
        self._after_offset = request.after_offset or b""
        """The offset of the last Record that Workflow code got."""
        self._seq: int | None = None
        """The open subscription, if there is one."""
        self._page: collections.deque[temporalio.api.stream.v1.StreamRecord] = (
            collections.deque()
        )
        self._failure: StreamError | None = None
        """The refusal that ended the subscription. It comes after the Records of the
        page."""
        self._backoff_ends: float | None = None
        """The Workflow time before which Workflow code must not await the subscription.
        Core would take an earlier wait for one more failed try."""
        self._result: asyncio.Future[None] | None = None
        """What ``anext`` waits on while it awaits the subscription."""
        self._running = False
        self._closed = False

    @property
    def awaited(self) -> bool:
        """Whether Core can give the subscription its next page."""
        return self._result is not None

    def __aiter__(self) -> _StreamRead:
        return self

    async def __anext__(self) -> models.StreamRecord[Any]:
        instance = self._instance
        # A Record of the page needs no command, whose check would come too late.
        instance._assert_not_read_only("read a Stream")
        self._assert_not_running("anext")
        if self._closed:
            raise StopAsyncIteration
        self._running = True
        try:
            while not self._page:
                await self._next_result()
        finally:
            self._running = False
        # A Record whose body doesn't convert stays in the page, so that the next call
        # doesn't skip it.
        record = self._page[0]
        converted = _model_from_proto(
            record,
            self._item_type,
            instance._context_free_payload_converter,
            instance._context_free_failure_converter,
        )
        self._page.popleft()
        self._after_offset = record.offset
        return converted

    async def aclose(self) -> None:
        """End the subscription. The iterator then has no more Records."""
        self._instance._assert_not_read_only("close a read of a Stream")
        self._assert_not_running("aclose")
        self._closed = True
        if self._seq is not None:
            self._instance._add_command().cancel_stream_subscription.seq = self._seq
            self._end(self._seq)

    def resolve(
        self, job: temporalio.bridge.proto.workflow_activation.ResolveStreamRead
    ) -> None:
        """Keep a result of the subscription, and wake the ``anext`` that waits for it."""
        if job.HasField("records"):
            self._page.extend(job.records.records)
        elif job.HasField("backoff"):
            backoff = job.backoff.backoff_duration.ToTimedelta()
            self._backoff_ends = self._instance.time() + backoff.total_seconds()
        else:
            self._failure = StreamError(job.failed.message, reason=job.failed.reason)
            self._end(job.seq)
        # Without the single-batch flag, the Signals and Updates of an activation run before
        # this job, and one of them can cancel the wait. The next `anext` then takes the
        # result.
        if self._result and not self._result.done():
            self._result.set_result(None)

    async def _next_result(self) -> None:
        """Wait for the next page, backoff or refusal of the subscription."""
        if self._failure:
            failure, self._failure = self._failure, None
            raise failure
        if self._seq is None:
            self._subscribe()
        if self._backoff_ends is not None:
            # A float can't hold the Workflow time exactly, so round as `call_at` does.
            rest = round(self._backoff_ends - self._instance.time(), 3)
            if rest > 0:
                await self._instance.workflow_sleep(rest)
            self._backoff_ends = None
        self._result = self._instance.create_future()
        try:
            await self._result
        finally:
            self._result = None

    def _subscribe(self) -> None:
        instance, request = self._instance, self._request
        ref = request.stream_ref
        store = self._streams._store(ref)
        # Core fails the Workflow Task for a bad argument, so check them here.
        read = proto.ReadRecordsRequest(
            stream_id=ref.id,
            after_offset=self._after_offset,
            max_records=request.max_records or 0,
            max_bytes=request.max_bytes or 0,
        )
        _check_read(read)
        self._seq = instance._next_seq(_SUBSCRIPTION_SEQ)
        subscribe = instance._add_command().subscribe_stream
        subscribe.seq = self._seq
        subscribe.stream.id, subscribe.stream.store = ref.id, store.name()
        subscribe.after_offset = read.after_offset
        subscribe.max_records, subscribe.max_bytes = read.max_records, read.max_bytes
        self._streams._reads[self._seq] = self

    def _end(self, seq: int) -> None:
        self._streams._reads.pop(seq, None)
        self._seq = self._backoff_ends = None

    def _assert_not_running(self, method: str) -> None:
        if self._running:
            raise RuntimeError(f"{method}(): the iterator is already running")


class _StreamCommandSender:  # pyright: ignore[reportUnusedClass]
    """Sends the Stream commands of a running activation to Core early.

    Workflow code calls it on its own thread. Each call schedules ``send`` on the
    Worker's event loop, which runs the codec and gives the commands to Core. A
    hand-off starts after the previous one has finished, so Core gets the commands in
    the order that Workflow code issued them.
    """

    def __init__(
        self,
        send: Callable[
            [Sequence[temporalio.bridge.proto.workflow_commands.WorkflowCommand]],
            Awaitable[None],
        ],
    ) -> None:
        self._send = send
        self._loop = asyncio.get_running_loop()
        self._last: concurrent.futures.Future[None] | None = None
        # Workflow code hands off on its own thread, while the loop closes the sender.
        self._lock = threading.Lock()
        self._closed = False

    def __call__(
        self,
        commands: Sequence[temporalio.bridge.proto.workflow_commands.WorkflowCommand],
    ) -> None:
        with self._lock:
            if not self._closed:
                self._last = asyncio.run_coroutine_threadsafe(
                    self._after(self._last, commands), self._loop
                )

    async def _after(
        self,
        previous: concurrent.futures.Future[None] | None,
        commands: Sequence[temporalio.bridge.proto.workflow_commands.WorkflowCommand],
    ) -> None:
        if previous is not None:
            await asyncio.wrap_future(previous)
        await self._send(commands)

    async def sent(self) -> None:
        """Wait until Core has each hand-off of the activation. Raise the error of a
        hand-off that failed. The completion must reach Core after them.
        """
        last, self._last = self._last, None
        if last is not None:
            await asyncio.wrap_future(last)

    def close(self) -> None:
        """Drop each hand-off after this call. A deadlocked activation still runs after
        its Workflow Task failed, and Core would take its hand-offs as commands of the
        next Workflow Task of the run.
        """
        with self._lock:
            self._closed = True


async def _wait(result: asyncio.Future[_T]) -> _T:
    """Wait for the result of a call. A cancel of the caller ends the wait
    immediately and cancels ``result``.
    """
    try:
        # `await result` would get the cancel of a Local Activity as an Activity
        # error, which reads as a call that no Store served.
        await asyncio.wait([result])
    except asyncio.CancelledError:
        result.cancel()
        raise
    return result.result()


def _store_call_activity(  # pyright: ignore[reportUnusedFunction]
    stream_config: temporalio.streams.StreamConfig,
) -> Callable[[str, str, temporalio.common.RawValue, str | None], Awaitable[bytes]]:
    """Return the Local Activity that runs a create or a describe of Workflow code.

    The Activity calls the Stores of the Worker's Stream config, as Core does for the
    appends of Workflow code. So a Workflow keeps its Stores when the Worker gets a
    new client.
    """

    @temporalio.activity.defn(name=_STORE_CALL_ACTIVITY)
    async def stream_store_call(
        operation: str,
        store_name: str,
        request: temporalio.common.RawValue,
        request_id: str | None,
    ) -> bytes:
        info = temporalio.activity.info()
        if not info.is_local or operation not in ("CreateStream", "DescribeStream"):
            raise temporalio.exceptions.ApplicationError(
                f"{_STORE_CALL_ACTIVITY} is an Activity of the SDK, which only runs "
                "a create or a describe of a Stream as a Local Activity",
                non_retryable=True,
            )
        store = stream_config._store(store_name)
        context = temporalio.streams.StreamStoreCallContext()
        # The request is the model of the call, as in client code. Its type depends on
        # the operation, so the Activity decodes it here.
        payload_converter = temporalio.activity.payload_converter()
        if operation == "DescribeStream":
            describe = payload_converter.from_payload(
                request.payload, models.DescribeStreamRequest[Any]
            )
            described = await _describe_stream(store, describe, context, None)
            return described.SerializeToString()
        assert request_id is not None
        create = payload_converter.from_payload(
            request.payload, models.CreateStreamRequest[Any]
        )
        # The result has the ref with the selected Store's name, so a replay keeps
        # the same ref.
        created = await _create_stream(store, create, request_id, context, None)
        return created.SerializeToString()

    return stream_store_call


def _stream_error_from_failure(
    failure: temporalio.api.failure.v1.Failure,
) -> StreamError | None:
    """Return the ``StreamError`` of a failed create or describe, or ``None`` if the
    failure has no Stream details.

    The failure comes from the Local Activity of the call, so the user's payload
    converter picks the encoding of the details. The default converter writes JSON,
    and another one can write binary.
    """
    details = temporalio.api.stream.v1.StreamErrorDetails()
    for payload in failure.application_failure_info.details.payloads:
        if payload.metadata.get("messageType") != details.DESCRIPTOR.full_name.encode():
            continue
        if payload.metadata.get("encoding") == b"json/protobuf":
            try:
                google.protobuf.json_format.Parse(payload.data, details)
            except google.protobuf.json_format.ParseError:
                # The JSON has a reason by a name that this SDK doesn't know.
                pass
        else:
            details.ParseFromString(payload.data)
        reason = details.reason
        if reason not in StreamErrorReason.values():
            reason = StreamErrorReason.STREAM_ERROR_REASON_UNSPECIFIED
        error = StreamError(failure.message, reason=reason)
        error._failure = failure
        return error
    return None


def _bridge_streams(  # pyright: ignore[reportUnusedFunction]
    stream_config: temporalio.streams.StreamConfig | None,
) -> temporalio.bridge.streams.WorkerStreams:
    """Give Core the limits, the Workflow Store configs and a caller for each Store of
    the Stream config.
    """
    if stream_config is None:
        return temporalio.bridge.streams.WorkerStreams(
            limits=None,
            default_workflow_store_config=None,
            workflow_store_configs={},
            stores={},
        )
    return temporalio.bridge.streams.WorkerStreams(
        limits=temporalio.bridge.streams.StreamLimits(
            max_record_bytes=stream_config.max_record_bytes,
            max_batch_bytes=stream_config.max_batch_bytes,
            max_batch_records=stream_config.max_batch_records,
        ),
        default_workflow_store_config=_bridge_store_config(
            stream_config.default_workflow_store_config
        ),
        workflow_store_configs={
            name: _bridge_store_config(config)
            for name, config in stream_config.workflow_store_configs.items()
        },
        stores={store.name(): _StoreCaller(store) for store in stream_config.stores},
    )


def _bridge_store_config(
    config: temporalio.streams.WorkflowStreamStoreConfig,
) -> temporalio.bridge.streams.WorkflowStoreConfig:
    return temporalio.bridge.streams.WorkflowStoreConfig(
        outage_deadline_millis=config.outage_deadline // timedelta(milliseconds=1),
        max_pending_append_bytes=config.max_pending_append_bytes,
    )
