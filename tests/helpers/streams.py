"""Helpers for the tests of Streams."""

import asyncio
import collections
import selectors
import uuid
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Coroutine,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, TypeVar

from google.protobuf.message import Message

import temporalio.api.common.v1
import temporalio.api.streamservice.v1
import temporalio.client
import temporalio.converter
import temporalio.streams
import temporalio.testing
import temporalio.worker
from temporalio.nexus.system.stream_service import StreamRecord
from temporalio.nexus.system.stream_service.client import Stream
from tests.helpers import new_worker

_T = TypeVar("_T")

CodecCall = tuple[str, temporalio.converter.SerializationContext | None, int]


class ContextCodec(
    temporalio.converter.PayloadCodec, temporalio.converter.WithSerializationContext
):
    """Wraps each payload with the kind of its serialization context as a key, and
    refuses to unwrap a payload with another key. ``calls`` logs the context and the
    payload count of each call.
    """

    def __init__(
        self,
        calls: list[CodecCall] | None = None,
        context: temporalio.converter.SerializationContext | None = None,
    ) -> None:
        self.calls: list[CodecCall] = [] if calls is None else calls
        self._context = context

    def with_context(
        self, context: temporalio.converter.SerializationContext
    ) -> "ContextCodec":
        return ContextCodec(self.calls, context)

    async def encode(
        self, payloads: Sequence[temporalio.api.common.v1.Payload]
    ) -> list[temporalio.api.common.v1.Payload]:
        self.calls.append(("encode", self._context, len(payloads)))
        return [wrapped(payload, self._context) for payload in payloads]

    async def decode(
        self, payloads: Sequence[temporalio.api.common.v1.Payload]
    ) -> list[temporalio.api.common.v1.Payload]:
        self.calls.append(("decode", self._context, len(payloads)))
        decoded: list[temporalio.api.common.v1.Payload] = []
        for payload in payloads:
            if payload.metadata.get("encoding") == b"test/wrapped":
                key = wrapped(
                    temporalio.api.common.v1.Payload(), self._context
                ).metadata["context"]
                assert payload.metadata["context"] == key, (
                    f"{payload} isn't for {key!r}"
                )
                payload = temporalio.api.common.v1.Payload.FromString(payload.data)
            decoded.append(payload)
        return decoded


def wrapped(
    payload: temporalio.api.common.v1.Payload,
    context: temporalio.converter.SerializationContext | None = None,
) -> temporalio.api.common.v1.Payload:
    """Return ``payload`` as a :py:class:`ContextCodec` encodes it with ``context``."""
    return temporalio.api.common.v1.Payload(
        metadata={
            "encoding": b"test/wrapped",
            "context": type(context).__name__.encode(),
        },
        data=payload.SerializeToString(),
    )


Fault = Callable[[Callable[[], Awaitable[Any]]], Awaitable[Any]]
"""What a :py:class:`FaultStore` does with one call. It gets the call of the memory Store."""


@contextmanager
def failure_note(note: str) -> Iterator[None]:
    """Add ``note`` to a failure in the block, such as the seed of a generated case."""
    try:
        yield
    except BaseException as err:
        err.add_note(note)
        raise


def raises(error: BaseException) -> Fault:
    """Return a fault that fails a call, and doesn't call the memory Store."""

    async def fault(_call: Callable[[], Awaitable[Any]]) -> Any:
        raise error

    return fault


def answers(response: Message) -> Fault:
    """Return a fault that answers a call with ``response``, with no Store call."""

    async def fault(_call: Callable[[], Awaitable[Any]]) -> Any:
        return response

    return fault


def loses_answer() -> Fault:
    """Return a fault that calls the memory Store and then fails as an outage."""

    async def fault(call: Callable[[], Awaitable[Any]]) -> Any:
        await call()
        raise ConnectionError("The answer of the Store was lost")

    return fault


def sets(event: asyncio.Event) -> Fault:
    """Return a fault that calls the memory Store, and then sets ``event``."""

    async def fault(call: Callable[[], Awaitable[Any]]) -> Any:
        response = await call()
        event.set()
        return response

    return fault


