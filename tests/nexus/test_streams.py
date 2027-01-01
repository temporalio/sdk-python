"""Tests of the client path of Streams, with no server."""

import asyncio
import collections
import contextvars
import copy
import dataclasses
import functools
import gc
import pickle
import random
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, assert_type, cast, get_args
from unittest.mock import Mock, patch

import pytest
from google.protobuf.message import Message
from google.protobuf.timestamp_pb2 import Timestamp

import temporalio.activity
import temporalio.api.common.v1
import temporalio.api.enums.v1
import temporalio.api.failure.v1
import temporalio.api.sdk.v1 as sdk
import temporalio.api.stream.v1
import temporalio.api.stream.v1 as stream_api
import temporalio.api.streamservice.v1 as proto
import temporalio.bridge.streams
import temporalio.client
import temporalio.client._stream_store
import temporalio.converter
import temporalio.exceptions
import temporalio.nexus.system._support
import temporalio.nexus.system.stream_service
import temporalio.nexus.system.stream_service.client
import temporalio.service
import temporalio.streams
import temporalio.testing
import temporalio.worker._workflow_streams
from temporalio.nexus.system.stream_service._item_iterator import ItemIterator
from temporalio.streams._store import _StreamLimits
from temporalio.types import ReturnType
from tests.helpers.streams import (
    ContextCodec,
    Fault,
    FaultStore,
    Hold,
    answers,
    failure_note,
    loses_answer,
    raises,
    run_with_virtual_clock,
    sets,
    wrapped,
    written_records,
)

_UNAVAILABLE = (
    temporalio.api.enums.v1.StreamErrorReason.STREAM_ERROR_REASON_STORE_UNAVAILABLE
)
_INVALID_ARGUMENT = (
    temporalio.api.enums.v1.StreamErrorReason.STREAM_ERROR_REASON_INVALID_ARGUMENT
)
_CORRUPT = temporalio.api.enums.v1.StreamErrorReason.STREAM_ERROR_REASON_STORE_CORRUPT


class _Interceptor(temporalio.client.Interceptor):
    """Gives a client the outbound interceptor that ``outbound`` makes."""

    def __init__(
        self,
        outbound: Callable[
            [temporalio.client.OutboundInterceptor],
            temporalio.client.OutboundInterceptor,
        ],
    ) -> None:
        super().__init__()
        self._outbound = outbound

    def intercept_client(
        self, next: temporalio.client.OutboundInterceptor
    ) -> temporalio.client.OutboundInterceptor:
        return self._outbound(next)


class _RecordingOutbound(temporalio.client.OutboundInterceptor):
    """Logs the Store name of the ref of each Stream request before and after its
    call.
    """

    def __init__(
        self,
        next: temporalio.client.OutboundInterceptor,
        stores: list[tuple[str | None, str | None]],
    ) -> None:
        super().__init__(next)
        self._stores = stores

    async def _record(self, request: Any, call: Awaitable[ReturnType]) -> ReturnType:
        ref = getattr(request, "new_stream_ref", None) or request.stream_ref
        before = ref.store
        try:
            return await call
        finally:
            self._stores.append((before, ref.store))

    async def start_create_stream(
        self,
        request: temporalio.nexus.system.stream_service.models.CreateStreamRequest[Any],
        output_type: type[
            temporalio.nexus.system.stream_service.models.CreateStreamResult[Any]
        ]
        | None = None,
        *,
        rpc_metadata: Mapping[str, str | bytes] | None,
        rpc_timeout: timedelta | None,
    ) -> temporalio.nexus.system.stream_service.models.CreateStreamResult[Any]:
        return await self._record(
            request,
            self.next.start_create_stream(
                request, output_type, rpc_metadata=rpc_metadata, rpc_timeout=rpc_timeout
            ),
        )

    def start_append_records(
        self,
        request: temporalio.nexus.system.stream_service.models.AppendRecordsRequest[
            Any
        ],
        *,
        rpc_metadata: Mapping[str, str | bytes] | None,
        rpc_timeout: timedelta | None,
    ) -> None:
        before = request.stream_ref.store
        try:
            self.next.start_append_records(
                request, rpc_metadata=rpc_metadata, rpc_timeout=rpc_timeout
            )
        finally:
            self._stores.append((before, request.stream_ref.store))

    async def start_flush_stream(
        self,
        request: temporalio.nexus.system.stream_service.models.FlushStreamRequest[Any],
    ) -> temporalio.nexus.system.stream_service.models.FlushStreamResponse:
        before = request.stream_ref.store
        try:
            return await self.next.start_flush_stream(request)
        finally:
            self._stores.append((before, request.stream_ref.store))

    def start_read_records(
        self,
        request: temporalio.nexus.system.stream_service.models.ReadRecordsRequest[Any],
        item_type: type[temporalio.nexus.system.stream_service.models.StreamRecord[Any]]
        | None = None,
        *,
        rpc_metadata: Mapping[str, str | bytes] | None,
        rpc_timeout: timedelta | None,
    ) -> ItemIterator[temporalio.nexus.system.stream_service.models.StreamRecord[Any]]:
        before = request.stream_ref.store
        records = self.next.start_read_records(
            request, item_type, rpc_metadata=rpc_metadata, rpc_timeout=rpc_timeout
        )
        self._stores.append((before, request.stream_ref.store))
        return records

    async def start_describe_stream(
        self,
        request: temporalio.nexus.system.stream_service.models.DescribeStreamRequest[
            Any
        ],
        *,
        rpc_metadata: Mapping[str, str | bytes] | None,
        rpc_timeout: timedelta | None,
    ) -> temporalio.nexus.system.stream_service.models.DescribeStreamResponse:
        return await self._record(
            request,
            self.next.start_describe_stream(
                request, rpc_metadata=rpc_metadata, rpc_timeout=rpc_timeout
            ),
        )

    async def start_nexus_operation(
        self, input: temporalio.client.StartNexusOperationInput
    ) -> temporalio.client.NexusOperationHandle[Any]:
        raise AssertionError(
            "Stream calls must bypass generic Nexus start interception"
        )

    async def get_nexus_operation_result(
        self, input: temporalio.client.GetNexusOperationResultInput
    ) -> Any:
        raise AssertionError(
            "Stream calls must bypass generic Nexus result interception"
        )


async def _append_and_flush(stream: Any, *values: Any) -> Any:
    stream.append(*values)
    return await stream.flush()


def _client_producer(id: str) -> temporalio.nexus.system.stream_service.Producer:
    return temporalio.nexus.system.stream_service.Producer(
        kind=temporalio.nexus.system.stream_service.ProducerKindClient(
            temporalio.nexus.system.stream_service.ClientProducer(
                namespace="default", id=id
            )
        )
    )


def _producer_proto(producer: Any) -> temporalio.api.stream.v1.Producer:
    converter = temporalio.converter.DataConverter.default
    message = temporalio.client._stream_store._model_to_proto(
        producer, converter.payload_converter, converter.failure_converter
    )
    assert isinstance(message, temporalio.api.stream.v1.Producer)
    return message


@pytest.mark.parametrize("operation", ["create", "append", "read", "describe"])
@pytest.mark.parametrize(
    "routing", ["only", "selector", "explicit", "unknown", "unregistered"]
)
@pytest.mark.parametrize("in_activity", [False, True])
async def test_a_client_call_reaches_the_selected_store(
    operation: str, routing: str, in_activity: bool
) -> None:
    service_client = Mock(spec=temporalio.service.ServiceClient)
    a, b = FaultStore("a"), FaultStore("b")
    stores = [a] if routing == "only" else [a, b]
    selected = FaultStore("other") if routing == "unregistered" else b
    selects: list[temporalio.streams.StreamSelectContext] = []

    def selector(context: temporalio.streams.StreamSelectContext) -> FaultStore:
        selects.append(context)
        return selected

    ref_store = {"explicit": "a", "unknown": "unknown"}.get(routing)
    intercepted: list[tuple[str | None, str | None]] = []
    client = temporalio.client.Client(
        service_client,
        interceptors=[_Interceptor(lambda next: _RecordingOutbound(next, intercepted))],
        stream_config=temporalio.streams.StreamConfig(
            stores, store_selector=None if routing == "only" else selector
        ),
    )
    activity = temporalio.testing.ActivityEnvironment()
    activity.info = dataclasses.replace(
        activity.info, activity_id="activity", activity_run_id="run"
    )
    producer = (
        _producer_proto(activity.run(temporalio.streams.current_producer))
        if in_activity
        else temporalio.api.stream.v1.Producer(
            client=temporalio.api.stream.v1.ClientProducer(
                namespace="default", id=client._stream_producer_id
            )
        )
    )
    for store in stores:
        await store.memory.create_stream(
            proto.CreateStreamRequest(stream_id="s"),
            request_id="setup",
            context=temporalio.streams.StreamStoreCallContext(),
        )
    stream = client.get_stream(
        temporalio.nexus.system.stream_service.StreamRef[int](id="s", store=ref_store)
    )
    payload = temporalio.converter.PayloadConverter.default.to_payload
    page = proto.ReadRecordsResponse(
        records=[
            stream_api.StreamRecord(body=payload(1), offset=b"1", producer=producer)
        ]
    )
    for store in stores:
        store.faults["read_records"].extend([answers(page)] * 2)
    expected: Message
    if operation == "create":
        expected = proto.CreateStreamRequest(
            stream_id="s",
            id_conflict_policy=temporalio.api.enums.v1.StreamIdConflictPolicy.STREAM_ID_CONFLICT_POLICY_USE_EXISTING,
        )
    elif operation == "append":
        expected = proto.AppendRecordsRequest(
            stream_id="s",
            producer=producer,
            records=[
                temporalio.api.stream.v1.AppendRecord(body=payload(i)) for i in (3, 5)
            ],
        )
    elif operation == "read":
        expected = proto.ReadRecordsRequest(
            stream_id="s", after_offset=b"0", max_records=2, max_bytes=4096
        )
    else:
        expected = proto.DescribeStreamRequest(stream_id="s")

    async def call() -> Any:
        if operation == "create":
            return await client.create_stream(
                id="s",
                store=ref_store,
                body_type=int,
                id_conflict_policy=temporalio.nexus.system.stream_service.StreamIdConflictPolicy.StreamIdConflictPolicyUseExisting,
            )
        if operation == "append":
            return await _append_and_flush(stream, 3, 5)
        if operation == "read":
            return await anext(
                stream.read(after_offset=b"0", max_records=2, max_bytes=4096)
            )
        return await stream.describe()

    if routing in ("unknown", "unregistered"):
        with pytest.raises(ValueError):
            await (activity.run(call) if in_activity else call())
        assert not a.calls and not b.calls and not service_client.mock_calls
        return

    for _ in range(2):
        result = await (activity.run(call) if in_activity else call())
        if operation == "create":
            assert result.created is False
            assert (
                result.stream_ref
                == temporalio.nexus.system.stream_service.StreamRef(
                    id="s", store="b" if routing == "selector" else "a"
                )
            )
    chosen, other = (b, a) if routing == "selector" else (a, b)
    assert chosen.requests == [expected, expected]
    assert not other.calls and not service_client.mock_calls
    ids = [request_id for _, request_id in chosen.calls]
    if operation in ("create", "append"):
        assert all(ids) and ids[0] != ids[1]
    else:
        assert ids == [None, None]
    # The interceptor sees each append and each flush.
    assert intercepted == [(ref_store, ref_store)] * (4 if operation == "append" else 2)
    # A flush also selects a Store because the Store is part of the append line's key.
    assert selects == (
        [temporalio.streams.StreamSelectContext(id="s", namespace="default")]
        * (4 if operation == "append" else 2)
        if routing == "selector"
        else []
    )


