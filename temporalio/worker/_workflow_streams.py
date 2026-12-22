"""Stream calls of Workflow code.

Workflow code must do the same thing each time it replays, but a Store call is I/O
whose answer can change. So Workflow code never calls a Store itself:

* An append is a command with no result. Core calls the Store for it immediately,
  and a pending append doesn't hold the Workflow Task. History only gets how far
  the appends of each Stream have results, in a ``core_stream_flush`` marker with
  ``seq`` 0. A long series of appends with no await goes to Core before the
  activation completes, so the Store gets the first ones while Workflow code runs.
* A flush is a command too. Core resolves it once each append before it has a
  result, or with ``STORE_UNAVAILABLE`` at an outage, and records the result in a
  ``core_stream_flush`` marker in History. Only a flush reports a refused append,
  and a refusal fails no Workflow Task. A replay takes the result from the marker
  and doesn't call the Store, so it writes nothing.
* Core has no command for create and describe, so they run as Local Activities of
  the SDK. History records their results as it does for any Local Activity.

Each append command names its Store: the one that the call's ref names, or else
the one that the selector picks, or the only Store. So Core fails a replay that ends
up with another Store. A create or describe passes the Store name to its Local
Activity, and a create returns a ref with that name, so later calls on the Stream
keep that Store.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import threading
from collections.abc import Awaitable, Callable, Sequence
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
import temporalio.converter._extstore
import temporalio.exceptions
import temporalio.streams
import temporalio.workflow
from temporalio.api.enums.v1 import StreamErrorReason
from temporalio.bridge.proto.workflow_activation import StreamFlushed
from temporalio.client._stream_store import (
    _check_stream_id,
    _create_stream,
    _describe_stream,
    _model_from_proto,
    _model_to_proto,
    _StoreCaller,
)
from temporalio.nexus.system.stream_service import models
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

_STREAM_COMMANDS = ("append_to_stream", "flush_stream")

_T = TypeVar("_T")

_Stream = tuple[str, str]
"""The Store name and the id of a Stream."""


class _WorkflowStreams:  # pyright: ignore[reportUnusedClass]
    """The Stream calls of one Workflow run. Appends and flushes become Core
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
        self._flushes: dict[int, tuple[_Stream, asyncio.Future[StreamFlushed]]] = {}
        # The first refusal of each Stream that no caller got yet, with the seq of its
        # flush.
        self._refusals: dict[_Stream, tuple[int, StreamError]] = {}
        # The completion whose appends the counts below hold back.
        self._held_in: object = None
        self._held_appends = 0
        self._held_bytes = 0

    def append(self, request: models.AppendRecordsRequest[Any]) -> None:
        """Add the command of an append. Core writes it in command order with the
        other appends and flushes of its Stream.
        """
        instance = self._instance
        instance._assert_not_read_only("append to a Stream")
        store = self._store(request.stream_ref)
        # The generated converter encodes each Record body with the Workflow's payload
        # converter. Core adds the Producer, so the command has no Producer.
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
        """Count an append that waits for the completion. At a threshold, hand the
        Stream commands of the activation so far to Core, so that the Store gets the
        appends of a long series that has no await.
        """
        completion = self._instance._current_completion
        if completion is not self._held_in:
            self._held_in, self._held_appends, self._held_bytes = completion, 0, 0
        self._held_appends += 1
        self._held_bytes += size
        if (
            self._held_appends < _HAND_OFF_APPENDS
            and self._held_bytes < _HAND_OFF_BYTES
        ):
            return
        self._held_appends = self._held_bytes = 0
        # Core holds the appends of a replay until it ends, so a replay hands off none.
        if self._submit is None or self._instance._is_replaying:
            return
        commands = completion.successful.commands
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
        """Add the command of a flush, and wait for its answer."""
        instance = self._instance
        instance._assert_not_read_only("flush a Stream")
        store = self._store(request.stream_ref)
        seq = instance._next_seq("stream_flush")
        flush = instance._add_command().flush_stream
        flush.seq = seq
        flush.stream.id, flush.stream.store = request.stream_ref.id, store.name()
        stream = (store.name(), request.stream_ref.id)
        result = instance.create_future()
        self._flushes[seq] = (stream, result)
        try:
            flushed = await _wait(result)
        except asyncio.CancelledError:
            # A cancel in the activation of the answer reaches the caller after it.
            if (
                result.done()
                and not result.cancelled()
                and isinstance(refusal := result.exception(), StreamError)
            ):
                self._keep(stream, seq, refusal)
            raise
        return _model_from_proto(
            sdk.FlushStreamResponse(last_offset=flushed.last_offset),
            models.FlushStreamResponse,
            instance._context_free_payload_converter,
            instance._context_free_failure_converter,
        )

    # Each call adds its command before its first wait, so that the commands keep the
    # order of the calls.
    async def create(
        self,
        request: models.CreateStreamRequest[Any],
        output_type: type[models.CreateStreamResult[Any]] | None,
    ) -> models.CreateStreamResult[Any]:
        instance = self._instance
        instance._assert_not_read_only("start a Stream call")
        return _model_from_proto(
            await self._create(request),
            output_type or models.CreateStreamResult,
            instance._context_free_payload_converter,
            instance._context_free_failure_converter,
        )

    async def describe(
        self, request: models.DescribeStreamRequest[Any]
    ) -> models.DescribeStreamResponse:
        instance = self._instance
        instance._assert_not_read_only("start a Stream call")
        return _model_from_proto(
            await self._describe(request),
            models.DescribeStreamResponse,
            instance._context_free_payload_converter,
            instance._context_free_failure_converter,
        )

    async def _create(
        self, request: models.CreateStreamRequest[Any]
    ) -> sdk.CreateStreamResponse:
        store = self._store(request.new_stream_ref)
        # A bad argument raises here, before the completion gets the command.
        _check_stream_id(request.new_stream_ref.id)
        # Each run of a chain has the same first execution run id. A later run that
        # creates the Stream again sends the first request id, and the Store takes it
        # as a resend.
        answer = await self._call_store(
            store,
            "CreateStream",
            request,
            self._instance._info.first_execution_run_id,
        )
        # The result has the ref with the Store name, so a replay gets the Store of
        # the first run.
        return sdk.CreateStreamResponse.FromString(answer)

    async def _describe(
        self, request: models.DescribeStreamRequest[Any]
    ) -> proto.DescribeStreamResponse:
        store = self._store(request.stream_ref)
        # A bad argument raises here, before the completion gets the command.
        _check_stream_id(request.stream_ref.id)
        answer = await self._call_store(store, "DescribeStream", request, None)
        return proto.DescribeStreamResponse.FromString(answer)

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
        stream, future = flush
        error = (
            StreamError(job.failed.message, reason=job.failed.reason)
            if job.HasField("failed")
            else None
        )
        # Core counts a refusal as reported once the SDK gets it, even with no caller.
        # So the refusal waits for a flush that a caller still awaits.
        if future.done():
            if error is not None:
                self._keep(stream, job.seq, error)
            return
        # As in Core, a flush reports the first refusal that no flush reported, and the
        # later ones count as reported with it.
        kept = self._refusals.pop(stream, None)
        if kept is not None:
            future.set_exception(kept[1])
        elif error is not None:
            future.set_exception(error)
        else:
            future.set_result(job.flushed)

    def _keep(self, stream: _Stream, seq: int, refusal: StreamError) -> None:
        # Core reports the appends of an outage again in the next flush, so only a
        # refusal waits for a caller.
        if refusal.reason == StreamErrorReason.STREAM_ERROR_REASON_STORE_UNAVAILABLE:
            return
        kept = self._refusals.get(stream)
        if kept is None or seq < kept[0]:
            self._refusals[stream] = (seq, refusal)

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
                # Half the task timeout ends a hung call before the Workflow Task
                # heartbeats. One attempt ends a call immediately at an outage. So by
                # default the task fails, and neither writes to History.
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
                # This error is no Temporal failure, so it fails the Workflow Task
                # unless the Workflow's failure exception types include it. The next
                # attempt of the task calls the Store again.
                raise RuntimeError(
                    f"The Stream Store '{store.name()}' didn't serve the {operation} "
                    f"call: {err.__cause__ or err}"
                ) from err
            raise error from err


