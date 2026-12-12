"""Tests of the Stream support functions that the generated Stream methods call.

The Stream service has no FlushStream operation, so the tests with a server use a stand-in
Nexus service.
"""

import asyncio
import dataclasses
import gc
import uuid
import weakref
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
from tests.helpers.streams import FaultStore


@dataclasses.dataclass
class FlushRequest:
    stream_id: str


@dataclasses.dataclass
class StandInAppend:
    body: str


def _stand_in_append(body: str) -> models.AppendRecordsRequest[Any]:
    """Return a request for the stand-in service. A Stream model can only be converted in a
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


async def _refuses(_call: Any) -> Any:
    raise temporalio.streams.StreamError(
        "refused",
        reason=temporalio.api.enums.v1.StreamErrorReason.STREAM_ERROR_REASON_INVALID_ARGUMENT,
    )


async def _store_nexus_client(*faults: Any) -> temporalio.client.NexusClient[Any]:
    store = FaultStore()
    await store.memory.create_stream(
        proto.CreateStreamRequest(stream_id="s"),
        request_id="setup",
        context=temporalio.streams.StreamStoreCallContext(),
    )
    store.faults["append_records"].extend(faults)
    client = temporalio.client.Client(
        Mock(spec=temporalio.service.ServiceClient),
        stream_config=temporalio.streams.StreamConfig([store]),
    )
    return client.create_nexus_client(
        service=StreamService, endpoint=temporalio.nexus.system.TEMPORAL_SYSTEM_ENDPOINT
    )


async def test_client_keeps_only_the_append_errors_that_a_flush_can_raise() -> None:
    nexus_client = await _store_nexus_client(*[_refuses] * 5)
    producer = _support.default_producer(nexus_client)
    handles = [
        _support.append_records(nexus_client, _append_request(body, producer))
        for body in "abcde"
    ]
    errors: list[weakref.ref[BaseException]] = []
    for handle in handles:
        with pytest.raises(temporalio.streams.StreamError) as raised:
            await handle.result()
        errors.append(weakref.ref(raised.value))
    del handles
    # Callbacks of the done futures hold their failures until the loop runs them.
    await asyncio.sleep(0)
    gc.collect()
    # A flush raises only the first error, and the Nexus client keeps its last start.
    assert [error() is None for error in errors[1:-1]] == [True, True, True]


async def test_client_flushes_that_overlap_raise_their_errors_in_order() -> None:
    nexus_client = await _store_nexus_client(_refuses, _refuses)
    producer = _support.default_producer(nexus_client)
    first = _support.append_records(nexus_client, _append_request("a", producer))
    first_flush = _support.flush_stream(nexus_client, FlushRequest("s"))
    second = _support.append_records(nexus_client, _append_request("b", producer))
    second_flush = _support.flush_stream(nexus_client, FlushRequest("s"))
    raised = await asyncio.gather(first_flush, second_flush, return_exceptions=True)
    for handle, error in zip((first, second), raised):
        with pytest.raises(temporalio.streams.StreamError) as appended:
            await handle.result()
        assert error is appended.value


@pytest.mark.requires_local_server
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


@pytest.mark.requires_local_server
async def test_client_flush_raises_the_first_failed_append_once(
    client: temporalio.client.Client, env: WorkflowEnvironment
) -> None:
    if env.supports_time_skipping_v1:
        pytest.skip("Nexus tests don't work with time-skipping server")
    task_queue = str(uuid.uuid4())
    endpoint = make_nexus_endpoint_name(task_queue)
    refused_now, refuse_d, refuse_f = asyncio.Event(), asyncio.Event(), asyncio.Event()
    refused_now.set()
    interceptor = _StartLogInterceptor(
        refuse={
            "append b": refused_now,
            "append c": refused_now,
            "append d": refuse_d,
            "append f": refuse_f,
            "append g": refused_now,
        }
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
        # The later appends ran, and the flush didn't call FlushStream.
        assert await handles[3].result() == models.AppendRecordsResponse()
        assert "start flush" not in interceptor.events and stand_in.flushes == 0

        # A flush waits only for the appends before its call, and reports only later errors.
        flush = _support.flush_stream(nexus_client, FlushRequest("s"))
        _support.append_records(nexus_client, _stand_in_append("f"))
        assert await asyncio.wait_for(flush, timeout=5) == "flushed s"
        refuse_f.set()
        with pytest.raises(RuntimeError, match="refused append f"):
            await _support.flush_stream(nexus_client, FlushRequest("s"))

        # The flush that runs first raises the error of a flush that's cancelled while it
        # waits, and drops the later errors.
        _support.append_records(nexus_client, _stand_in_append("d"))
        cancelled = asyncio.create_task(
            _support.flush_stream(nexus_client, FlushRequest("s"))
        )
        # The flush starts to wait for the append, which waits for its event.
        await asyncio.sleep(0)
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        _support.append_records(nexus_client, _stand_in_append("g"))
        refuse_d.set()
        with pytest.raises(RuntimeError, match="refused append d"):
            await _support.flush_stream(nexus_client, FlushRequest("s"))
        assert (
            await _support.flush_stream(nexus_client, FlushRequest("s")) == "flushed s"
        )
        assert stand_in.flushes == 2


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


@pytest.mark.requires_local_server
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