async def test_a_client_without_stream_config_does_not_call_the_server() -> None:
    service_client = Mock(spec=temporalio.service.ServiceClient)
    with pytest.raises(ValueError):
        await temporalio.client.Client(service_client).create_stream(id="s")
    assert not service_client.mock_calls


async def test_a_connected_client_and_its_copy_call_the_selected_store() -> None:
    a, b = FaultStore("a"), FaultStore("b")
    # A lazy client dials no server, and Stream calls never reach one.
    config: temporalio.client.ClientConnectConfig = {
        "target_host": "localhost:7233",
        "lazy": True,
        "stream_config": temporalio.streams.StreamConfig(
            [a, b], store_selector=lambda _: b
        ),
    }
    client = await temporalio.client.Client.connect(**config)
    # A plugin or test that adds an interceptor makes a new client from this config.
    copy = temporalio.client.Client(**client.config())
    for stream_id, each in (("connected", client), ("copy", copy)):
        stream = await each.create_stream(id=stream_id)
        assert stream.stream_ref.store == "b"
    assert b.requests == [
        proto.CreateStreamRequest(stream_id="connected"),
        proto.CreateStreamRequest(stream_id="copy"),
    ]
    assert not a.calls


async def test_a_stream_hook_can_change_the_request_and_response() -> None:
    metadata: dict[str, str | bytes] = {"key": "value", "binary": b"value"}
    timeout = timedelta(seconds=3)
    received: list[tuple[object, object, object]] = []

    class Edit(temporalio.client.OutboundInterceptor):
        async def start_create_stream(
            self,
            request: temporalio.nexus.system.stream_service.models.CreateStreamRequest[
                Any
            ],
            output_type: type[
                temporalio.nexus.system.stream_service.models.CreateStreamResult[Any]
            ]
            | None = None,
            *,
            rpc_metadata: Mapping[str, str | bytes] | None,
            rpc_timeout: timedelta | None,
        ) -> temporalio.nexus.system.stream_service.models.CreateStreamResult[Any]:
            received.append((output_type, rpc_metadata, rpc_timeout))
            response = await super().start_create_stream(
                dataclasses.replace(
                    request,
                    new_stream_ref=dataclasses.replace(
                        request.new_stream_ref, id="changed"
                    ),
                ),
                output_type,
                rpc_metadata=rpc_metadata,
                rpc_timeout=rpc_timeout,
            )
            return dataclasses.replace(response, created=False)

    store = FaultStore()
    client = temporalio.client.Client(
        Mock(spec=temporalio.service.ServiceClient),
        stream_config=temporalio.streams.StreamConfig([store]),
        interceptors=[_Interceptor(Edit)],
    )
    stream = await client.create_stream(
        id="original",
        body_type=int,
        rpc_metadata=metadata,
        rpc_timeout=timeout,
    )
    assert stream.stream_ref.id == "changed"
    assert stream.created is False
    assert store.requests == [proto.CreateStreamRequest(stream_id="changed")]
    assert received == [
        (
            temporalio.nexus.system.stream_service.models.CreateStreamResult[int],
            metadata,
            timeout,
        )
    ]
    assert store.contexts == [
        temporalio.streams.StreamStoreCallContext(rpc_metadata=metadata)
    ]


async def test_a_client_append_calls_the_store_at_once_and_a_flush_reports_the_first_refusal() -> (
    None
):
    store, answered = FaultStore(), asyncio.Event()
    fenced = temporalio.streams.StreamError(
        "fenced",
        reason=temporalio.api.enums.v1.StreamErrorReason.STREAM_ERROR_REASON_FENCED,
    )

    async def slow_answer(call: Callable[[], Awaitable[Any]]) -> Any:
        response = await call()
        await answered.wait()
        return response

    third = asyncio.Event()
    store.faults["append_records"].extend([slow_answer, raises(fenced), sets(third)])
    client = temporalio.client.Client(
        Mock(spec=temporalio.service.ServiceClient),
        stream_config=temporalio.streams.StreamConfig([store]),
    )
    stream = await client.create_stream(id="s", body_type=int)
    stream.append(1)
    stream.append(2)
    stream.append(3)
    flushing = asyncio.create_task(stream.flush())
    await third.wait()
    # Each append reached the Store before the Store responded to the first one, and
    # the flush waits for that response.
    assert [type(request) for request in store.requests] == [
        proto.CreateStreamRequest,
        *[proto.AppendRecordsRequest] * 3,
    ]
    assert not flushing.done()
    answered.set()
    with pytest.raises(temporalio.streams.StreamError) as raised:
        await flushing
    assert raised.value is fenced
    # The refusal didn't stop the next append, and only one flush reports it.
    flushed = await stream.flush()
    records = await written_records(stream)
    assert [record.body for record in records] == [1, 3]
    assert flushed.last_offset == records[-1].offset


@dataclasses.dataclass
class _ModelAppend:
    seq: int
    answer_at: float | None
    """When the Store responds, or ``None`` for a Store call that hangs."""
    timeout_at: float | None
    """Deadline for the Store call, or ``None`` if ``rpc_timeout`` is unset."""
    refused: bool
    result: Any = None
    """``("ok", offset)``, or the kind of the failure."""


@dataclasses.dataclass
class _ModelFlush:
    through: int
    failure: Any
    answer: Any = None


def test_client_flushes_report_the_first_failure_and_drop_the_newest_append_first() -> (
    None
):
    fenced = temporalio.api.enums.v1.StreamErrorReason.STREAM_ERROR_REASON_FENCED

    def kind(err: temporalio.streams.StreamError) -> str:
        if err.reason == fenced:
            return "fenced"
        for words, name in [
            ("the AppendRecords call within its rpc_timeout", "append timeout"),
            ("A flush was cancelled", "dropped"),
        ]:
            if words in err.message:
                return name
        raise AssertionError(err.message)

    async def script(rng: random.Random) -> None:
        loop = asyncio.get_running_loop()
        # Steps run at full seconds plus a few ticks. Store responses come at +0.25 s
        # and timeouts at +0.75 s, so none coincide.
        tick = 1 / 1024
        delays: dict[int, tuple[float | None, bool]] = {}
        store_calls: list[tuple[int, float]] = []
        cancels: list[tuple[int, float]] = []

        class PlannedStore(temporalio.testing.MemoryStreamStore):
            async def append_records(
                self,
                request: proto.AppendRecordsRequest,
                *,
                request_id: str,
                context: temporalio.streams.StreamStoreCallContext,
            ) -> proto.AppendRecordsResponse:
                seq = int.from_bytes(request.records[0].body.data[:2], "big")
                store_calls.append((seq, loop.time()))
                delay, refused = delays[seq]
                # Delay only the response to preserve write order.
                response = None
                if delay is not None and not refused:
                    response = await super().append_records(
                        request, request_id=request_id, context=context
                    )
                try:
                    await (
                        loop.create_future() if delay is None else asyncio.sleep(delay)
                    )
                except asyncio.CancelledError:
                    cancels.append((seq, loop.time()))
                    raise
                if response is None:
                    raise temporalio.streams.StreamError("fenced", reason=fenced)
                return response

        store = PlannedStore()
        client = temporalio.client.Client(
            Mock(spec=temporalio.service.ServiceClient),
            stream_config=temporalio.streams.StreamConfig([store]),
        )
        stream = await client.create_stream(id="s", body_type=bytes)

        appends: list[_ModelAppend] = []
        flushes: list[_ModelFlush] = []
        written: list[int] = []
        store_calls_expected: list[tuple[int, float]] = []
        cancels_expected: list[tuple[int, float]] = []
        model = SimpleNamespace(front=0, failure=None, last_offset=b"")

        def pending() -> list[_ModelAppend]:
            return [append for append in appends if append.result is None]

        def waiting() -> list[_ModelFlush]:
            return [flush for flush in flushes if flush.answer is None]

        def answer_through(seq: int, now: float) -> None:
            for flush in waiting():
                if flush.through < seq:
                    flush.answer = (flush.failure or ("ok", model.last_offset), now)

        def fold(now: float) -> None:
            while model.front < len(appends) and appends[model.front].result:
                append = appends[model.front]
                model.front += 1
                answer_through(append.seq, now)
                if append.result[0] == "ok":
                    model.last_offset = append.result[1]
                elif waiting():
                    waiting()[0].failure = waiting()[0].failure or append.result
                else:
                    model.failure = model.failure or append.result
            front = appends[model.front :]
            answer_through(front[0].seq if front else len(appends) + 1, now)

        def drop(failure: str, now: float, since: int = 1) -> None:
            for append in reversed(pending()):
                if append.seq >= since:
                    append.result = (failure,)
                    cancels_expected.append((append.seq, now))
            fold(now)

        def cancel(flush: _ModelFlush, now: float) -> None:
            queue = waiting()
            if flush not in queue:
                return
            flush.answer = (("cancelled",), now)
            later = queue.index(flush) + 1
            if flush.failure and later < len(queue):
                queue[later].failure = flush.failure
            elif flush.failure:
                model.failure = flush.failure
            drop("dropped", now)

        def advance(to: float) -> None:
            while True:
                now = min(
                    [
                        *(a.answer_at for a in pending() if a.answer_at is not None),
                        *(a.timeout_at for a in pending() if a.timeout_at is not None),
                    ],
                    default=float("inf"),
                )
                if now == float("inf") or now > to:
                    return
                for append in pending():
                    if append.answer_at == now and append.refused:
                        append.result = ("fenced",)
                    elif append.answer_at == now:
                        offset = written.index(append.seq) + 1
                        append.result = ("ok", offset.to_bytes(8, "big"))
                    elif append.timeout_at == now:
                        drop("append timeout", now, append.seq)
                fold(now)

        async def flushed() -> tuple[Any, float]:
            try:
                flush = await stream.flush()
                result: Any = ("ok", flush.last_offset or b"")
            except temporalio.streams.StreamError as err:
                result = (kind(err),)
            except asyncio.CancelledError:
                result = ("cancelled",)
            return result, loop.time()

        flush_tasks: list[asyncio.Task[tuple[Any, float]]] = []

        def start_flush() -> None:
            flushes.append(_ModelFlush(len(appends), model.failure))
            model.failure = None
            fold(loop.time())
            flush_tasks.append(asyncio.create_task(flushed()))

        def cancel_flush(at: int) -> None:
            cancel(flushes[at], loop.time())
            flush_tasks[at].cancel()

        for _ in range(rng.randrange(60)):
            now = loop.time()
            advance(now)
            [operation] = rng.choices(
                ["append", "flush", "cancel", "wait"], [5, 2, 1, 2]
            )
            if operation == "wait":
                await asyncio.sleep(rng.randrange(1, 4))
                continue
            if operation == "cancel" and flushes:
                cancel_flush(rng.randrange(len(flushes)))
            elif operation == "flush":
                start_flush()
            elif operation == "append":
                seq = len(appends) + 1
                delay = rng.choice([0.25, 1.25, 2.25, 3.25, 7.25, None])
                refused = rng.random() < 0.15
                timeout = rng.choice([None, None, rng.randrange(1, 6) + 0.75])
                delays[seq] = (delay, refused)
                appends.append(
                    _ModelAppend(
                        seq,
                        None if delay is None else now + delay,
                        None if timeout is None else now + timeout,
                        refused,
                    )
                )
                store_calls_expected.append((seq, now))
                if delay is not None and not refused:
                    written.append(seq)
                stream.append(
                    seq.to_bytes(2, "big") + bytes(rng.randrange(30)),
                    rpc_timeout=None if timeout is None else timedelta(seconds=timeout),
                )
            await asyncio.sleep(tick)
        advance(loop.time())
        # Let all scheduled responses and timeouts run before cancelling the
        # last flush. Only hung appends should remain.
        start_flush()
        await asyncio.sleep(100)
        advance(loop.time())
        cancel_flush(-1)
        assert [await task for task in flush_tasks] == [f.answer for f in flushes]
        assert store_calls == store_calls_expected
        assert cancels == cancels_expected
        page = await store.read_records(
            proto.ReadRecordsRequest(stream_id="s"),
            context=temporalio.streams.StreamStoreCallContext(),
        )
        bodies = [record.body.data[:2] for record in page.records]
        assert bodies == [seq.to_bytes(2, "big") for seq in written]

    for seed in range(60):
        with failure_note(f"seed {seed}"):
            run_with_virtual_clock(script(random.Random(seed)))


