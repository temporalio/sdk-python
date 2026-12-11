"""Tests of the Stream support functions that the generated Stream methods call.

This SDK's Stream service has no FlushStream operation yet, so most tests serve the
operations of the support functions with a stand-in Nexus service on an endpoint.
"""

import asyncio
import dataclasses
import uuid
from typing import Any, cast
from unittest.mock import Mock

import pytest
from nexusrpc.handler import StartOperationContext, service_handler, sync_operation

import temporalio.api.enums.v1
import temporalio.api.streamservice.v1 as proto
import temporalio.client
import temporalio.nexus.system
import temporalio.nexus.system._support as _support
import temporalio.service
import temporalio.streams
from temporalio import workflow
from temporalio.nexus.system.stream_service import StreamService, models
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker
from tests.helpers.nexus import make_nexus_endpoint_name
from tests.helpers.streams import FaultStore, Hold


@dataclasses.dataclass
class FlushRequest:
    stream_id: str


@dataclasses.dataclass
class StandInAppend:
    body: str


def _stand_in_append(body: str) -> models.AppendRecordsRequest[Any]:
    """Return a request for the stand-in service. A Stream model only converts inside a
    system Nexus call, and the support functions don't read the request.
    """
    return cast(models.AppendRecordsRequest[Any], cast(object, StandInAppend(body)))


@service_handler(name="StreamStandIn")
class StreamStandIn:
    """Answers the AppendRecords and FlushStream calls of the support functions."""

    def __init__(self) -> None:
        self.flushes = 0

    @sync_operation(name="AppendRecords")
    async def append_records(
        self, _ctx: StartOperationContext, _request: StandInAppend
    ) -> models.AppendRecordsResponse:
        return models.AppendRecordsResponse()

    @sync_operation(name="FlushStream")
    async def flush_stream(
        self, _ctx: StartOperationContext, request: FlushRequest
    ) -> str:
        self.flushes += 1
        return f"flushed {request.stream_id}"


def _append_request(
    body: str, producer: models.Producer
) -> models.AppendRecordsRequest[Any]:
    return models.AppendRecordsRequest(
        stream_ref=models.StreamRef[Any](id="s"),
        records=[models.AppendRecord(body=body)],
        producer=producer,
    )


class _StartLog(temporalio.client.OutboundInterceptor):
    """Logs when each start begins and ends, and refuses the appends in ``refuse``
    once their event is set.
    """

    def __init__(
        self,
        next: temporalio.client.OutboundInterceptor,
        events: list[str],
        refuse: dict[str, asyncio.Event],
    ) -> None:
        super().__init__(next)
        self._events = events
        self._refuse = refuse

    async def start_nexus_operation(
        self, input: temporalio.client.StartNexusOperationInput[Any, Any]
    ) -> temporalio.client.NexusOperationHandle[Any]:
        name = (
            f"append {input.arg.body}"
            if isinstance(input.arg, StandInAppend)
            else "flush"
        )
        self._events.append(f"start {name}")
        try:
            if name in self._refuse:
                await self._refuse[name].wait()
                raise RuntimeError(f"refused {name}")
            return await super().start_nexus_operation(input)
        finally:
            self._events.append(f"end {name}")


class _StartLogInterceptor(temporalio.client.Interceptor):
    def __init__(self, refuse: dict[str, asyncio.Event] | None = None) -> None:
        super().__init__()
        self.events: list[str] = []
        self._refuse = refuse or {}

    def intercept_client(
        self, next: temporalio.client.OutboundInterceptor
    ) -> temporalio.client.OutboundInterceptor:
        return _StartLog(next, self.events, self._refuse)


async def test_client_append_records_writes_through_the_store() -> None:
    store = FaultStore()
    await store.memory.create_stream(
        proto.CreateStreamRequest(stream_id="s"),
        request_id="setup",
        context=temporalio.streams.StreamStoreCallContext(),
    )
    client = temporalio.client.Client(
        Mock(spec=temporalio.service.ServiceClient),
        stream_config=temporalio.streams.StreamConfig([store]),
    )
    nexus_client = client.create_nexus_client(
        service=StreamService, endpoint=temporalio.nexus.system.TEMPORAL_SYSTEM_ENDPOINT
    )
    producer = _support.default_producer(nexus_client)
    first = _support.append_records(nexus_client, _append_request("a", producer))
    second = _support.append_records(nexus_client, _append_request("b", producer))
    assert first.run_id is None and not store.calls

    first_response, second_response = await first.result(), await second.result()
    assert isinstance(first_response, models.AppendRecordsResponse)
    assert first_response.last_offset is not None
    assert second_response.last_offset is not None
    assert first_response.last_offset < second_response.last_offset


