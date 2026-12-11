"""Stream calls of Workflow code.

Workflow code must do the same thing each time it replays, but a Store call is I/O
whose answer can change. So Workflow code never calls a Store itself:

* An append is a command. Core makes the Store call while the Workflow Task is
  open, gives Workflow code the result in an activation, and records the result in
  a ``core_stream_append`` marker in History. A replay takes the result from the
  marker and doesn't call the Store, so it writes nothing.
* A read is a command too. Core reads one page from the Store, and its
  ``core_stream_read`` marker keeps where the page starts, how many Records it has
  and a digest of them, not the Records. A replay reads the same Records from the
  Store again and checks them against the digest. If they changed or are gone, the
  replay can't go the same way, so Core fails the Workflow Task with
  :py:class:`temporalio.workflow.StreamReplayError`.
* Core has no command for create and describe, so they run as Local Activities of
  the SDK. History records their results as it does for any Local Activity.

Each append and read command names its Store: the one that the call's ref names, or
else the one that the selector picks, or the only Store. So Core fails a replay that
ends up with another Store. A create or describe passes the Store name to its Local
Activity, and a create returns a ref with that name, so later calls on the Stream
keep that Store.
"""

from __future__ import annotations

import asyncio
import typing
from collections.abc import Awaitable, Callable, Generator
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any, TypeVar

import google.protobuf.json_format
import google.protobuf.message
from nexusrpc import OutputT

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
from temporalio.bridge.proto.workflow_activation import StreamAppended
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

from ._interceptor import StartLocalActivityInput, StartNexusOperationInput

if TYPE_CHECKING:
    from ._workflow_instance import _WorkflowInstanceImpl

_STORE_CALL_ACTIVITY = "__temporal_stream_store_call"

_T = TypeVar("_T")


@dataclass
class _Read:
    waiter: asyncio.Future[Any]
    page_type: Any


class _WorkflowStreams:  # pyright: ignore[reportUnusedClass]
    """The Stream calls of one Workflow run. Appends and reads become Core commands,
    and create and describe become Local Activities, because Core has no commands
    for them.
    """

    def __init__(
        self,
        instance: _WorkflowInstanceImpl,
        stream_config: temporalio.streams.StreamConfig | None,
    ) -> None:
        self._instance = instance
        self._stream_config = stream_config
        self._appends: dict[int, asyncio.Future[StreamAppended]] = {}
        # Core still gives a cancelled read its one result, so keep the read until then.
        self._reads: dict[int, _Read] = {}

    async def start(
        self, input: StartNexusOperationInput[Any, OutputT]
    ) -> temporalio.workflow.NexusOperationHandle[OutputT]:
        """Make a Stream call, and return its handle when the call is done.

        Each call adds its command before its first wait, so that the commands keep
        the order of the calls.
        """
        instance = self._instance
        instance._assert_not_read_only("start a Stream call")
        request = input.input
        output_type: Any = input.output_type
        if isinstance(request, models.ReadRecordsRequest):
            return _StreamCall(await self._read(request, output_type))
        response: google.protobuf.message.Message
        if isinstance(request, models.AppendRecordsRequest):
            response = await self._append(request)
        elif isinstance(request, models.CreateStreamRequest):
            response = await self._create(request)
        elif isinstance(request, models.DescribeStreamRequest):
            response = await self._describe(request)
        else:
            raise TypeError(
                f"{type(request).__name__} is not a Stream request of Workflow code"
            )
        return _StreamCall(
            _model_from_proto(
                response,
                output_type,
                instance._context_free_payload_converter,
                instance._context_free_failure_converter,
            )
        )

    def start_nowait(
        self, input: StartNexusOperationInput[Any, OutputT]
    ) -> temporalio.workflow.NexusOperationHandle[OutputT]:
        """Add the command of an append and return its handle without a wait.

        A create or a describe can't start this way, since :py:meth:`start` turns its
        Local Activity failure into a Stream error while it waits.
        """
        self._instance._assert_not_read_only("start a Stream call")
        request = input.input
        if not isinstance(request, models.AppendRecordsRequest):
            raise TypeError(
                f"{type(request).__name__} can't start without a wait, only an "
                "AppendRecordsRequest can"
            )
        output_type: Any = input.output_type
        appended = self._add_append(request)
        # Workflow code may never await the handle, and asyncio would log its error.
        appended.add_done_callback(lambda done: done.cancelled() or done.exception())
        return _StreamAppend(self._instance, appended, output_type)

    async def _append(
        self, request: models.AppendRecordsRequest[Any]
    ) -> proto.AppendRecordsResponse:
        return _append_response(await _wait(self._add_append(request)))

    def _add_append(
        self, request: models.AppendRecordsRequest[Any]
    ) -> asyncio.Future[StreamAppended]:
        instance = self._instance
        store = self._store(request.stream_ref)
        # The generated converter encodes each Record body with the Workflow's payload
        # converter. Core adds the Producer, so the command has no Producer.
        message = _model_to_proto(
            request,
            instance._context_free_payload_converter,
            instance._context_free_failure_converter,
        )
        assert isinstance(message, sdk.AppendRecordsRequest)
        seq = instance._next_seq("stream_append")
        append = instance._add_command().append_to_stream
        append.seq = seq
        # Core checks the Store of a command on replay.
        append.stream.id, append.stream.store = request.stream_ref.id, store.name()
        append.bodies.extend(record.body for record in message.records)
        result = self._appends[seq] = instance.create_future()
        return result

    async def _read(
        self, request: models.ReadRecordsRequest[Any], page_type: Any
    ) -> Any:
        # Without a body type, the page would fail the task when it comes, so fail the
        # caller here, before the command.
        if typing.get_args(page_type) == (object,):
            raise TypeError(
                "Cannot read a Stream with no body type. Give get_stream a "
                "body_type, or a StreamRef with a type argument."
            )
        instance = self._instance
        store = self._store(request.stream_ref)
        # A bad argument raises here, before the completion gets the command.
        read = temporalio.bridge.proto.workflow_commands.ReadStream(
            stream=sdk.StreamRef(id=request.stream_ref.id, store=store.name()),
            after_offset=request.after_offset or b"",
            max_records=request.max_records or 0,
            max_bytes=request.max_bytes or 0,
        )
        if request.wait is not None:
            read.wait.FromTimedelta(request.wait)
        read.seq = seq = instance._next_seq("stream_read")
        instance._add_command().read_stream.CopyFrom(read)
        waiter = instance.create_future()
        self._reads[seq] = _Read(waiter, page_type)
        return await _wait(waiter)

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

    def resolve_append(
        self, job: temporalio.bridge.proto.workflow_activation.ResolveStreamAppend
    ) -> None:
        future = self._appends.pop(job.seq, None)
        if future is None:
            raise RuntimeError(f"Failed finding Stream append for sequence {job.seq}")
        # Core completes writes even after their caller is cancelled.
        if future.done():
            return
        if job.HasField("failed"):
            future.set_exception(self._error(job.failed))
        else:
            future.set_result(job.appended)

    def resolve_read(
        self, job: temporalio.bridge.proto.workflow_activation.ResolveStreamRead
    ) -> None:
        read = self._reads.pop(job.seq, None)
        if read is None:
            raise RuntimeError(f"Failed finding Stream read for sequence {job.seq}")
        if read.waiter.done():
            return
        if job.HasField("failed"):
            read.waiter.set_exception(self._error(job.failed))
            return
        page = proto.ReadRecordsResponse(records=job.page.records)
        # Convert in the activation, so a body that doesn't fit its type fails the
        # activation before Workflow code goes on.
        read.waiter.set_result(
            _model_from_proto(
                page,
                read.page_type,
                self._instance._context_free_payload_converter,
                self._instance._context_free_failure_converter,
            )
        )

    def _error(self, failure: temporalio.api.failure.v1.Failure) -> BaseException:
        instance = self._instance
        return _stream_error_from_failure(failure) or (
            instance._context_free_failure_converter.from_failure(
                failure, instance._context_free_payload_converter
            )
        )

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