async def test_a_refusal_of_one_activity_never_fails_the_flush_of_another() -> None:
    store = FaultStore()
    fenced = temporalio.streams.StreamError(
        "fenced",
        reason=temporalio.api.enums.v1.StreamErrorReason.STREAM_ERROR_REASON_FENCED,
    )
    store.faults["append_records"].append(raises(fenced))
    client = temporalio.client.Client(
        Mock(spec=temporalio.service.ServiceClient),
        stream_config=temporalio.streams.StreamConfig([store]),
    )
    stream = await client.create_stream(id="s", body_type=int)
    refused, written = (temporalio.testing.ActivityEnvironment() for _ in range(2))
    refused.info = dataclasses.replace(refused.info, activity_id="refused")
    written.info = dataclasses.replace(written.info, activity_id="written")
    refused.run(stream.append, 1)
    written.run(stream.append, 2)
    flushed = await written.run(stream.flush)
    with pytest.raises(temporalio.streams.StreamError) as raised:
        await refused.run(stream.flush)
    assert raised.value is fenced
    records = await written_records(stream)
    assert [record.body for record in records] == [2]
    assert flushed.last_offset == records[-1].offset


async def test_a_client_append_writes_the_records_as_they_were_at_the_call() -> None:
    client = temporalio.client.Client(
        Mock(spec=temporalio.service.ServiceClient),
        stream_config=temporalio.streams.StreamConfig([FaultStore()]),
    )
    stream = await client.create_stream(id="s", body_type=dict)
    body = {"n": 1}
    stream.append(body)
    body["n"] = 2
    await stream.flush()
    assert [record.body for record in await written_records(stream)] == [{"n": 1}]


@pytest.mark.parametrize("old_loop", ["flushed", "ended", "closed"])
def test_client_appends_go_on_in_a_new_event_loop_and_report_what_the_old_one_left(
    old_loop: str,
) -> None:
    store, writing = FaultStore(), Hold()
    client = temporalio.client.Client(
        Mock(spec=temporalio.service.ServiceClient),
        stream_config=temporalio.streams.StreamConfig([store]),
    )

    async def first() -> None:
        stream = await client.create_stream(id="s", body_type=int)
        if old_loop == "flushed":
            await _append_and_flush(stream, 1)
            return
        started = asyncio.Event()

        async def unanswered(_call: Callable[[], Awaitable[Any]]) -> Any:
            started.set()
            # Nothing else holds this future, so the closed loop's tasks are garbage.
            await asyncio.get_running_loop().create_future()

        store.faults["append_records"].append(
            unanswered if old_loop == "closed" else writing
        )
        stream.append(1)
        await (started if old_loop == "closed" else writing.started).wait()

    async def second() -> list[Any]:
        stream = client.get_stream(
            temporalio.nexus.system.stream_service.StreamRef[int](id="s")
        )
        stream.append(2)
        # The old Store call's coroutine ends here, after the new loop took over.
        gc.collect()
        if old_loop != "flushed":
            with pytest.raises(RuntimeError, match="stopped before the Store answered"):
                await stream.flush()
            stream.append(3)
        await stream.flush()
        return [record.body for record in await written_records(stream)]

    if old_loop == "closed":
        # A loop closed without cancelling its tasks leaves the write in flight.
        loop = asyncio.new_event_loop()
        loop.set_exception_handler(lambda _loop, _context: None)
        loop.run_until_complete(first())
        loop.close()
    else:
        # `asyncio.run` cancels outstanding writes on shutdown.
        asyncio.run(first())
    assert asyncio.run(asyncio.wait_for(second(), 5)) == (
        [1, 2] if old_loop == "flushed" else [2, 3]
    )


@pytest.mark.parametrize("writing", [False, True])
async def test_client_appends_go_on_after_their_task_is_cancelled(
    writing: bool,
) -> None:
    store, held = FaultStore(), Hold()
    store.faults["append_records"].append(held)
    client = temporalio.client.Client(
        Mock(spec=temporalio.service.ServiceClient),
        stream_config=temporalio.streams.StreamConfig([store]),
    )
    stream = await client.create_stream(id="s", body_type=int)
    stream.append(1)
    [line] = cast(Any, client._impl)._stream_appends._lines.values()
    if writing:
        flushing = asyncio.create_task(stream.flush())
        await held.started.wait()
        [call] = line._calls
        call.task.cancel()
    else:
        # The task stops before its first step, so only the flush finds it stopped.
        line._starter.cancel()
        flushing = asyncio.create_task(stream.flush())
        held.release()
    with pytest.raises(RuntimeError, match="stopped before the Store answered"):
        await asyncio.wait_for(flushing, 5)
    await _append_and_flush(stream, 2)
    assert [record.body for record in await written_records(stream)] == [2]


async def test_a_store_that_cancels_its_own_append_fails_the_next_flush() -> None:
    store = FaultStore()
    store.faults["append_records"].append(raises(asyncio.CancelledError()))
    client = temporalio.client.Client(
        Mock(spec=temporalio.service.ServiceClient),
        stream_config=temporalio.streams.StreamConfig([store]),
    )
    stream = await client.create_stream(id="s", body_type=int)
    stream.append(1)
    with pytest.raises(temporalio.streams.StreamError) as raised:
        await asyncio.wait_for(stream.flush(), 5)
    assert raised.value.reason == _UNAVAILABLE
    await _append_and_flush(stream, 2)
    assert [record.body for record in await written_records(stream)] == [2]

    # After the caller caught a cancel, a cancel by the Store itself is still an outage.
    task = asyncio.current_task()
    assert task
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.sleep(0)
    store.faults["describe_stream"].append(raises(asyncio.CancelledError()))
    with pytest.raises(temporalio.streams.StreamError) as raised:
        await stream.describe()
    assert raised.value.reason == _UNAVAILABLE
    task.uncancel()


async def test_a_client_append_runs_the_codec_and_the_store_in_the_context_of_its_caller() -> (
    None
):
    caller = contextvars.ContextVar[str]("caller")
    seen: list[str] = []
    encoded: list[str] = []

    class Codec(temporalio.converter.PayloadCodec):
        async def encode(
            self, payloads: Sequence[temporalio.api.common.v1.Payload]
        ) -> list[temporalio.api.common.v1.Payload]:
            encoded.append(caller.get())
            return list(payloads)

        async def decode(
            self, payloads: Sequence[temporalio.api.common.v1.Payload]
        ) -> list[temporalio.api.common.v1.Payload]:
            return list(payloads)

    async def record(call: Callable[[], Awaitable[Any]]) -> Any:
        seen.append(caller.get())
        return await call()

    store = FaultStore()
    store.faults["append_records"].extend([record, record])
    client = temporalio.client.Client(
        Mock(spec=temporalio.service.ServiceClient),
        data_converter=dataclasses.replace(
            temporalio.converter.DataConverter.default, payload_codec=Codec()
        ),
        stream_config=temporalio.streams.StreamConfig([store]),
    )
    await client.create_stream(id="s", body_type=str)

    async def append(name: str) -> None:
        caller.set(name)
        stream = client.get_stream(
            temporalio.nexus.system.stream_service.StreamRef[str](id="s")
        )
        await _append_and_flush(stream, name)

    await asyncio.gather(append("A"), append("B"))
    assert encoded == ["A", "B"]
    assert seen == ["A", "B"]


async def test_a_client_flush_cancelled_after_its_answer_leaves_the_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    line = temporalio.client._stream_store._Line()
    fenced = temporalio.streams.StreamError(
        "fenced",
        reason=temporalio.api.enums.v1.StreamErrorReason.STREAM_ERROR_REASON_FENCED,
    )

    async def encode() -> proto.AppendRecordsRequest:
        return proto.AppendRecordsRequest()

    async def refused() -> proto.AppendRecordsResponse:
        raise fenced

    async def written() -> proto.AppendRecordsResponse:
        return proto.AppendRecordsResponse()

    timed_out = temporalio.streams.StreamError("timed out", reason=_UNAVAILABLE)
    first, later, waiting = Hold(), Hold(), asyncio.Event()
    line.append(encode, lambda _append: first(refused), None, timed_out)
    flushing = asyncio.create_task(line.flush())
    answer = line._answer_before

    def answer_then_cancel(seq: int) -> None:
        answer(seq)
        waiting.set()
        # The caller is cancelled after the answer, before it runs again.
        if not line._flushes:
            flushing.cancel()

    monkeypatch.setattr(line, "_answer_before", answer_then_cancel)
    await waiting.wait()
    line.append(encode, lambda _append: later(written), None, timed_out)
    await later.started.wait()
    first.release()
    with pytest.raises(asyncio.CancelledError):
        await flushing
    monkeypatch.undo()
    later.release()
    with pytest.raises(temporalio.streams.StreamError) as raised:
        await line.flush()
    assert raised.value is fenced
    # Cancelling a completed flush doesn't cancel the append after it.
    assert not later.cancelled.is_set()


async def test_a_refusal_that_races_the_cancel_of_a_client_flush_reaches_the_next() -> (
    None
):
    line = temporalio.client._stream_store._Line()
    fenced = temporalio.streams.StreamError(
        "fenced",
        reason=temporalio.api.enums.v1.StreamErrorReason.STREAM_ERROR_REASON_FENCED,
    )
    timed_out = temporalio.streams.StreamError("timed out", reason=_UNAVAILABLE)
    answer = asyncio.get_running_loop().create_future()
    writing = asyncio.Event()

    async def encode() -> proto.AppendRecordsRequest:
        return proto.AppendRecordsRequest()

    async def write(_append: proto.AppendRecordsRequest) -> proto.AppendRecordsResponse:
        writing.set()
        return await answer

    line.append(encode, write, None, timed_out)
    flushing = asyncio.create_task(line.flush())
    await writing.wait()
    # The refusal reaches the append after the cancel, but before the flush resumes.
    answer.set_exception(fenced)
    flushing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await flushing
    with pytest.raises(temporalio.streams.StreamError) as raised:
        await line.flush()
    assert raised.value is fenced