async def test_client_flush_raises_a_refused_append_of_the_store() -> None:
    store = FaultStore()
    await store.memory.create_stream(
        proto.CreateStreamRequest(stream_id="s"),
        request_id="setup",
        context=temporalio.streams.StreamStoreCallContext(),
    )

    async def passes(call: Any) -> Any:
        return await call()

    async def refuses(_call: Any) -> Any:
        raise temporalio.streams.StreamError(
            "refused",
            reason=temporalio.api.enums.v1.StreamErrorReason.STREAM_ERROR_REASON_INVALID_ARGUMENT,
        )

    store.faults["append_records"].extend([passes, refuses])
    client = temporalio.client.Client(
        Mock(spec=temporalio.service.ServiceClient),
        stream_config=temporalio.streams.StreamConfig([store]),
    )
    nexus_client = client.create_nexus_client(
        service=StreamService, endpoint=temporalio.nexus.system.TEMPORAL_SYSTEM_ENDPOINT
    )
    producer = _support.default_producer(nexus_client)
    _support.append_records(nexus_client, _append_request("a", producer))
    refused = _support.append_records(nexus_client, _append_request("b", producer))

    # The flush raises the refusal of the Store, so it doesn't call the operation.
    with pytest.raises(temporalio.streams.StreamError) as flushed:
        await _support.flush_stream(nexus_client, FlushRequest("s"))
    with pytest.raises(temporalio.streams.StreamError) as appended:
        await refused.result()
    assert flushed.value is appended.value


async def test_client_writes_go_on_after_a_cancelled_write() -> None:
    store = FaultStore()
    await store.memory.create_stream(
        proto.CreateStreamRequest(stream_id="s"),
        request_id="setup",
        context=temporalio.streams.StreamStoreCallContext(),
    )
    hold = Hold()

    async def refuses(_call: Any) -> Any:
        raise temporalio.streams.StreamError(
            "refused",
            reason=temporalio.api.enums.v1.StreamErrorReason.STREAM_ERROR_REASON_INVALID_ARGUMENT,
        )

    store.faults["append_records"].extend([hold, refuses])
    client = temporalio.client.Client(
        Mock(spec=temporalio.service.ServiceClient),
        stream_config=temporalio.streams.StreamConfig([store]),
    )
    nexus_client = client.create_nexus_client(
        service=StreamService, endpoint=temporalio.nexus.system.TEMPORAL_SYSTEM_ENDPOINT
    )
    producer = _support.default_producer(nexus_client)
    earlier = set(_support._pending_writes)
    held = _support.append_records(nexus_client, _append_request("a", producer))
    await hold.started.wait()
    # A shutdown cancels the write of the held append while it waits.
    for write in _support._pending_writes - earlier:
        write.cancel()
    refused = _support.append_records(nexus_client, _append_request("b", producer))
    hold.release()

    with pytest.raises(temporalio.streams.StreamError) as flushed:
        await asyncio.wait_for(
            _support.flush_stream(nexus_client, FlushRequest("s")), timeout=5
        )
    with pytest.raises(temporalio.streams.StreamError) as appended:
        await refused.result()
    assert flushed.value is appended.value
    assert (await held.result()).last_offset is not None


@pytest.mark.parametrize("link_ran", [False, True])
async def test_client_flush_stops_waiting_when_its_write_is_cancelled(
    link_ran: bool,
) -> None:
    store = FaultStore()
    await store.memory.create_stream(
        proto.CreateStreamRequest(stream_id="s"),
        request_id="setup",
        context=temporalio.streams.StreamStoreCallContext(),
    )
    hold = Hold()
    store.faults["append_records"].append(hold)
    client = temporalio.client.Client(
        Mock(spec=temporalio.service.ServiceClient),
        stream_config=temporalio.streams.StreamConfig([store]),
    )
    nexus_client = client.create_nexus_client(
        service=StreamService, endpoint=temporalio.nexus.system.TEMPORAL_SYSTEM_ENDPOINT
    )
    held = _support.append_records(
        nexus_client,
        _append_request("a", _support.default_producer(nexus_client)),
    )
    await hold.started.wait()
    earlier = set(_support._pending_writes)
    flush = asyncio.create_task(_support.flush_stream(nexus_client, FlushRequest("s")))
    # The flush adds its write in its first step, and that write runs in the next.
    for _ in range(2 if link_ran else 1):
        await asyncio.sleep(0)
    for write in _support._pending_writes - earlier:
        write.cancel()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(flush, timeout=5)
    hold.release()
    assert (await held.result()).last_offset is not None


async def test_client_flush_starts_after_earlier_appends(
    client: temporalio.client.Client, env: WorkflowEnvironment
) -> None:
    if env.supports_time_skipping_v1:
        pytest.skip("Nexus tests don't work with time-skipping server")
    task_queue = str(uuid.uuid4())
    endpoint = make_nexus_endpoint_name(task_queue)
    interceptor = _StartLogInterceptor()
    intercepted = temporalio.client.Client(
        service_client=client.service_client,
        namespace=client.namespace,
        interceptors=[interceptor],
    )
    async with Worker(
        client, task_queue=task_queue, nexus_service_handlers=[StreamStandIn()]
    ):
        await env.create_nexus_endpoint(endpoint, task_queue)
        nexus_client: temporalio.client.NexusClient[Any] = (
            intercepted.create_nexus_client(service="StreamStandIn", endpoint=endpoint)
        )
        handles = [
            _support.append_records(nexus_client, _stand_in_append(body))
            for body in "abc"
        ]
        assert await _support.flush_stream(nexus_client, FlushRequest("s")) == (
            "flushed s"
        )
        assert interceptor.events == [
            "start append a",
            "end append a",
            "start append b",
            "end append b",
            "start append c",
            "end append c",
            "start flush",
            "end flush",
        ]
        for handle in handles:
            assert await handle.result() == models.AppendRecordsResponse()