class _StreamCommandSender:  # pyright: ignore[reportUnusedClass]
    """Hands the Stream commands of a running activation to Core, in the order that
    Workflow code issued them.

    Workflow code calls it on its own thread. The codec runs on the Worker's event
    loop, so ``send`` encodes and submits the commands there, after the hand-off
    before it. It returns the metrics of the uploads to external storage.
    """

    def __init__(
        self,
        send: Callable[
            [Sequence[temporalio.bridge.proto.workflow_commands.WorkflowCommand]],
            Awaitable[temporalio.converter._extstore.StorageOperationMetrics],
        ],
    ) -> None:
        self._send = send
        self._loop = asyncio.get_running_loop()
        self._last: concurrent.futures.Future[None] | None = None
        self._uploads = temporalio.converter._extstore.StorageOperationMetrics()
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
        self._uploads.merge(await self._send(commands))

    async def sent(self) -> temporalio.converter._extstore.StorageOperationMetrics:
        """Wait until Core has each hand-off of the activation, and return the metrics
        of their uploads. Raise the error of a hand-off that failed. The completion
        must reach Core after them.
        """
        last, self._last = self._last, None
        if last is not None:
            await asyncio.wrap_future(last)
        uploads, self._uploads = (
            self._uploads,
            temporalio.converter._extstore.StorageOperationMetrics(),
        )
        return uploads

    def close(self) -> None:
        """Drop each later hand-off. A deadlocked activation runs on after its Workflow
        Task failed, and Core would take its hand-offs as commands of the next
        Workflow Task of the run.
        """
        with self._lock:
            self._closed = True


async def _wait(result: asyncio.Future[_T]) -> _T:
    """Wait for the result of a call. A cancel of the caller ends the wait
    immediately and cancels ``result``.

    Core still answers a flush that it has started, and the SDK drops its answer
    when it comes.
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
            workflow_store_configs=[],
            stores=[],
        )
    default_config, store_configs = stream_config._workflow_store_configs_for_core()
    return temporalio.bridge.streams.WorkerStreams(
        limits=stream_config._limits(),
        default_workflow_store_config=default_config,
        workflow_store_configs=list(store_configs),
        stores=[
            (store.name(), _StoreCaller(store))
            for store in sorted(stream_config.stores, key=lambda store: store.name())
        ],
    )