class Hold:
    """A fault that holds a call until :py:meth:`release`, before the memory Store."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.cancelled = asyncio.Event()
        self._released = asyncio.Event()

    def release(self) -> None:
        self._released.set()

    async def __call__(self, call: Callable[[], Awaitable[Any]]) -> Any:
        self.started.set()
        try:
            await self._released.wait()
        except asyncio.CancelledError:
            self.cancelled.set()
            raise
        return await call()


class FaultStore(temporalio.streams.StreamStore):
    """Stream Store around a :py:class:`MemoryStreamStore`, which logs each request
    and runs the next fault of its method, if one is queued. Core also calls the two
    watch methods for a Worker that reads no Stream, so they aren't in the log.
    """

    def __init__(self, name: str = "memory") -> None:
        self.memory = temporalio.testing.MemoryStreamStore(name=name)
        self.calls: list[tuple[Any, str | None]] = []
        """Each request, with its request id, which is ``None`` for a read and a
        describe."""
        self.contexts: list[temporalio.streams.StreamStoreCallContext] = []
        """The context of each call in :py:attr:`calls`."""
        self.faults: dict[str, collections.deque[Fault]] = collections.defaultdict(
            collections.deque
        )
        self.watched: asyncio.Queue[temporalio.api.streamservice.v1.StreamWatch] = (
            asyncio.Queue()
        )
        """The watch of each read that left one. Its run then waits for its notifier."""
        self.open_iterators = 0
        """The number of iterators of due watches that nobody closed."""

    @property
    def requests(self) -> list[Any]:
        """Each request of :py:attr:`calls`."""
        return [request for request, _ in self.calls]

    def name(self) -> str:
        return self.memory.name()

    async def create_stream(
        self,
        request: temporalio.api.streamservice.v1.CreateStreamRequest,
        *,
        request_id: str,
        context: temporalio.streams.StreamStoreCallContext,
    ) -> temporalio.api.streamservice.v1.CreateStreamResponse:
        return await self._call("create_stream", request, context, request_id)

    async def append_records(
        self,
        request: temporalio.api.streamservice.v1.AppendRecordsRequest,
        *,
        request_id: str,
        context: temporalio.streams.StreamStoreCallContext,
    ) -> temporalio.api.streamservice.v1.AppendRecordsResponse:
        return await self._call("append_records", request, context, request_id)

    async def read_records(
        self,
        request: temporalio.api.streamservice.v1.ReadRecordsRequest,
        *,
        context: temporalio.streams.StreamStoreCallContext,
    ) -> temporalio.api.streamservice.v1.ReadRecordsResponse:
        response = await self._call("read_records", request, context)
        # A fault can answer with a wrong response.
        if getattr(response, "watched", False):
            self.watched.put_nowait(request.watch)
        return response

    async def describe_stream(
        self,
        request: temporalio.api.streamservice.v1.DescribeStreamRequest,
        *,
        context: temporalio.streams.StreamStoreCallContext,
    ) -> temporalio.api.streamservice.v1.DescribeStreamResponse:
        return await self._call("describe_stream", request, context)

    async def due_watches(
        self,
        request: temporalio.api.streamservice.v1.DueWatchesRequest,
        *,
        context: temporalio.streams.StreamStoreCallContext,
    ) -> AsyncIterator[temporalio.api.streamservice.v1.DueWatch]:
        self.open_iterators += 1
        try:
            async for watch in self.memory.due_watches(request, context=context):
                yield watch
        finally:
            self.open_iterators -= 1

    async def remove_watches(
        self,
        request: temporalio.api.streamservice.v1.RemoveWatchesRequest,
        *,
        context: temporalio.streams.StreamStoreCallContext,
    ) -> temporalio.api.streamservice.v1.RemoveWatchesResponse:
        return await self.memory.remove_watches(request, context=context)

    async def _call(
        self,
        method: str,
        request: Message,
        context: temporalio.streams.StreamStoreCallContext,
        request_id: str | None = None,
    ) -> Any:
        self.calls.append((request, request_id))
        self.contexts.append(context)

        async def call() -> Any:
            if request_id is None:
                return await getattr(self.memory, method)(request, context=context)
            return await getattr(self.memory, method)(
                request, request_id=request_id, context=context
            )

        if self.faults[method]:
            return await self.faults[method].popleft()(call)
        return await call()


async def written_records(stream: Stream[_T]) -> list[StreamRecord[_T]]:
    """Read the Records that the Stream has now, without waiting for new ones."""
    last_offset = (await stream.describe()).last_offset
    records: list[StreamRecord[_T]] = []
    if last_offset:
        async for record in stream.read():
            records.append(record)
            if record.offset == last_offset:
                break
    return records


def stream_client(
    client: temporalio.client.Client,
    *stores: temporalio.streams.StreamStore,
    store_selector: Callable[
        [temporalio.streams.StreamSelectContext], temporalio.streams.StreamStore
    ]
    | None = None,
    **limits: Any,
) -> temporalio.client.Client:
    """Return a client on the connection of ``client`` with the given Stream Stores
    and limits.
    """
    config = client.config()
    config["stream_config"] = temporalio.streams.StreamConfig(
        stores, store_selector=store_selector, **limits
    )
    return temporalio.client.Client(**config)


@dataclass
class RunOptions:
    """Workflow and Worker settings for :py:func:`run`."""

    workflow: Any
    args: Sequence[Any] = ()
    activities: Sequence[Callable[..., Any]] = ()
    cached: bool = True
    """If false, the Worker caches no run, so each Workflow Task replays its run."""

    replay: bool = False
    """Whether a ``Replayer`` with the Stream config of the client replays the History."""

    task_timeout: timedelta | None = None
    worker: Mapping[str, Any] = field(default_factory=dict)
    during: (
        Callable[
            [temporalio.client.WorkflowHandle[Any, Any], temporalio.worker.Worker],
            Awaitable[None],
        ]
        | None
    ) = None
    """Called once the Workflow has started, while its Worker runs."""


@dataclass
class Run:
    """Workflow result and History returned by :py:func:`run`."""

    result: Any
    """The result of the Workflow, or the error that it failed with."""

    history: temporalio.client.WorkflowHistory


async def run(client: temporalio.client.Client, options: RunOptions) -> Run:
    """Run a Workflow to its end on a new Worker."""
    async with new_worker(
        client,
        options.workflow,
        activities=options.activities,
        max_cached_workflows=1000 if options.cached else 0,
        **options.worker,
    ) as worker:
        handle = await client.start_workflow(
            options.workflow.run,
            args=options.args,
            id=f"wf-{uuid.uuid4()}",
            task_queue=worker.task_queue,
            task_timeout=options.task_timeout,
        )
        if options.during:
            await options.during(handle, worker)
        result: Any
        try:
            result = await handle.result()
        except temporalio.client.WorkflowFailureError as err:
            result = err
    history = await handle.fetch_history()
    if options.replay:
        await temporalio.worker.Replayer(
            workflows=[options.workflow],
            data_converter=client.data_converter,
            stream_config=client._config["stream_config"],
        ).replay_workflow(history)
    return Run(result, history)


class _JumpingSelector(selectors.DefaultSelector):
    """Selector that moves the clock of its loop past a wait and doesn't wait."""

    def __init__(self, loop: "VirtualClockLoop") -> None:
        super().__init__()
        self._loop = loop

    def select(
        self, timeout: float | None = None
    ) -> list[tuple[selectors.SelectorKey, int]]:
        # With no timer, only another thread can wake the loop, so this waits for it.
        if timeout is None:
            return super().select(None)
        events = super().select(0)
        if not events:
            self._loop.now += max(timeout, 0)
        return events


class VirtualClockLoop(asyncio.SelectorEventLoop):
    """Event loop whose clock jumps to its next timer when no task can run.

    A test on it must not wait for another thread while a timer is pending, since
    the clock then jumps past the wait.
    """

    def __init__(self) -> None:
        self.now = 0.0
        super().__init__(_JumpingSelector(self))
        # asyncio runs a timer that is due within the resolution of the real clock, which is
        # about 16 ms on Windows. This clock is exact, so its timers run when they are due.
        self._clock_resolution = 1e-9

    def time(self) -> float:
        return self.now


def run_with_virtual_clock(main: Coroutine[Any, Any, _T]) -> _T:
    """Run ``main`` on a new :py:class:`VirtualClockLoop` and return its result."""
    with asyncio.Runner(loop_factory=VirtualClockLoop) as runner:
        return runner.run(main)