async def test_client_flush_raises_the_first_failed_append_once(
    client: temporalio.client.Client, env: WorkflowEnvironment
) -> None:
    if env.supports_time_skipping_v1:
        pytest.skip("Nexus tests don't work with time-skipping server")
    task_queue = str(uuid.uuid4())
    endpoint = make_nexus_endpoint_name(task_queue)
    refused_now, refuse_d = asyncio.Event(), asyncio.Event()
    refused_now.set()
    interceptor = _StartLogInterceptor(
        refuse={"append b": refused_now, "append c": refused_now, "append d": refuse_d}
    )
    intercepted = temporalio.client.Client(
        service_client=client.service_client,
        namespace=client.namespace,
        interceptors=[interceptor],
    )
    stand_in = StreamStandIn()
    async with Worker(client, task_queue=task_queue, nexus_service_handlers=[stand_in]):
        await env.create_nexus_endpoint(endpoint, task_queue)
        nexus_client: temporalio.client.NexusClient[Any] = (
            intercepted.create_nexus_client(service="StreamStandIn", endpoint=endpoint)
        )
        handles = [
            _support.append_records(nexus_client, _stand_in_append(body))
            for body in "abce"
        ]
        with pytest.raises(RuntimeError, match="refused append b") as flushed:
            await _support.flush_stream(nexus_client, FlushRequest("s"))
        with pytest.raises(RuntimeError) as appended:
            await handles[1].result()
        assert flushed.value is appended.value
        # The appends after the refused one still ran, and the flush called nothing.
        assert await handles[3].result() == models.AppendRecordsResponse()
        assert "start flush" not in interceptor.events and stand_in.flushes == 0

        # The next flush reports only later errors.
        assert await _support.flush_stream(nexus_client, FlushRequest("s")) == (
            "flushed s"
        )

        # A flush that is cancelled while it waits leaves its error to the next flush.
        _support.append_records(nexus_client, _stand_in_append("d"))
        cancelled = asyncio.create_task(
            _support.flush_stream(nexus_client, FlushRequest("s"))
        )
        # The flush starts to wait for the append, which waits for its event.
        await asyncio.sleep(0)
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        refuse_d.set()
        with pytest.raises(RuntimeError, match="refused append d"):
            await _support.flush_stream(nexus_client, FlushRequest("s"))
        assert stand_in.flushes == 1


@workflow.defn
class AppendsThenFlushWorkflow:
    @workflow.run
    async def run(self, endpoint: str) -> str:
        nexus_client = workflow.create_nexus_client(
            service="StreamStandIn", endpoint=endpoint
        )
        handles = [
            _support.append_records(nexus_client, _stand_in_append(body))
            for body in "abc"
        ]
        answer = await _support.flush_stream(nexus_client, FlushRequest("s"))
        for handle in handles:
            assert await handle == models.AppendRecordsResponse()
        return answer


async def test_workflow_appends_then_flush_in_one_task(
    client: temporalio.client.Client, env: WorkflowEnvironment
) -> None:
    if env.supports_time_skipping_v1:
        pytest.skip("Nexus tests don't work with time-skipping server")
    task_queue = str(uuid.uuid4())
    endpoint = make_nexus_endpoint_name(task_queue)
    async with Worker(
        client,
        task_queue=task_queue,
        workflows=[AppendsThenFlushWorkflow],
        nexus_service_handlers=[StreamStandIn()],
    ):
        await env.create_nexus_endpoint(endpoint, task_queue)
        handle = await client.start_workflow(
            AppendsThenFlushWorkflow.run,
            endpoint,
            id=str(uuid.uuid4()),
            task_queue=task_queue,
        )
        assert await handle.result() == "flushed s"
        history = await handle.fetch_history()

    scheduled = [
        event.nexus_operation_scheduled_event_attributes
        for event in history.events
        if event.event_type
        == temporalio.api.enums.v1.EventType.EVENT_TYPE_NEXUS_OPERATION_SCHEDULED
    ]
    assert [attributes.operation for attributes in scheduled] == [
        "AppendRecords",
        "AppendRecords",
        "AppendRecords",
        "FlushStream",
    ]
    assert (
        len({attributes.workflow_task_completed_event_id for attributes in scheduled})
        == 1
    )
    await Replayer(workflows=[AppendsThenFlushWorkflow]).replay_workflow(history)