def test_the_timeout_of_a_dropped_append_leaves_a_later_append() -> None:
    async def script() -> None:
        async def slow_to_stop(_call: Callable[[], Awaitable[Any]]) -> Any:
            # The Store takes 1.5 s to stop, as one that waits for an aborted RPC would.
            try:
                await asyncio.get_running_loop().create_future()
            except asyncio.CancelledError:
                await asyncio.sleep(1.5)
                raise

        later = Hold()
        store = FaultStore()
        store.faults["append_records"].extend([slow_to_stop, later])
        client = temporalio.client.Client(
            Mock(spec=temporalio.service.ServiceClient),
            stream_config=temporalio.streams.StreamConfig([store]),
        )
        stream = await client.create_stream(id="s", body_type=int)
        stream.append(1, rpc_timeout=timedelta(seconds=2))
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(1):
                await stream.flush()
        with pytest.raises(temporalio.streams.StreamError, match="was cancelled"):
            await stream.flush()
        stream.append(2)
        await later.started.wait()
        # The `rpc_timeout` of append 1 runs out at 2 s, while append 2 is pending.
        await asyncio.sleep(2)
        later.release()
        await stream.flush()
        assert [record.body for record in await written_records(stream)] == [2]

    run_with_virtual_clock(script())


def test_a_client_append_dropped_before_or_during_its_codec_skips_the_store() -> None:
    async def script() -> None:
        encoded: list[bytes] = []
        in_codec, gate = asyncio.Event(), asyncio.Event()

        class GateCodec(temporalio.converter.PayloadCodec):
            async def encode(
                self, payloads: Sequence[temporalio.api.common.v1.Payload]
            ) -> list[temporalio.api.common.v1.Payload]:
                encoded.extend(payload.data for payload in payloads)
                if len(encoded) == 2:
                    in_codec.set()
                    await gate.wait()
                return list(payloads)

            async def decode(
                self, payloads: Sequence[temporalio.api.common.v1.Payload]
            ) -> list[temporalio.api.common.v1.Payload]:
                return list(payloads)

        store = FaultStore()
        store.faults["append_records"].append(Hold())
        client = temporalio.client.Client(
            Mock(spec=temporalio.service.ServiceClient),
            data_converter=dataclasses.replace(
                temporalio.converter.DataConverter.default, payload_codec=GateCodec()
            ),
            stream_config=temporalio.streams.StreamConfig([store]),
        )
        stream = await client.create_stream(id="s", body_type=int)
        # The Store holds append 1, the codec holds append 2, and append 3 waits for
        # the codec. The cancelled flush drops all three.
        for body in [1, 2, 3]:
            stream.append(body)
        await in_codec.wait()
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(1):
                await stream.flush()
        with pytest.raises(temporalio.streams.StreamError, match="was cancelled"):
            await stream.flush()
        async with asyncio.timeout(1):
            await _append_and_flush(stream, 4)
        assert encoded == [b"1", b"2", b"4"]
        appends = [
            r for r in store.requests if isinstance(r, proto.AppendRecordsRequest)
        ]
        assert [r.records[0].body.data for r in appends] == [b"1", b"4"]

    run_with_virtual_clock(script())


@pytest.mark.skipif(not hasattr(asyncio, "eager_task_factory"), reason="Python 3.12+")
async def test_eager_start_keeps_the_pending_store_call() -> None:
    store, held = FaultStore(), Hold()
    store.faults["append_records"].append(held)
    client = temporalio.client.Client(
        Mock(spec=temporalio.service.ServiceClient),
        stream_config=temporalio.streams.StreamConfig([store]),
    )
    stream = await client.create_stream(id="s", body_type=int)
    loop = asyncio.get_running_loop()
    factory = loop.get_task_factory()
    try:
        loop.set_task_factory(getattr(asyncio, "eager_task_factory"))
        stream.append(1)
        await held.started.wait()
        held.release()
        await stream.flush()
        await _append_and_flush(stream, 2)
    finally:
        loop.set_task_factory(factory)
    assert [record.body for record in await written_records(stream)] == [1, 2]


async def test_a_client_drops_only_idle_append_lines() -> None:
    limit = temporalio.client._stream_store._MAX_LINES
    fenced = temporalio.streams.StreamError(
        "fenced",
        reason=temporalio.api.enums.v1.StreamErrorReason.STREAM_ERROR_REASON_FENCED,
    )
    store, held = FaultStore(), Hold()
    store.faults["append_records"].extend([held, raises(fenced)])
    client = temporalio.client.Client(
        Mock(spec=temporalio.service.ServiceClient),
        stream_config=temporalio.streams.StreamConfig([store]),
    )
    stream = await client.create_stream(id="s", body_type=int)
    pending, refused = _client_producer("pending"), _client_producer("refused")
    stream.append(0, producer=pending)
    stream.append(0, producer=refused)
    # Each Activity attempt is a new Producer, so a Worker keeps making new lines.
    producers = [_client_producer(f"p{i}") for i in range(limit)]
    offsets = []
    for producer in producers:
        stream.append(1, producer=producer)
        offsets.append((await stream.flush(producer=producer)).last_offset)
    lines = cast(Any, client._impl)._stream_appends._lines
    assert len(lines) == limit
    # The client dropped the oldest idle line, and kept the newest one.
    assert (await stream.flush(producer=producers[0])).last_offset is None
    assert (await stream.flush(producer=producers[-1])).last_offset == offsets[-1]
    with pytest.raises(temporalio.streams.StreamError) as raised:
        await stream.flush(producer=refused)
    assert raised.value is fenced
    held.release()
    assert (await stream.flush(producer=pending)).last_offset

    # A line isn't idle while its append is pending, or after a refusal that no flush
    # raised. With no idle line, the client refuses an append of another Producer.
    store.faults["append_records"].extend([raises(fenced)] * limit)
    for producer in producers:
        stream.append(2, producer=producer)
    new = _client_producer("new")
    with pytest.raises(RuntimeError, match=f"at most {limit} append lines"):
        stream.append(3, producer=new)
    while any(line._calls for line in lines.values()):
        await asyncio.sleep(0)
    with pytest.raises(RuntimeError, match=f"at most {limit} append lines"):
        stream.append(3, producer=new)
    assert (await stream.flush(producer=new)).last_offset is None
    with pytest.raises(temporalio.streams.StreamError) as raised:
        await stream.flush(producer=producers[0])
    assert raised.value is fenced
    # The flush raised the refusal, so its line can go.
    stream.append(3, producer=new)
    assert (await stream.flush(producer=new)).last_offset
    assert len(lines) == limit


async def test_a_cancelled_flush_keeps_its_refusal_at_the_append_line_limit() -> None:
    store, refused = FaultStore(), asyncio.Event()
    client = temporalio.client.Client(
        Mock(spec=temporalio.service.ServiceClient),
        stream_config=temporalio.streams.StreamConfig([store]),
    )
    stream = client.get_stream(
        temporalio.nexus.system.stream_service.StreamRef[int](id="missing")
    )
    limit = temporalio.client._stream_store._MAX_LINES

    async def refuse(call: Callable[[], Awaitable[Any]]) -> Any:
        try:
            return await call()
        finally:
            refused.set()

    store.faults["append_records"].append(refuse)
    stream.append(1)
    flushing = asyncio.create_task(stream.flush())
    for i in range(1, limit):
        stream.append(1, producer=_client_producer(f"p{i}"))

    # The flush has its failure, but the caller is cancelled before it receives it.
    await refused.wait()
    flushing.cancel()
    with pytest.raises(RuntimeError, match=f"at most {limit} append lines"):
        stream.append(1, producer=_client_producer("new"))
    with pytest.raises(asyncio.CancelledError):
        await flushing
    with pytest.raises(temporalio.streams.StreamError, match="doesn't exist"):
        await stream.flush()


def test_client_appends_to_a_stream_refuse_a_second_open_event_loop() -> None:
    store, writing = FaultStore(), Hold()
    store.faults["append_records"].append(writing)
    client = temporalio.client.Client(
        Mock(spec=temporalio.service.ServiceClient),
        stream_config=temporalio.streams.StreamConfig([store]),
    )
    ref = temporalio.nexus.system.stream_service.StreamRef[int](id="s")

    async def held() -> None:
        stream = await client.create_stream(id="s", body_type=int)
        stream.append(1)
        await writing.started.wait()

    async def append() -> None:
        client.get_stream(ref).append(2)

    async def flushed() -> list[Any]:
        writing.release()
        stream = client.get_stream(ref)
        await stream.flush()
        return [record.body for record in await written_records(stream)]

    other = asyncio.new_event_loop()
    try:
        other.run_until_complete(held())
        with pytest.raises(RuntimeError, match="still run on another event loop"):
            asyncio.run(append())
        assert other.run_until_complete(flushed()) == [1]
    finally:
        other.close()


async def test_a_store_gets_the_rpc_metadata_of_each_call() -> None:
    store = FaultStore()
    service_client = Mock(spec=temporalio.service.ServiceClient)
    service_client.config = Mock(rpc_metadata={"authorization": "for the server"})
    client = temporalio.client.Client(
        service_client, stream_config=temporalio.streams.StreamConfig([store])
    )
    # The client's own metadata holds headers for the server, so no Store gets it.
    assert client.rpc_metadata == {"authorization": "for the server"}
    stream = await client.create_stream(
        id="s", body_type=int, rpc_metadata={"call": "create"}
    )
    stream.append(1, rpc_metadata={"call": "append"})
    await stream.flush()
    await anext(stream.read(rpc_metadata={"call": b"read"}))
    await stream.describe(rpc_metadata={"call": "describe"})
    await _append_and_flush(stream, 2)
    assert [context.rpc_metadata for context in store.contexts] == [
        {"call": "create"},
        {"call": "append"},
        {"call": b"read"},
        {"call": "describe"},
        {},
    ]


@dataclasses.dataclass
class _Order:
    item: str


async def test_a_client_read_returns_bodies_of_the_body_type() -> None:
    client = temporalio.client.Client(
        Mock(spec=temporalio.service.ServiceClient),
        stream_config=temporalio.streams.StreamConfig([FaultStore()]),
    )
    stream = await client.create_stream(id="s", body_type=_Order)
    order = _Order("book")
    await _append_and_flush(stream, order)
    assert (await anext(stream.read())).body == order


async def test_a_client_read_keeps_the_store_of_its_first_page() -> None:
    choices: list[str] = []

    def selector(_: temporalio.streams.StreamSelectContext) -> FaultStore:
        # An empty list raises, like a selector that can't find a Store for the Stream.
        return stores[choices.pop(0)]

    stores = {"a": FaultStore("a"), "b": FaultStore("b")}
    client = temporalio.client.Client(
        Mock(spec=temporalio.service.ServiceClient),
        stream_config=temporalio.streams.StreamConfig(
            list(stores.values()), store_selector=selector
        ),
    )
    for store, bodies in (("a", (1, 2)), ("b", (101, 102))):
        created = await client.create_stream(id="s", store=store, body_type=int)
        await _append_and_flush(created, *bodies)
    ref = temporalio.nexus.system.stream_service.StreamRef[int](id="s")
    records = client.get_stream(ref).read(max_records=1)
    with pytest.raises(IndexError):
        await anext(records)
    choices.extend("ab")
    assert (await anext(records)).body == 1
    ref.id = "other"
    assert (await anext(records)).body == 2


