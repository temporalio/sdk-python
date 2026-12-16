"""Tests of the client path of Streams, with no server."""

import asyncio
import contextvars
import copy
import dataclasses
import functools
import gc
import pickle
import random
from collections.abc import Awaitable, Callable, Mapping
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
from temporalio.streams._store import _StreamLimits
from temporalio.types import ReturnType
from tests.helpers.streams import (
    ContextCodec,
    FaultStore,
    Hold,
    answers,
    core_failure,
    failure_note,
    loses_answer,
    raises,
    run_with_virtual_clock,
    wrapped,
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
        *,
        rpc_metadata: Mapping[str, str | bytes] | None,
        rpc_timeout: timedelta | None,
    ) -> temporalio.nexus.system.stream_service.models.FlushStreamResponse:
        before = request.stream_ref.store
        try:
            return await self.next.start_flush_stream(
                request, rpc_metadata=rpc_metadata, rpc_timeout=rpc_timeout
            )
        finally:
            self._stores.append((before, request.stream_ref.store))

    async def start_read_records(
        self,
        request: temporalio.nexus.system.stream_service.models.ReadRecordsRequest[Any],
        output_type: type[
            temporalio.nexus.system.stream_service.models.ReadRecordsResponse[Any]
        ]
        | None = None,
        *,
        rpc_metadata: Mapping[str, str | bytes] | None,
        rpc_timeout: timedelta | None,
    ) -> temporalio.nexus.system.stream_service.models.ReadRecordsResponse[Any]:
        return await self._record(
            request,
            self.next.start_read_records(
                request, output_type, rpc_metadata=rpc_metadata, rpc_timeout=rpc_timeout
            ),
        )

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
        store.faults["read_records"].extend([answers(proto.ReadRecordsResponse())] * 2)
    stream = client.get_stream(
        temporalio.nexus.system.stream_service.StreamRef[int](id="s", store=ref_store)
    )
    payload = temporalio.converter.PayloadConverter.default.to_payload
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
            stream_id="s", max_records=2, max_bytes=4096
        )
        expected.wait.FromSeconds(5)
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
            return await stream.read_page(
                max_records=2, max_bytes=4096, wait=timedelta(seconds=5)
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
    # A flush finds the queue of its Store, so it selects the Store too.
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


async def test_a_client_flush_waits_for_earlier_appends_and_raises_a_refusal_once() -> (
    None
):
    store, writing = FaultStore(), Hold()
    fenced = temporalio.streams.StreamError(
        "fenced",
        reason=temporalio.api.enums.v1.StreamErrorReason.STREAM_ERROR_REASON_FENCED,
    )
    store.faults["append_records"].extend([writing, raises(fenced)])
    client = temporalio.client.Client(
        Mock(spec=temporalio.service.ServiceClient),
        stream_config=temporalio.streams.StreamConfig([store]),
    )
    stream = await client.create_stream(id="s", body_type=int)
    stream.append(1)
    stream.append(2)
    stream.append(3)
    flushing = asyncio.create_task(stream.flush())
    await writing.started.wait()
    # The held append is the only one in flight, and the flush waits behind it.
    assert [type(request) for request in store.requests] == [
        proto.CreateStreamRequest,
        proto.AppendRecordsRequest,
    ]
    assert not flushing.done()
    writing.release()
    with pytest.raises(temporalio.streams.StreamError) as raised:
        await flushing
    assert raised.value is fenced
    # The next flush doesn't raise the refusal again.
    flushed = await stream.flush()
    records = (await stream.read_page()).records
    assert [record.body for record in records] == [1]
    assert flushed.last_offset == records[-1].offset


async def test_a_producer_appends_again_only_after_a_flush_reports_its_refusal() -> (
    None
):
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
    stream.append(1)
    stream.append(2)
    stream.append(3, producer=_client_producer("other"))
    with pytest.raises(temporalio.streams.StreamError) as raised:
        await stream.flush()
    assert raised.value is fenced
    await _append_and_flush(stream, 4)
    # Append 2 came after the refusal of its Producer, so no Store got it.
    appends = [r for r in store.requests if isinstance(r, proto.AppendRecordsRequest)]
    assert len(appends) == 3
    records = (await stream.read_page()).records
    assert [record.body for record in records] == [3, 4]


async def test_a_client_flush_returns_the_last_offset_of_its_own_producer() -> None:
    client = temporalio.client.Client(
        Mock(spec=temporalio.service.ServiceClient),
        stream_config=temporalio.streams.StreamConfig([FaultStore()]),
    )
    stream = await client.create_stream(id="s", body_type=int)
    stream.append(1)
    stream.append(2, producer=_client_producer("other"))
    flushed = await stream.flush()
    records = (await stream.read_page()).records
    assert flushed.last_offset == records[0].offset
    other = await stream.flush(producer=_client_producer("other"))
    assert other.last_offset == records[1].offset
    assert (await stream.flush(producer=_client_producer("idle"))).last_offset is None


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
    records = (await stream.read_page()).records
    assert [record.body for record in records] == [2]
    assert flushed.last_offset == records[-1].offset


@pytest.mark.parametrize("ends", ["timeout", "cancel"])
async def test_a_client_flush_that_ends_early_leaves_its_failure_to_the_next_flush(
    ends: str,
) -> None:
    store, writing = FaultStore(), Hold()
    fenced = temporalio.streams.StreamError(
        "fenced",
        reason=temporalio.api.enums.v1.StreamErrorReason.STREAM_ERROR_REASON_FENCED,
    )
    store.faults["append_records"].extend([writing, raises(fenced)])
    client = temporalio.client.Client(
        Mock(spec=temporalio.service.ServiceClient),
        stream_config=temporalio.streams.StreamConfig([store]),
    )
    stream = await client.create_stream(id="s", body_type=int)
    stream.append(1)
    stream.append(2)
    if ends == "timeout":
        with pytest.raises(temporalio.streams.StreamError) as raised:
            await asyncio.wait_for(
                stream.flush(rpc_timeout=timedelta(milliseconds=50)), 5
            )
        assert raised.value.reason == _UNAVAILABLE
    else:
        flushing = asyncio.create_task(stream.flush())
        await writing.started.wait()
        flushing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await flushing
    writing.release()
    with pytest.raises(temporalio.streams.StreamError) as raised:
        await stream.flush()
    assert raised.value is fenced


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
    assert [record.body for record in (await stream.read_page()).records] == [{"n": 1}]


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
        # The old consumer's coroutine ends here, after a new consumer took over.
        gc.collect()
        if old_loop != "flushed":
            with pytest.raises(RuntimeError, match="stopped before the Store answered"):
                await stream.flush()
            stream.append(3)
        await stream.flush()
        return [record.body for record in (await stream.read_page()).records]

    if old_loop == "closed":
        # A loop closed without cancelling its tasks leaves the write in flight.
        loop = asyncio.new_event_loop()
        loop.set_exception_handler(lambda _loop, _context: None)
        loop.run_until_complete(first())
        loop.close()
    else:
        # The end of asyncio.run cancels a write that it left in flight.
        asyncio.run(first())
    assert asyncio.run(asyncio.wait_for(second(), 5)) == (
        [1, 2] if old_loop == "flushed" else [3]
    )


@pytest.mark.parametrize("writing", [False, True])
async def test_client_appends_go_on_after_their_writer_task_is_cancelled(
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
    [queue] = cast(Any, client._impl)._stream_appends._queues.values()
    assert queue._consumer
    if writing:
        flushing = asyncio.create_task(stream.flush())
        await held.started.wait()
        queue._consumer.cancel()
    else:
        # The task stops before its first step, so only the flush finds it stopped.
        queue._consumer.cancel()
        flushing = asyncio.create_task(stream.flush())
        held.release()
    with pytest.raises(RuntimeError, match="stopped before the Store answered"):
        await asyncio.wait_for(flushing, 5)
    await _append_and_flush(stream, 2)
    assert [record.body for record in (await stream.read_page()).records] == [2]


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
    assert [record.body for record in (await stream.read_page()).records] == [2]


async def test_a_client_append_reaches_the_store_in_the_context_of_its_caller() -> None:
    caller = contextvars.ContextVar[str]("caller")
    seen: list[str] = []

    async def record(call: Callable[[], Awaitable[Any]]) -> Any:
        seen.append(caller.get())
        return await call()

    store = FaultStore()
    store.faults["append_records"].extend([record, record])
    client = temporalio.client.Client(
        Mock(spec=temporalio.service.ServiceClient),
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
    assert seen == ["A", "B"]


async def test_a_client_flush_cancelled_after_its_answer_leaves_the_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue = temporalio.client._stream_store._StreamAppends()
    fenced = temporalio.streams.StreamError(
        "fenced",
        reason=temporalio.api.enums.v1.StreamErrorReason.STREAM_ERROR_REASON_FENCED,
    )

    async def refused() -> proto.AppendRecordsResponse:
        raise fenced

    queue.append(refused, b"producer")
    flushing = asyncio.create_task(queue.flush(b"producer"))
    answer = queue._answer

    def answer_then_cancel(step: Any) -> None:
        answer(step)
        # The caller is cancelled after the answer, before it runs again.
        flushing.cancel()

    monkeypatch.setattr(queue, "_answer", answer_then_cancel)
    with pytest.raises(asyncio.CancelledError):
        await flushing
    monkeypatch.undo()
    with pytest.raises(temporalio.streams.StreamError) as raised:
        await queue.flush(b"producer")
    assert raised.value is fenced


def _offset_writer(
    offset: bytes,
) -> temporalio.client._stream_store._Write:
    async def write() -> proto.AppendRecordsResponse:
        return proto.AppendRecordsResponse(last_offset=offset)

    return write


async def test_a_stream_queue_bounds_the_producer_offsets_it_keeps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(temporalio.client._stream_store, "_MAX_PRODUCER_OFFSETS", 4)
    queue = temporalio.client._stream_store._StreamAppends()
    # Each Producer appends once and flushes, so none stays in flight. An Activity
    # attempt is its own Producer, so this is the growth the cap has to hold back.
    for i in range(7):
        producer = f"p{i}".encode()
        queue.append(_offset_writer(producer), producer)
        assert (await queue.flush(producer)).last_offset == producer
    assert len(queue._last_offsets) == 4
    # The newest Producers are kept, so a flush with no new append returns the offset.
    assert (await queue.flush(b"p6")).last_offset == b"p6"
    # The oldest were dropped, so their flush with no new append is empty.
    assert (await queue.flush(b"p0")).last_offset == b""


async def test_a_stream_queue_keeps_an_in_flight_producer_offset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(temporalio.client._stream_store, "_MAX_PRODUCER_OFFSETS", 1)
    queue = temporalio.client._stream_store._StreamAppends()
    # The first Producer's flush is still queued when the second's write pushes the
    # cap over, so its offset can't be dropped before its own flush reads it.
    queue.append(_offset_writer(b"A"), b"A")
    queue.append(_offset_writer(b"B"), b"B")
    a = asyncio.ensure_future(queue.flush(b"A"))
    b = asyncio.ensure_future(queue.flush(b"B"))
    assert (await a).last_offset == b"A"
    assert (await b).last_offset == b"B"


def test_client_append_queues_stay_bounded_across_many_streams(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(temporalio.client._stream_store, "_MAX_ACTIVE_STREAMS", 8)
    appends = temporalio.client._stream_store._ClientStreamAppends(Mock())
    store = Mock()
    store.name.return_value = "store"
    # A queue with nothing pending is idle, so touching many Streams keeps a bounded
    # number of queues rather than one for every Stream ever seen.
    for i in range(20):
        appends._queue(store, f"s{i}")
    assert len(appends._queues) == 8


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
        return [record.body for record in (await stream.read_page()).records]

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
    await stream.read_page(rpc_metadata={"call": b"read"})
    await stream.describe(rpc_metadata={"call": "describe"})
    await _append_and_flush(stream, 2)
    assert [context.rpc_metadata for context in store.contexts] == [
        {"call": "create"},
        {"call": "append"},
        {"call": b"read"},
        {"call": "describe"},
        {},
    ]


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


async def test_a_client_retry_recovers_a_lost_store_answer() -> None:
    class Retry(temporalio.client.OutboundInterceptor):
        async def _retry(self, call: Callable[[], Awaitable[ReturnType]]) -> ReturnType:
            try:
                return await call()
            except temporalio.streams.StreamError as err:
                if err.reason != _UNAVAILABLE:
                    raise
            return await call()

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
            return await self._retry(
                lambda: self.next.start_create_stream(
                    request,
                    output_type,
                    rpc_metadata=rpc_metadata,
                    rpc_timeout=rpc_timeout,
                )
            )

    store = FaultStore()
    store.faults["create_stream"].append(loses_answer())
    client = temporalio.client.Client(
        Mock(spec=temporalio.service.ServiceClient),
        stream_config=temporalio.streams.StreamConfig([store]),
        interceptors=[_Interceptor(Retry)],
    )
    stream = await client.create_stream(id="s", body_type=int)
    assert stream.created is True
    create, create_retry = (key for _, key in store.calls)
    assert create == create_retry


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
        "read_records": ("ReadRecords", "ReadRecordsResponse", stream.read_page),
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
    assert not any(store.faults.values())


async def test_a_bad_client_request_does_not_reach_the_store() -> None:
    store = FaultStore()
    client = temporalio.client.Client(
        Mock(spec=temporalio.service.ServiceClient),
        stream_config=temporalio.streams.StreamConfig([store]),
    )
    ref = temporalio.nexus.system.stream_service.StreamRef[int]
    no_id = client.get_stream(ref(id=""))
    calls: list[Callable[[], Awaitable[Any]]] = [
        lambda: client.create_stream(id=""),
        lambda: _append_and_flush(no_id, 1),
        no_id.read_page,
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
    assert [record.body for record in (await stream.read_page()).records] == [1, 2]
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
        *(append(_producer_of(kind)) for kind in _PRODUCER_KINDS),
        append(
            _producer_of(
                "workflow",
                workflow_task_id=0,
                attempt={**task, "started_time": largest_time},
            )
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
        details = temporalio.api.stream.v1.StreamErrorDetails(reason=number)  # type: ignore[arg-type]

        # Through an Activity, which gives its error to the default failure converter.
        raised: temporalio.exceptions.ApplicationError = (
            temporalio.streams.StreamError(message, reason=reason)
            if known
            else temporalio.exceptions.ApplicationError(
                message, details, type=token, non_retryable=True
            )
        )
        failure = temporalio.api.failure.v1.Failure()
        converter.failure_converter.to_failure(
            raised, converter.payload_converter, failure
        )
        # From Core, which builds the failure of a Stream job itself.
        from_core = core_failure(number, message)
        for form in (failure, from_core):
            error = temporalio.worker._workflow_streams._stream_error_from_failure(form)
            assert error is not None, number
            # A copy of the error, also one from another process, is the same error.
            for same in (error, copy.copy(error), pickle.loads(pickle.dumps(error))):
                assert (
                    same.reason,
                    same.type,
                    same.message,
                    same.non_retryable,
                ) == expected, number
        if not known:
            # A newer Worker can record a reason by a name that this SDK doesn't have.
            named = failure.application_failure_info.details.payloads[0]
            named.data = b'{"reason": "STREAM_ERROR_REASON_ADDED_LATER"}'
            later = temporalio.worker._workflow_streams._stream_error_from_failure(
                failure
            )
            assert later and (later.reason, later.message) == (reason, message)
    assert (
        temporalio.worker._workflow_streams._stream_error_from_failure(
            temporalio.api.failure.v1.Failure(message="other")
        )
        is None
    )


class _FakeReads(temporalio.client.OutboundInterceptor):
    def __init__(self, next: temporalio.client.OutboundInterceptor) -> None:
        super().__init__(next)
        self.pages = iter([(1, 2), (), (3, 4), (), (4, 5)])
        self.starts: list[int] = []
        self.waits: list[timedelta | None] = []

    async def start_read_records(
        self,
        request: temporalio.nexus.system.stream_service.ReadRecordsRequest[Any],
        output_type: type[
            temporalio.nexus.system.stream_service.ReadRecordsResponse[Any]
        ]
        | None = None,
        *,
        rpc_metadata: Mapping[str, str | bytes] | None,
        rpc_timeout: timedelta | None,
    ) -> temporalio.nexus.system.stream_service.ReadRecordsResponse[Any]:
        self.starts.append(int.from_bytes(request.after_offset or b"", "big"))
        self.waits.append(request.wait)
        records = [
            temporalio.nexus.system.stream_service.StreamRecord(
                body=at, offset=at.to_bytes(8, "big")
            )
            for at in next(self.pages)
        ]
        return temporalio.nexus.system.stream_service.ReadRecordsResponse(
            records=records
        )


@pytest.mark.parametrize("wait", [None, timedelta(0), timedelta(seconds=5)])
async def test_a_read_resumes_after_a_partial_page_and_skips_empty_pages(
    wait: timedelta | None,
) -> None:
    fake: list[_FakeReads] = []

    def outbound(next: temporalio.client.OutboundInterceptor) -> _FakeReads:
        fake.append(_FakeReads(next))
        return fake[0]

    client = temporalio.client.Client(
        Mock(spec=temporalio.service.ServiceClient),
        interceptors=[_Interceptor(outbound)],
    )
    stream = client.get_stream(
        temporalio.nexus.system.stream_service.StreamRef[int](id="s")
    )
    [reads] = fake
    got: list[int] = []
    later = temporalio.nexus.system._support.DEFAULT_READ_WAIT if wait is None else wait
    for stop_at in (3, 5):
        offset = got[-1].to_bytes(8, "big") if got else None
        async for record in stream.read(after_offset=offset, wait=wait):
            got.append(record.body)
            if record.body == stop_at:
                break
    assert got == [1, 2, 3, 4, 5]
    assert reads.starts == [0, 2, 2, 3, 3]
    assert reads.waits == [wait, later, later, wait, later]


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
        store, hold = FaultStore(), Hold()
        store.faults["describe_stream"].append(hold)
        client = temporalio.client.Client(
            Mock(spec=temporalio.service.ServiceClient),
            stream_config=temporalio.streams.StreamConfig([store]),
        )
        stream = client.get_stream(
            temporalio.nexus.system.stream_service.StreamRef[str](id="s")
        )
        with pytest.raises(temporalio.streams.StreamError) as timed_out:
            await stream.describe(rpc_timeout=timedelta(seconds=5))
        assert timed_out.value.reason == _UNAVAILABLE
        assert timed_out.value.message == (
            "The Stream Store 'memory' didn't answer the DescribeStream call within "
            "its rpc_timeout"
        )
        assert loop.time() == 5
        assert hold.cancelled.is_set()
        assert asyncio.all_tasks() == {asyncio.current_task()}

    run_with_virtual_clock(script())


def test_a_client_iterator_on_an_idle_stream_waits_between_reads() -> None:
    class ReadLog(temporalio.testing.MemoryStreamStore):
        def __init__(self) -> None:
            super().__init__()
            self.reads: list[proto.ReadRecordsRequest] = []

        async def read_records(
            self,
            request: proto.ReadRecordsRequest,
            *,
            context: temporalio.streams.StreamStoreCallContext,
        ) -> proto.ReadRecordsResponse:
            self.reads.append(request)
            return await super().read_records(request, context=context)

    def waits(store: ReadLog) -> list[timedelta | None]:
        return [
            request.wait.ToTimedelta() if request.HasField("wait") else None
            for request in store.reads
        ]

    async def script() -> None:
        loop = asyncio.get_running_loop()
        store = ReadLog()
        client = temporalio.client.Client(
            Mock(spec=temporalio.service.ServiceClient),
            stream_config=temporalio.streams.StreamConfig([store]),
        )
        stream = await client.create_stream(id="s", body_type=int)
        minute = temporalio.nexus.system._support.DEFAULT_READ_WAIT
        ten, nine = timedelta(seconds=10), timedelta(seconds=9)
        # With no wait, the first read returns immediately and each later one waits
        # the default wait. A wait of zero means the caller chose to read in a loop.
        # The Store gets no wait for it, because a Store may take a zero wait as one
        # with no end. The client caps a wait below the rpc_timeout, so the Store
        # answers in time.
        cases: list[tuple[timedelta | None, timedelta | None, list[Any]]] = [
            (None, None, [None, minute, minute, minute, minute]),
            (ten, None, [ten] * 5),
            (timedelta(0), None, [None] * 5),
            (None, ten, [None, nine, nine, nine, nine]),
            (minute, ten, [nine] * 5),
            (timedelta(seconds=5), ten, [timedelta(seconds=5)] * 5),
            # Under ten seconds, the client keeps a tenth of the timeout for the
            # Store's answer. A timeout of zero is no timeout.
            (ten, timedelta(seconds=2), [timedelta(seconds=1.8)] * 5),
            (ten, timedelta(0), [ten] * 5),
        ]
        for wait, rpc_timeout, expected in cases:
            with failure_note(f"wait {wait}, rpc_timeout {rpc_timeout}"):
                store.reads.clear()
                start = loop.time()
                pages = stream.read_pages(wait=wait, rpc_timeout=rpc_timeout)
                for _ in expected:
                    assert not (await anext(pages)).records
                await pages.aclose()
                assert waits(store) == expected
                assert loop.time() - start == pytest.approx(
                    sum(w.total_seconds() for w in expected if w)
                )

        # A Record that arrives during a wait ends it immediately, and the caller stops.
        async def append_later() -> None:
            await asyncio.sleep(90)
            await _append_and_flush(stream, 1)

        store.reads.clear()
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


@pytest.mark.parametrize("offsets, expected", [([b"b", b"c"], b"c"), ([], b"a")])
def test_next_read_resumes_after_the_last_returned_record(
    offsets: list[bytes], expected: bytes
) -> None:
    request = temporalio.nexus.system.stream_service.ReadRecordsRequest(
        stream_ref=temporalio.nexus.system.stream_service.StreamRef[int](id="s"),
        after_offset=b"a",
    )
    page = temporalio.nexus.system.stream_service.ReadRecordsResponse(
        records=[
            temporalio.nexus.system.stream_service.StreamRecord(body=i, offset=offset)
            for i, offset in enumerate(offsets)
        ],
    )
    next_request = temporalio.nexus.system._support.next_read_request(request, page)
    assert next_request is not None and next_request.after_offset == expected


@pytest.mark.parametrize(
    "bad, error",
    [
        ({"retry_initial_interval": timedelta(0)}, ValueError),
        ({"retry_initial_interval": timedelta(microseconds=999)}, ValueError),
        ({"retry_initial_interval": timedelta(seconds=3)}, ValueError),
        ({"try_deadline": timedelta(0)}, ValueError),
        ({"try_deadline": timedelta(microseconds=999)}, ValueError),
        ({"max_concurrent_requests": 0}, ValueError),
        ({"max_concurrent_requests": True}, TypeError),
        ({"max_concurrent_requests": 2.0}, TypeError),
    ],
)
def test_a_workflow_store_config_out_of_its_range_is_refused(
    bad: dict[str, Any], error: type[Exception]
) -> None:
    with pytest.raises(error):
        temporalio.streams.WorkflowStreamStoreConfig(**bad)


def test_workflow_store_configs_reach_core_in_whole_milliseconds() -> None:
    store_config = temporalio.streams.WorkflowStreamStoreConfig(
        retry_initial_interval=timedelta(milliseconds=1),
        retry_max_interval=timedelta(microseconds=2999),
        try_deadline=timedelta(seconds=1, microseconds=500),
        max_concurrent_requests=1,
    )
    assert store_config._millis() == (1, 2, 1000, 1)


def test_workflow_store_configs_must_name_a_store() -> None:
    store_config = temporalio.streams.WorkflowStreamStoreConfig()
    with pytest.raises(ValueError, match="isn't in stores"):
        temporalio.streams.StreamConfig(
            [FaultStore()], workflow_store_configs={"other": store_config}
        )
    config = temporalio.streams.StreamConfig(
        [FaultStore()], workflow_store_configs={"memory": store_config}
    )
    assert config.workflow_store_configs["memory"] == store_config