async def _wait(result: asyncio.Future[_T]) -> _T:
    """Wait for the result of a call. A cancel of the caller ends the wait
    immediately and cancels ``result``.

    Core still finishes an append that it has started, and the SDK drops its result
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


def _append_response(appended: StreamAppended) -> proto.AppendRecordsResponse:
    return proto.AppendRecordsResponse(
        first_offset=appended.first_offset, last_offset=appended.last_offset
    )


class _StreamAppend(temporalio.workflow.NexusOperationHandle[OutputT]):
    """The handle of an append that started without a wait. It's done when Core
    answers the append.
    """

    def __init__(
        self,
        instance: _WorkflowInstanceImpl,
        appended: asyncio.Future[StreamAppended],
        output_type: Any,
    ) -> None:
        self._instance = instance
        self._appended = appended
        self._output_type = output_type

    @property
    def operation_token(self) -> str | None:
        return None

    def __await__(self) -> Generator[Any, Any, OutputT]:
        return self._result().__await__()

    def cancel(self) -> bool:
        # Core finishes an append that it has started.
        return False

    async def _result(self) -> OutputT:
        # asyncio.wait doesn't cancel the append's future, so a later await still gets
        # the answer.
        await asyncio.wait([self._appended])
        instance = self._instance
        return _model_from_proto(
            _append_response(self._appended.result()),
            self._output_type,
            instance._context_free_payload_converter,
            instance._context_free_failure_converter,
        )


class _StreamCall(temporalio.workflow.NexusOperationHandle[OutputT]):
    """The handle of a Workflow Stream call, which is done when Workflow code gets
    the handle.
    """

    def __init__(self, result: OutputT) -> None:
        self._result = result

    @property
    def operation_token(self) -> str | None:
        return None

    def __await__(self) -> Generator[Any, Any, OutputT]:
        yield from ()
        return self._result

    def cancel(self) -> bool:
        return False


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
    """Return the ``StreamError`` of a failure with Stream details, or ``None``.

    Core writes the details as binary, and the default converter writes them as
    JSON, so this reads both encodings.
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
    read_time: timedelta | None,
) -> temporalio.bridge.streams.WorkerStreams:
    """Give Core the limits, the Workflow Store configs and a caller for each Store of
    the Stream config.
    """
    read_time_millis = (
        read_time // timedelta(milliseconds=1) if read_time is not None else None
    )
    if stream_config is None:
        return temporalio.bridge.streams.WorkerStreams(
            limits=None,
            default_workflow_store_config=None,
            workflow_store_configs=[],
            stores=[],
            read_time_millis=read_time_millis,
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
        read_time_millis=read_time_millis,
    )