async def test_a_stream_hook_can_return_without_calling_the_store() -> None:
    class Cached(temporalio.client.OutboundInterceptor):
        async def start_describe_stream(
            self,
            request: temporalio.nexus.system.stream_service.models.DescribeStreamRequest[
                Any
            ],
            *,
            rpc_metadata: Mapping[str, str | bytes] | None,
            rpc_timeout: timedelta | None,
        ) -> temporalio.nexus.system.stream_service.models.DescribeStreamResponse:
            return temporalio.nexus.system.stream_service.models.DescribeStreamResponse(
                last_offset=b"cached"
            )

    service_client = Mock(spec=temporalio.service.ServiceClient)
    client = temporalio.client.Client(
        service_client, interceptors=[_Interceptor(Cached)]
    )
    response = await client.get_stream(
        temporalio.nexus.system.stream_service.StreamRef[int](id="s")
    ).describe()
    assert response.last_offset == b"cached"
    assert not service_client.mock_calls


def test_the_client_gives_the_handle_of_a_ref_with_its_body_type() -> None:
    client = temporalio.client.Client(
        Mock(spec=temporalio.service.ServiceClient),
        stream_config=temporalio.streams.StreamConfig([FaultStore()]),
    )
    typed = client.get_stream(
        temporalio.nexus.system.stream_service.StreamRef[int](id="s", store="a"),
        created=True,
    )
    by_type = client.get_stream(
        temporalio.nexus.system.stream_service.StreamRef(id="s"), body_type=str
    )
    any_body = client.get_stream(
        temporalio.nexus.system.stream_service.StreamRef[object](id="s"),
        body_type=bytes,
    )
    assert_type(typed, temporalio.nexus.system.stream_service.client.Stream[int])
    assert_type(by_type, temporalio.nexus.system.stream_service.client.Stream[str])
    assert_type(any_body, temporalio.nexus.system.stream_service.client.Stream[bytes])
    assert typed.stream_ref == temporalio.nexus.system.stream_service.StreamRef(
        id="s", store="a"
    )
    for stream, body_type, created in (
        (typed, int, True),
        (by_type, str, None),
        (any_body, bytes, None),
    ):
        assert get_args(getattr(stream, "__orig_class__")) == (body_type,)
        assert get_args(getattr(stream.stream_ref, "__orig_class__")) == (body_type,)
        assert stream.created is created
    # The overloads refuse this call statically, so the ref is typed `Any` here.
    mismatched: Any = temporalio.nexus.system.stream_service.StreamRef[int](id="s")
    with pytest.raises(TypeError, match="must match the typed ref"):
        client.get_stream(mismatched, body_type=str)


async def test_a_created_stream_keeps_its_selected_store() -> None:
    a, b = FaultStore("a"), FaultStore("b")
    selected = a
    client = temporalio.client.Client(
        Mock(spec=temporalio.service.ServiceClient),
        stream_config=temporalio.streams.StreamConfig(
            [a, b], store_selector=lambda _: selected
        ),
    )
    stream = await client.create_stream(id="s", body_type=int)
    selected = b
    await _append_and_flush(stream, 1)
    await stream.describe()
    assert stream.stream_ref.store == "a"
    assert [type(request) for request in a.requests] == [
        proto.CreateStreamRequest,
        proto.AppendRecordsRequest,
        proto.DescribeStreamRequest,
    ]
    assert not b.calls


async def test_each_store_failure_becomes_a_stream_error_with_its_reason() -> None:
    store = FaultStore()
    client = temporalio.client.Client(
        Mock(spec=temporalio.service.ServiceClient),
        stream_config=temporalio.streams.StreamConfig([store]),
    )
    stream = client.get_stream(
        temporalio.nexus.system.stream_service.StreamRef[int](id="s")
    )
    calls: dict[str, tuple[str, str, Callable[[], Awaitable[Any]]]] = {
        "create_stream": (
            "CreateStream",
            "CreateStreamResponse",
            lambda: client.create_stream(id="s"),
        ),
        "append_records": (
            "AppendRecords",
            "AppendRecordsResponse",
            lambda: _append_and_flush(stream, 1),
        ),
        "read_records": (
            "ReadRecords",
            "ReadRecordsResponse",
            lambda: anext(stream.read()),
        ),
        "describe_stream": (
            "DescribeStream",
            "DescribeStreamResponse",
            stream.describe,
        ),
    }
    not_found = temporalio.streams.StreamError(
        "no Stream",
        reason=temporalio.api.enums.v1.StreamErrorReason.STREAM_ERROR_REASON_NOT_FOUND,
    )

    async def fails(_call: Callable[[], Awaitable[Any]]) -> Any:
        raise RuntimeError("the Store is down")

    async def raises_stream_error(_call: Callable[[], Awaitable[Any]]) -> Any:
        raise not_found

    def fails_on_call(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("the Store is down")

    for method, (operation, response, call) in calls.items():
        with failure_note(method):
            # A response of the wrong type is a Store bug, which a retry can't fix.
            store.faults[method].append(answers(sdk.StreamRef(id="s")))
            with pytest.raises(temporalio.streams.StreamError) as raised:
                await call()
            assert raised.value.reason == _CORRUPT
            assert raised.value.message == (
                f"The Stream Store 'memory' answered the {operation} call with "
                f"StreamRef, not with {response}"
            )
            store.faults[method].append(fails)
            with pytest.raises(temporalio.streams.StreamError) as raised:
                await call()
            assert raised.value.reason == _UNAVAILABLE
            assert raised.value.message == (
                f"The Stream Store 'memory' failed the {operation} call with "
                "RuntimeError: the Store is down"
            )
            assert isinstance(raised.value.__cause__, RuntimeError)
            store.faults[method].append(raises_stream_error)
            with pytest.raises(temporalio.streams.StreamError) as raised:
                await call()
            assert raised.value is not_found
            # A Store method that fails before it returns an awaitable gets the
            # same reason as one that fails when awaited.
            with patch.object(store, method, fails_on_call):
                with pytest.raises(temporalio.streams.StreamError) as raised:
                    await call()
            assert raised.value.reason == _UNAVAILABLE
            assert raised.value.message == (
                f"The Stream Store 'memory' failed the {operation} call with "
                "RuntimeError: the Store is down"
            )
    assert not any(store.faults.values())


async def test_a_store_answer_that_breaks_the_contract_is_corrupt() -> None:
    store = FaultStore()
    client = temporalio.client.Client(
        Mock(spec=temporalio.service.ServiceClient),
        stream_config=temporalio.streams.StreamConfig([store]),
    )
    policies = temporalio.nexus.system.stream_service.StreamIdConflictPolicy
    existing = answers(proto.CreateStreamResponse(created=False))
    # Only the use-existing policy lets a Store answer with an existing Stream.
    for policy in (None, policies.StreamIdConflictPolicyFail):
        with failure_note(f"policy {policy}"):
            store.faults["create_stream"].append(existing)
            with pytest.raises(temporalio.streams.StreamError) as raised:
                await client.create_stream(id="s", id_conflict_policy=policy)
            assert raised.value.reason == _CORRUPT
            assert raised.value.message == (
                "The Store returned an existing Stream without the UseExisting policy"
            )
    store.faults["create_stream"].append(existing)
    stream = await client.create_stream(
        id="s", id_conflict_policy=policies.StreamIdConflictPolicyUseExisting
    )

    # An offset has 1024 bytes at most.
    longest = bytes(temporalio.client._stream_store._MAX_OFFSET_BYTES)
    described = store.faults["describe_stream"]
    described.append(answers(proto.DescribeStreamResponse(last_offset=longest)))
    assert (await stream.describe()).last_offset == longest
    described.append(answers(proto.DescribeStreamResponse(last_offset=longest + b"0")))
    with pytest.raises(temporalio.streams.StreamError) as raised:
        await stream.describe()
    assert raised.value.reason == _CORRUPT
    assert raised.value.message == (
        "The last offset from the Store has 1025 bytes, more than 1024"
    )
    store.faults["append_records"].append(
        answers(proto.AppendRecordsResponse(last_offset=longest + b"0"))
    )
    with pytest.raises(temporalio.streams.StreamError) as raised:
        await _append_and_flush(stream, 1)
    assert raised.value.reason == _CORRUPT
    assert (await stream.flush()).last_offset is None

    def page(*offsets: bytes) -> Fault:
        body = temporalio.converter.PayloadConverter.default.to_payload(1)
        return answers(
            proto.ReadRecordsResponse(
                records=[
                    stream_api.StreamRecord(
                        body=body,
                        offset=o,
                        producer=_producer_proto(_client_producer("writer")),
                    )
                    for o in offsets
                ]
            )
        )

    records = stream.read(after_offset=b"1")
    for at, before, offsets in (
        (0, "the after_offset of the read", [b"1", b"2"]),
        (1, "the one before it", [b"2", b"2"]),
        (2, "the one before it", [b"2", b"4", b"3"]),
    ):
        with failure_note(f"offsets {offsets}"):
            store.faults["read_records"].append(page(*offsets))
            with pytest.raises(temporalio.streams.StreamError) as raised:
                await anext(records)
            assert raised.value.reason == _CORRUPT
            assert raised.value.message == (
                f"The Store returned Record {at} of a page with an offset that is not "
                f"higher than {before}"
            )
    body = temporalio.converter.PayloadConverter.default.to_payload(1)
    producer = _producer_proto(_client_producer("writer"))
    first = stream_api.StreamRecord(offset=b"2", body=body, producer=producer)
    for bad in (
        stream_api.StreamRecord(offset=b"3" * 1025, body=body, producer=producer),
        stream_api.StreamRecord(offset=b"3", producer=producer),
        stream_api.StreamRecord(offset=b"3", body=body),
    ):
        store.faults["read_records"].append(
            answers(proto.ReadRecordsResponse(records=[first, bad]))
        )
        with pytest.raises(temporalio.streams.StreamError) as raised:
            await anext(records)
        assert raised.value.reason == _CORRUPT
    # A refused page leaves no Records in the iterator and doesn't move its offset.
    store.faults["read_records"].append(page(b"2", b"3"))
    assert [(await anext(records)).offset for _ in range(2)] == [b"2", b"3"]
    assert not any(store.faults.values())


async def test_a_bad_client_request_does_not_reach_the_store() -> None:
    store = FaultStore()
    client = temporalio.client.Client(
        Mock(spec=temporalio.service.ServiceClient),
        stream_config=temporalio.streams.StreamConfig([store]),
    )
    ref = temporalio.nexus.system.stream_service.StreamRef[int]
    no_id = client.get_stream(ref(id=""))
    records = no_id.read()
    calls: list[Callable[[], Awaitable[Any]]] = [
        lambda: client.create_stream(id=""),
        lambda: _append_and_flush(no_id, 1),
        lambda: anext(records),
        no_id.describe,
        lambda: _append_and_flush(client.get_stream(ref(id="s"))),
    ]
    for call in calls:
        with pytest.raises(temporalio.streams.StreamError) as raised:
            await call()
        assert raised.value.reason == _INVALID_ARGUMENT
    assert not store.calls


async def test_the_client_codec_gets_each_record_body_alone_before_the_limits() -> None:
    store, codec = FaultStore(), ContextCodec()
    converter = dataclasses.replace(
        temporalio.converter.DataConverter.default, payload_codec=codec
    )
    client = temporalio.client.Client(
        Mock(spec=temporalio.service.ServiceClient),
        data_converter=converter,
        stream_config=temporalio.streams.StreamConfig([store]),
    )
    stream = await client.create_stream(id="s", body_type=int)
    await _append_and_flush(stream, 1, 2)
    _, append = store.requests
    to_payload = converter.payload_converter.to_payload
    assert [record.body for record in append.records] == [
        wrapped(to_payload(1)),
        wrapped(to_payload(2)),
    ]
    assert [record.body for record in await written_records(stream)] == [1, 2]
    assert codec.calls == [("encode", None, 1)] * 2 + [("decode", None, 1)] * 2

    # The limits count each Record as the Store gets it, which is after the codec.
    def stored(body: temporalio.api.common.v1.Payload) -> int:
        return stream_api.StreamRecord(producer=append.producer, body=body).ByteSize()

    encoded = stored(append.records[0].body)
    assert stored(to_payload(1)) < encoded
    tight = temporalio.client.Client(
        Mock(spec=temporalio.service.ServiceClient),
        data_converter=converter,
        stream_config=temporalio.streams.StreamConfig(
            [store], max_record_bytes=encoded - 1
        ),
    )
    with pytest.raises(temporalio.streams.StreamError) as raised:
        await _append_and_flush(tight.get_stream(stream.stream_ref), 1)
    assert raised.value.message == (
        f"Record 0 of the batch has {encoded} bytes, more than {encoded - 1}"
    )


_PRODUCER_KINDS: dict[str, dict[str, Any]] = {
    "workflow": {
        "namespace": "n",
        "workflow_id": "w",
        "run_id": "r",
        "attempt": {"started_event_id": 3, "attempt": 1},
    },
    "local_activity": {
        "namespace": "n",
        "workflow_id": "w",
        "run_id": "r",
        "activity_id": "a",
        "attempt": {"task": {"started_event_id": 3, "attempt": 1}, "attempt": 1},
    },
    "workflow_activity": {
        "namespace": "n",
        "workflow_id": "w",
        "run_id": "r",
        "activity_id": "a",
        "attempt": {"attempt_scheduled_time": {"seconds": 1}, "attempt": 1},
    },
    "standalone_activity": {
        "namespace": "n",
        "activity_id": "a",
        "run_id": "r",
        "attempt": {"attempt_scheduled_time": {"seconds": 1}, "attempt": 1},
    },
    "client": {"namespace": "n", "id": "c"},
}
"""The fields of a Producer of each kind that a Store takes."""


def _producer_of(kind: str, **fields: Any) -> temporalio.api.stream.v1.Producer:
    arguments: dict[str, Any] = {kind: {**_PRODUCER_KINDS[kind], **fields}}
    return temporalio.api.stream.v1.Producer(**arguments)


def test_the_checks_refuse_a_bad_store_request() -> None:
    limits = _StreamLimits(1536 * 1024, 4 * 1024 * 1024, 2)
    invalid, too_large = (
        _INVALID_ARGUMENT,
        temporalio.api.enums.v1.StreamErrorReason.STREAM_ERROR_REASON_TOO_LARGE,
    )
    body = temporalio.api.common.v1.Payload(data=b"x")
    client = _producer_of("client")
    checks = temporalio.client._stream_store

    # Each helper returns the check of one Store request.
    def create(**fields: Any) -> Callable[[], None]:
        fields = {"stream_id": "s", **fields}
        return functools.partial(
            checks._check_create, proto.CreateStreamRequest(**fields)
        )

    def append(
        producer: temporalio.api.stream.v1.Producer | None = client, **fields: Any
    ) -> Callable[[], None]:
        fields = {
            "stream_id": "s",
            "records": [temporalio.api.stream.v1.AppendRecord(body=body)] * 2,
            **fields,
        }
        request = proto.AppendRecordsRequest(producer=producer, **fields)
        return functools.partial(checks._check_append, request, limits)

    def read(**fields: Any) -> Callable[[], None]:
        fields = {"stream_id": "s", **fields}
        return functools.partial(checks._check_read, proto.ReadRecordsRequest(**fields))

    def describe(stream_id: str) -> Callable[[], None]:
        return functools.partial(checks._check_stream_id, stream_id)

    activity = {"attempt_scheduled_time": {"seconds": 1}, "attempt": 1}
    task = {"started_event_id": 3, "attempt": 1}
    no_id = "The Stream id is empty"
    # Each of the 2049 characters has two bytes in UTF-8.
    long_id = "é" * 2049
    long_id_message = "The Stream id has 4098 bytes, more than 4096"
    cases: list[
        tuple[
            Callable[[], None],
            temporalio.api.enums.v1.StreamErrorReason.ValueType,
            str,
        ]
    ] = [
        (create(stream_id=""), invalid, no_id),
        (create(stream_id=long_id), invalid, long_id_message),
        (create(id_conflict_policy=99), invalid, "The conflict policy 99 is unknown"),
        (append(stream_id=""), invalid, no_id),
        (append(None), invalid, "The request has no Producer"),
        (
            append(temporalio.api.stream.v1.Producer()),
            invalid,
            "The Producer has no kind",
        ),
        (
            append(_producer_of("workflow", attempt=None)),
            invalid,
            "The Producer has no Workflow Task attempt",
        ),
        (
            append(_producer_of("workflow", workflow_task_id=-1)),
            invalid,
            "The Workflow Task id is -1, and it must be 0 or more",
        ),
        (
            append(_producer_of("workflow", attempt={"attempt": 1})),
            invalid,
            "The Workflow Task attempt has no started event id",
        ),
        (
            append(_producer_of("workflow", attempt={**task, "attempt": 0})),
            invalid,
            "The Workflow Task attempt number is 0, and it must be 1 or more",
        ),
        (
            append(
                _producer_of(
                    "workflow", attempt={**task, "started_time": {"seconds": -1}}
                )
            ),
            invalid,
            "The started time of the Workflow Task is before the Unix epoch",
        ),
        (
            append(
                _producer_of(
                    "workflow",
                    attempt={**task, "started_time": {"nanos": 1_000_000_000}},
                )
            ),
            invalid,
            "The started time of the Workflow Task has 1000000000 nanos, and it must "
            "have 0 to 999999999",
        ),
        (
            append(_producer_of("local_activity", attempt=None)),
            invalid,
            "The Producer has no attempt",
        ),
        (
            append(_producer_of("local_activity", attempt={"attempt": 1})),
            invalid,
            "The Producer has no Workflow Task that dispatched it",
        ),
        (
            append(_producer_of("local_activity", attempt={"task": task})),
            invalid,
            "The Local Activity attempt number is 0, and it must be 1 or more",
        ),
        (
            append(_producer_of("workflow_activity", scheduled_event_id=-1)),
            invalid,
            "The scheduled event id is -1, and it must be 0 or more",
        ),
        (
            append(_producer_of("standalone_activity", attempt=None)),
            invalid,
            "The Producer has no attempt",
        ),
        (
            append(_producer_of("standalone_activity", attempt={"attempt": 1})),
            invalid,
            "The Producer has no attempt scheduled time",
        ),
        (
            append(
                _producer_of(
                    "workflow_activity",
                    attempt={**activity, "attempt_scheduled_time": {"seconds": -1}},
                )
            ),
            invalid,
            "The attempt scheduled time is before the Unix epoch",
        ),
        (
            append(
                _producer_of(
                    "standalone_activity",
                    attempt={**activity, "attempt_scheduled_time": {"nanos": -1}},
                )
            ),
            invalid,
            "The attempt scheduled time has -1 nanos, and it must have 0 to 999999999",
        ),
        (
            append(
                _producer_of("workflow_activity", attempt={**activity, "attempt": 0})
            ),
            invalid,
            "The Activity attempt number is 0, and it must be 1 or more",
        ),
        (
            append(_producer_of("workflow")),
            invalid,
            "The append of a Workflow Producer has the sequence 0, and it must be 1 or "
            "more",
        ),
        (
            append(sequence=1),
            invalid,
            "The append has the sequence 1, and only a Workflow Producer sets one",
        ),
        (append(records=[]), invalid, "The batch has no Record"),
        (
            append(
                records=[
                    temporalio.api.stream.v1.AppendRecord(body=body),
                    temporalio.api.stream.v1.AppendRecord(),
                ]
            ),
            invalid,
            "Record 1 of the batch has no body",
        ),
        (
            append(records=[temporalio.api.stream.v1.AppendRecord(body=body)] * 3),
            too_large,
            "The batch has 3 Records, more than 2",
        ),
        (read(stream_id=""), invalid, no_id),
        (read(stream_id=long_id), invalid, long_id_message),
        (
            read(after_offset=b"o" * 1025),
            invalid,
            "The after_offset of the read has 1025 bytes, more than 1024",
        ),
        (read(max_records=-1), invalid, "max_records must be 0 or more"),
        (read(max_bytes=-1), invalid, "max_bytes must be 0 or more"),
        (read(wait={"seconds": -1}), invalid, "wait must be 0 or more"),
        (read(wait={"nanos": -1}), invalid, "wait must be 0 or more"),
        (
            read(wait={"nanos": 1_000_000_000}),
            invalid,
            "wait exceeds the protobuf Duration range",
        ),
        (
            read(wait={"seconds": 315_576_000_001}),
            invalid,
            "wait exceeds the protobuf Duration range",
        ),
        (describe(""), invalid, no_id),
        (describe(long_id), invalid, long_id_message),
        # A request that breaks two rules fails with the rule that Core checks first.
        (create(stream_id="", id_conflict_policy=99), invalid, no_id),
        (
            append(temporalio.api.stream.v1.Producer(), stream_id=""),
            invalid,
            no_id,
        ),
        (append(None, records=[]), invalid, "The request has no Producer"),
        (
            append(_producer_of("workflow"), records=[]),
            invalid,
            "The append of a Workflow Producer has the sequence 0, and it must be 1 or "
            "more",
        ),
        (
            append(_producer_of("workflow", workflow_id="", run_id="")),
            invalid,
            "The Producer has no Workflow id",
        ),
        (
            append(_producer_of("workflow", workflow_task_id=-1, attempt=None)),
            invalid,
            "The Workflow Task id is -1, and it must be 0 or more",
        ),
        (
            append(_producer_of("workflow", attempt={"attempt": 0})),
            invalid,
            "The Workflow Task attempt has no started event id",
        ),
        (
            append(
                _producer_of(
                    "workflow",
                    attempt={**task, "started_time": {"seconds": -1, "nanos": -1}},
                )
            ),
            invalid,
            "The started time of the Workflow Task is before the Unix epoch",
        ),
        (
            append(
                _producer_of(
                    "workflow_activity",
                    attempt={"attempt_scheduled_time": {"seconds": -1}, "attempt": 0},
                )
            ),
            invalid,
            "The attempt scheduled time is before the Unix epoch",
        ),
        (
            append(records=[temporalio.api.stream.v1.AppendRecord()] * 3),
            invalid,
            "Record 0 of the batch has no body",
        ),
        (
            append(
                records=[
                    temporalio.api.stream.v1.AppendRecord(
                        body=temporalio.api.common.v1.Payload(data=b"x" * limits[0])
                    )
                ]
                * 3
            ),
            too_large,
            "The batch has 3 Records, more than 2",
        ),
        (
            read(after_offset=b"o" * 1025, max_records=-1),
            invalid,
            "The after_offset of the read has 1025 bytes, more than 1024",
        ),
        (
            read(max_records=-1, max_bytes=-1),
            invalid,
            "max_records must be 0 or more",
        ),
        (
            read(max_bytes=-1, wait={"seconds": -1}),
            invalid,
            "max_bytes must be 0 or more",
        ),
        (
            read(wait={"seconds": -1, "nanos": 1_000_000_000}),
            invalid,
            "wait must be 0 or more",
        ),
    ]
    # The words that an error uses for each text id of each kind of Producer.
    words = {
        "namespace": "namespace",
        "workflow_id": "Workflow id",
        "run_id": "run id",
        "activity_id": "Activity id",
        "id": "client id",
    }
    for kind, fields in _PRODUCER_KINDS.items():
        for name in fields.keys() & words.keys():
            missing = append(_producer_of(kind, **{name: ""}))
            cases.append((missing, invalid, f"The Producer has no {words[name]}"))
    for check, reason, message in cases:
        with failure_note(message):
            with pytest.raises(temporalio.streams.StreamError) as raised:
                check()
            assert (raised.value.reason, raised.value.message) == (reason, message)

    # The largest values that the checks take.
    longest_id = "é" * 2048
    largest_time = {"seconds": 0, "nanos": 999_999_999}
    taken = [
        create(stream_id=longest_id),
        *(
            append(_producer_of(kind), sequence=int(kind == "workflow"))
            for kind in _PRODUCER_KINDS
        ),
        append(
            _producer_of(
                "workflow",
                workflow_task_id=0,
                attempt={**task, "started_time": largest_time},
            ),
            sequence=1,
        ),
        append(
            _producer_of(
                "workflow_activity",
                scheduled_event_id=0,
                attempt={**activity, "attempt_scheduled_time": largest_time},
            )
        ),
        read(
            stream_id=longest_id,
            after_offset=b"o" * 1024,
            wait={"seconds": 315_576_000_000, "nanos": 999_999_999},
        ),
        describe(longest_id),
    ]
    for check in taken:
        check()


def test_the_producer_check_has_each_id_of_each_kind_in_proto_order() -> None:
    kinds = temporalio.api.stream.v1.Producer.DESCRIPTOR.oneofs_by_name["kind"].fields
    assert set(temporalio.client._stream_store._PRODUCER_IDS) == {
        kind.name for kind in kinds
    }
    for kind in kinds:
        assert kind.message_type
        fields = sorted(kind.message_type.fields, key=lambda field: field.number)
        ids = [field.name for field in fields if field.name != "attempt"]
        assert [
            name for name, _ in temporalio.client._stream_store._PRODUCER_IDS[kind.name]
        ] == ids, kind.name


def test_the_append_check_measures_each_record_in_its_stored_size() -> None:
    too_large = temporalio.api.enums.v1.StreamErrorReason.STREAM_ERROR_REASON_TOO_LARGE
    rng = random.Random(0)
    for case in range(200):
        kind = rng.choice(list(_PRODUCER_KINDS))
        # Ids of 200 bytes or more give the Producer a longer length prefix.
        ids = {
            name: "i" * rng.choice([1, 2, 200, 20_000])
            for name, value in _PRODUCER_KINDS[kind].items()
            if isinstance(value, str)
        }
        producer = _producer_of(kind, **ids)
        bodies = [
            temporalio.api.common.v1.Payload(
                metadata=rng.choice([{}, {"encoding": b"json/plain"}]),
                data=b"x" * rng.choice([0, 1, 127, 128, 300, 20_000]),
            )
            for _ in range(rng.randint(1, 3))
        ]
        request = proto.AppendRecordsRequest(
            stream_id="s",
            producer=producer,
            records=[
                temporalio.api.stream.v1.AppendRecord(body=body) for body in bodies
            ],
            sequence=int(kind == "workflow"),
        )
        sizes = [
            stream_api.StreamRecord(producer=producer, body=body).ByteSize()
            for body in bodies
        ]
        largest, total, count = max(sizes), sum(sizes), len(sizes)
        with failure_note(f"case {case}"):
            temporalio.client._stream_store._check_append(
                request, _StreamLimits(largest, total, count)
            )
            over_record = (
                _StreamLimits(largest - 1, total, count),
                f"Record {sizes.index(largest)} of the batch has {largest} bytes, "
                f"more than {largest - 1}",
            )
            over_batch = (
                _StreamLimits(largest, total - 1, count),
                f"The batch has {total} bytes, more than {total - 1}",
            )
            # The size of each Record comes before the size of the batch.
            over_both = (_StreamLimits(largest - 1, total - 1, count), over_record[1])
            for limits, message in (over_record, over_batch, over_both):
                with pytest.raises(temporalio.streams.StreamError) as raised:
                    temporalio.client._stream_store._check_append(request, limits)
                assert (raised.value.reason, raised.value.message) == (
                    too_large,
                    message,
                )


async def test_a_stream_error_keeps_its_reason_on_every_path() -> None:
    converter = temporalio.converter.DataConverter.default
    for number in [*temporalio.api.enums.v1.StreamErrorReason.values(), 99]:
        known = number in temporalio.api.enums.v1.StreamErrorReason.values()
        reason = temporalio.api.enums.v1.StreamErrorReason.ValueType(
            number if known else 0
        )
        token = (
            "stream_"
            + temporalio.api.enums.v1.StreamErrorReason.Name(reason)
            .removeprefix("STREAM_ERROR_REASON_")
            .lower()
        )
        message = f"The call failed with {number}"
        expected = (reason, token, message, reason != _UNAVAILABLE)

        # Convert the error as a failed Activity does, with the default converter.
        raised: temporalio.exceptions.ApplicationError = (
            temporalio.streams.StreamError(message, reason=reason)
            if known
            # A newer Worker can record a reason that this SDK doesn't know.
            else temporalio.exceptions.ApplicationError(
                message, type="stream_added_later", non_retryable=True
            )
        )
        failure = temporalio.api.failure.v1.Failure()
        converter.failure_converter.to_failure(
            raised, converter.payload_converter, failure
        )
        error = temporalio.worker._workflow_streams._stream_error_from_failure(failure)
        assert error is not None, number
        # A copied or pickled error keeps its reason, type, message and retry flag.
        for same in (error, copy.copy(error), pickle.loads(pickle.dumps(error))):
            assert (
                same.reason,
                same.type,
                same.message,
                same.non_retryable,
            ) == expected, number
    assert (
        temporalio.worker._workflow_streams._stream_error_from_failure(
            temporalio.api.failure.v1.Failure(message="other")
        )
        is None
    )


@pytest.mark.parametrize("remote_codec", [False, True])
def test_a_client_reader_that_retries_gets_each_record_once_in_order(
    remote_codec: bool,
) -> None:
    class Refused(Exception):
        pass

    class Converter(temporalio.converter.DefaultPayloadConverter):
        """Refuses to convert the next body while ``refuse`` is set."""

        refuse = False

        def from_payloads(
            self,
            payloads: Sequence[temporalio.api.common.v1.Payload],
            type_hints: list[type] | None = None,
        ) -> list[Any]:
            if Converter.refuse:
                raise Refused
            return super().from_payloads(payloads, type_hints)

    class RemoteCodec(ContextCodec):
        async def decode(
            self, payloads: Sequence[temporalio.api.common.v1.Payload]
        ) -> list[temporalio.api.common.v1.Payload]:
            await asyncio.sleep(0)
            return await super().decode(payloads)

    seen: collections.Counter[str] = collections.Counter()

    async def script(rng: random.Random) -> None:
        store = FaultStore()
        client = temporalio.client.Client(
            Mock(spec=temporalio.service.ServiceClient),
            data_converter=temporalio.converter.DataConverter(
                payload_converter_class=Converter,
                payload_codec=RemoteCodec() if remote_codec else None,
            ),
            stream_config=temporalio.streams.StreamConfig([store]),
        )
        stream = await client.create_stream(id="s", body_type=int)
        total = rng.randint(1, 12)

        async def write() -> None:
            for body in range(total):
                # Some Records come in one page, and others after empty pages.
                await asyncio.sleep(rng.choice([0, 0, 0, 200]))
                await _append_and_flush(stream, body)

        async def slow(call: Callable[[], Awaitable[Any]]) -> Any:
            await asyncio.sleep(0)
            page = await call()
            await asyncio.sleep(0)
            return page

        faults: list[Fault] = [
            slow,
            slow,
            raises(ConnectionError("down")),
            loses_answer(),
            answers(proto.ReadRecordsResponse()),
        ]
        max_records, max_bytes = rng.choice([None, 1, 3]), rng.choice([None, 200])
        metadata: dict[str, str | bytes] = {"read": "s"}

        def read(after_offset: bytes) -> Any:
            return stream.read(
                after_offset, max_records, max_bytes, rpc_metadata=metadata
            )

        async def close() -> None:
            for _ in range(2):
                await records.aclose()
                assert not records._page
            with pytest.raises(StopAsyncIteration):
                await anext(records)

        writing = asyncio.create_task(write())
        got: list[int] = []
        offset = b""
        records = read(offset)
        while len(got) < total:
            if rng.random() < 0.1:
                # Closing drops the unread Records of the page. Resume after the last
                # Record returned to the caller, even in the middle of a page.
                await close()
                records = read(offset)
            store.faults["read_records"].clear()
            store.faults["read_records"].extend(rng.choices(faults, k=rng.randrange(3)))
            Converter.refuse = rng.random() < 0.2
            calls = len(store.calls)
            reading = asyncio.ensure_future(anext(records))
            if rng.random() < 0.5:
                for _ in range(rng.randint(1, 6)):
                    await asyncio.sleep(0)
                if not reading.done():
                    for second in (anext(records), records.aclose()):
                        with pytest.raises(RuntimeError, match="already running"):
                            await second
                    reading.cancel()
            try:
                record = await reading
            except asyncio.CancelledError:
                seen["cancelled"] += 1
            except temporalio.streams.StreamError as err:
                assert err.reason == _UNAVAILABLE
                seen["failed"] += 1
            except Refused:
                seen["refused"] += 1
            else:
                got.append(record.body)
                seen["records"] += 1
            # Every page reuses the read options and starts after the last
            # Record returned to the caller.
            for request, context in zip(store.requests[calls:], store.contexts[calls:]):
                if isinstance(request, proto.ReadRecordsRequest):
                    assert request.after_offset == offset
                    assert request.max_records == (max_records or 0)
                    assert request.max_bytes == (max_bytes or 0)
                    assert context.rpc_metadata == metadata
            if got:
                offset = len(got).to_bytes(8, "big")
        assert got == list(range(total))
        await writing
        await close()

    for seed in range(150):
        with failure_note(f"seed {seed}"):
            run_with_virtual_clock(script(random.Random(seed)))
    assert all(seen[kind] for kind in ("records", "cancelled", "failed", "refused"))


@dataclasses.dataclass(frozen=True)
class _WriterInfo:
    kind: str
    namespace: str
    workflow_id: str
    run_id: str
    activity_id: str
    attempt: int
    time: datetime
    event_id: int


def _default_producer(writer: _WriterInfo) -> Any:
    """Return the default Producer of a write of ``writer``."""
    if writer.kind == "workflow":
        info = SimpleNamespace(
            namespace=writer.namespace,
            workflow_id=writer.workflow_id,
            run_id=writer.run_id,
        )
        with patch("temporalio.workflow.info", lambda: info):
            return temporalio.nexus.system._support.workflow_producer()
    in_workflow = writer.kind != "standalone_activity"
    activity = temporalio.testing.ActivityEnvironment()
    activity.info = dataclasses.replace(
        activity.info,
        namespace=writer.namespace,
        activity_id=writer.activity_id,
        attempt=writer.attempt,
        current_attempt_scheduled_time=writer.time,
        is_local=writer.kind == "local_activity",
        workflow_id=writer.workflow_id if in_workflow else None,
        workflow_run_id=writer.run_id if in_workflow else None,
        activity_run_id=None if in_workflow else writer.run_id,
        _workflow_task=temporalio.activity.WorkflowTaskAttempt(
            writer.event_id + 3, writer.attempt + 1, writer.time
        )
        if writer.kind == "local_activity"
        else None,
        _local_activity_origin=(writer.event_id, "original")
        if writer.kind == "local_activity"
        else None,
        _scheduled_event_id=writer.event_id
        if writer.kind == "workflow_activity"
        else 0,
    )
    producer = activity.run(temporalio.streams.current_producer)
    # In an Activity, the default is the Activity's Producer, so it never reads the
    # client, which is None here.
    assert (
        activity.run(temporalio.nexus.system._support.default_producer, cast(Any, None))
        == producer
    )
    return producer


def _expected_producer(writer: _WriterInfo) -> temporalio.api.stream.v1.Producer:
    """Return the whole Producer of ``writer``, built field by field."""
    time = Timestamp()
    time.FromDatetime(writer.time)
    producer = temporalio.api.stream.v1.Producer()
    kind = getattr(producer, writer.kind)
    kind.namespace, kind.run_id = writer.namespace, writer.run_id
    if writer.kind != "standalone_activity":
        kind.workflow_id = writer.workflow_id
    if writer.kind == "workflow":
        return producer
    kind.activity_id = writer.activity_id
    kind.attempt.attempt = writer.attempt
    if writer.kind == "local_activity":
        kind.seq, kind.activity_id = writer.event_id, "original"
        task = kind.attempt.task
        task.started_event_id, task.attempt = writer.event_id + 3, writer.attempt + 1
        task.started_time.CopyFrom(time)
    else:
        kind.attempt.attempt_scheduled_time.CopyFrom(time)
    if writer.kind == "workflow_activity":
        kind.scheduled_event_id = writer.event_id
    return producer


@pytest.mark.parametrize(
    ("kind", "event_id"),
    [
        ("workflow", 7),
        ("local_activity", 9),
        ("workflow_activity", 0),
        ("workflow_activity", 17),
        ("standalone_activity", 0),
    ],
)
def test_a_writer_keeps_its_identity_and_attempt(kind: str, event_id: int) -> None:
    writer = _WriterInfo(
        kind=kind,
        namespace="ns:/é",
        workflow_id="workflow",
        run_id="run",
        activity_id="activity",
        attempt=3,
        time=datetime(2026, 1, 1, tzinfo=timezone.utc),
        event_id=event_id,
    )
    producer = _default_producer(writer)
    assert _producer_proto(producer) == _expected_producer(writer)


def test_a_local_activity_requires_its_origin_to_identify_a_stream_producer() -> None:
    activity = temporalio.testing.ActivityEnvironment()
    activity.info = dataclasses.replace(
        activity.info,
        is_local=True,
        _workflow_task=temporalio.activity.WorkflowTaskAttempt(17, 2, None),
    )
    with pytest.raises(RuntimeError, match="no scheduling origin"):
        activity.run(temporalio.streams.current_producer)


def test_a_workflow_producer_preserves_the_task_id_and_attempt() -> None:
    proto = temporalio.api.stream.v1.Producer()
    task = proto.workflow
    task.namespace, task.workflow_id, task.run_id = "ns", "workflow", "run"
    task.workflow_task_id = 11
    task.attempt.started_event_id, task.attempt.attempt = 37, 2
    converter = temporalio.converter.DataConverter.default
    producer = temporalio.client._stream_store._model_from_proto(
        proto,
        temporalio.nexus.system.stream_service.Producer,
        converter.payload_converter,
        converter.failure_converter,
    )
    assert _producer_proto(producer) == proto


def test_the_model_helpers_refuse_a_type_that_is_not_a_system_nexus_model() -> None:
    converter = temporalio.converter.DataConverter.default
    converters = (converter.payload_converter, converter.failure_converter)
    with pytest.raises(TypeError, match="str is not a system Nexus model"):
        temporalio.client._stream_store._model_to_proto("s", *converters)
    with pytest.raises(TypeError, match="str is not a system Nexus model"):
        temporalio.client._stream_store._model_from_proto(
            sdk.StreamRef(id="s"), str, *converters
        )


async def test_a_producer_heartbeated_as_a_payload_comes_back_with_its_type() -> None:
    converter = temporalio.converter.DataConverter.default
    producer = temporalio.nexus.system.stream_service.Producer(
        kind=temporalio.nexus.system.stream_service.ProducerKindClient(
            temporalio.nexus.system.stream_service.ClientProducer(
                namespace="ns", id="client"
            )
        )
    )
    # A heartbeat encodes its details with the data converter, and the next attempt
    # decodes them with no type hint.
    [detail] = await converter.decode(
        await converter.encode([converter.payload_converter.to_payload(producer)])
    )
    restored = converter.payload_converter.from_payload(
        detail, temporalio.nexus.system.stream_service.Producer
    )
    assert restored == producer


def test_a_client_uses_one_producer_for_all_its_streams() -> None:
    service_client = Mock(spec=temporalio.service.ServiceClient)
    config = temporalio.streams.StreamConfig(stores=[FaultStore()])
    clients = [
        temporalio.client.Client(service_client, stream_config=config) for _ in range(2)
    ]
    [first, second, third] = [
        _producer_proto(
            temporalio.nexus.system._support.default_producer(
                client.get_stream(
                    temporalio.nexus.system.stream_service.StreamRef(id=id)
                )._nexus_client
            )
        )
        for client, id in ((clients[0], "a"), (clients[0], "b"), (clients[1], "a"))
    ]
    assert first == second != third
    assert first.client.namespace == "default" and first.client.id


def test_a_client_call_past_its_rpc_timeout_cancels_the_store_call() -> None:
    async def script() -> None:
        loop = asyncio.get_running_loop()
        store = FaultStore()
        client = temporalio.client.Client(
            Mock(spec=temporalio.service.ServiceClient),
            stream_config=temporalio.streams.StreamConfig([store]),
        )
        stream = client.get_stream(
            temporalio.nexus.system.stream_service.StreamRef[str](id="s")
        )
        timeout = timedelta(seconds=5)
        calls: dict[str, tuple[str, Callable[[], Awaitable[Any]]]] = {
            "create_stream": (
                "CreateStream",
                lambda: client.create_stream(id="s", rpc_timeout=timeout),
            ),
            "describe_stream": (
                "DescribeStream",
                lambda: stream.describe(rpc_timeout=timeout),
            ),
        }
        for method, (operation, call) in calls.items():
            with failure_note(method):
                hold, start = Hold(), loop.time()
                store.faults[method].append(hold)
                with pytest.raises(temporalio.streams.StreamError) as timed_out:
                    await call()
                assert timed_out.value.reason == _UNAVAILABLE
                assert timed_out.value.message == (
                    f"The Stream Store 'memory' didn't answer the {operation} call "
                    "within its rpc_timeout"
                )
                assert loop.time() - start == 5
                assert hold.cancelled.is_set()
                assert asyncio.all_tasks() == {asyncio.current_task()}

    run_with_virtual_clock(script())


def test_a_client_iterator_on_an_idle_stream_waits_between_reads() -> None:
    def waits(store: FaultStore) -> list[timedelta | None]:
        return [
            request.wait.ToTimedelta() if request.HasField("wait") else None
            for request in store.requests
            if isinstance(request, proto.ReadRecordsRequest)
        ]

    async def script() -> None:
        loop = asyncio.get_running_loop()
        store = FaultStore()
        client = temporalio.client.Client(
            Mock(spec=temporalio.service.ServiceClient),
            stream_config=temporalio.streams.StreamConfig([store]),
        )
        stream = await client.create_stream(id="s", body_type=int)
        minute = temporalio.client._stream_store._READ_WAIT
        ten, nine = timedelta(seconds=10), timedelta(seconds=9)
        # The first page doesn't wait for Records. On the pages after it, the client
        # keeps the wait below the `rpc_timeout`, so the Store has time to respond.
        cases: list[tuple[timedelta | None, timedelta]] = [
            (None, minute),
            (ten, nine),
            # Under ten seconds, the client keeps a tenth of the timeout for the
            # Store's answer. A timeout of zero is no timeout.
            (timedelta(seconds=2), timedelta(seconds=1.8)),
            (timedelta(0), minute),
        ]
        for rpc_timeout, wait in cases:
            with failure_note(f"rpc_timeout {rpc_timeout}"):
                store.calls.clear()
                # The caller stops in the middle of the fourth wait.
                with pytest.raises(TimeoutError):
                    async with asyncio.timeout(3.5 * wait.total_seconds()):
                        await anext(stream.read(rpc_timeout=rpc_timeout))
                assert waits(store) == [None, *[wait] * 4]

        # A Record that arrives during a wait ends it immediately, and the caller stops.
        async def append_later() -> None:
            await asyncio.sleep(90)
            await _append_and_flush(stream, 1)

        store.calls.clear()
        start = loop.time()
        appending = asyncio.create_task(append_later())
        async with asyncio.timeout(600):
            async for record in stream.read():
                assert record.body == 1
                break
        await appending
        assert loop.time() - start == pytest.approx(90)
        assert waits(store) == [None, minute, minute]

    run_with_virtual_clock(script())


@pytest.mark.parametrize(
    "bad, error",
    [
        ({"outage_deadline": timedelta(0)}, ValueError),
        ({"outage_deadline": timedelta(microseconds=999)}, ValueError),
        ({"max_pending_append_bytes": 0}, ValueError),
        ({"max_pending_append_bytes": True}, TypeError),
        ({"max_pending_append_bytes": 2.0}, TypeError),
    ],
)
def test_a_workflow_store_config_out_of_its_range_is_refused(
    bad: dict[str, Any], error: type[Exception]
) -> None:
    with pytest.raises(error):
        temporalio.streams.WorkflowStreamStoreConfig(**bad)


def test_workflow_store_configs_reach_core_in_whole_milliseconds() -> None:
    store_config = temporalio.streams.WorkflowStreamStoreConfig(
        outage_deadline=timedelta(seconds=1, microseconds=500),
        max_pending_append_bytes=1,
    )
    streams = temporalio.worker._workflow_streams._bridge_streams(
        temporalio.streams.StreamConfig(
            [FaultStore()], default_workflow_store_config=store_config
        )
    )
    assert streams.default_workflow_store_config == (
        temporalio.bridge.streams.WorkflowStoreConfig(
            outage_deadline_millis=1000, max_pending_append_bytes=1
        )
    )


def test_workflow_store_configs_must_name_a_store() -> None:
    store_config = temporalio.streams.WorkflowStreamStoreConfig()
    with pytest.raises(ValueError, match="isn't in stores"):
        temporalio.streams.StreamConfig(
            [FaultStore()], workflow_store_configs={"other": store_config}
        )
