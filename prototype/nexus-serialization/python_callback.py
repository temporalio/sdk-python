import asyncio
import sys
from collections.abc import Sequence
from datetime import timedelta
from uuid import uuid4

from nexusrpc.handler import StartOperationContext, service_handler, sync_operation

from python_worker import Report, Reports
from temporalio import nexus
from temporalio.api.common.v1 import Payload
from temporalio.client import Client, NexusOperationFailureError
from temporalio.converter import DataConverter, NexusSerializationContext, PayloadCodec
from temporalio.nexus.notifications import (
    OnCompleteRequest,
    OnCompleteRequestResultFailure,
    OnCompleteRequestResultSuccess,
    OnCompleteResponse,
)
from temporalio.worker import Worker


class ContextCodec(PayloadCodec):
    def __init__(self, context: NexusSerializationContext | None = None) -> None:
        self.context = context

    def with_context(self, context):
        return ContextCodec(
            context if isinstance(context, NexusSerializationContext) else None
        )

    async def encode(self, payloads: Sequence[Payload]) -> list[Payload]:
        if self.context is None:
            return list(payloads)
        binding = repr(self.context).encode()
        return [
            Payload(
                metadata={**payload.metadata, "test-context": binding},
                data=payload.data,
            )
            for payload in payloads
        ]

    async def decode(self, payloads: Sequence[Payload]) -> list[Payload]:
        for payload in payloads:
            marker = payload.metadata.get("test-context")
            if marker is not None and marker != repr(self.context).encode():
                raise ValueError(f"{marker!r} cannot be decoded with {self.context!r}")
        return list(payloads)


@service_handler(name="notifications")
class Notify:
    def __init__(self) -> None:
        self.notifications: asyncio.Queue[OnCompleteRequest[str, str]] = asyncio.Queue()

    @sync_operation(name="on-complete")
    async def complete(
        self, context: StartOperationContext, request: OnCompleteRequest[str, str]
    ) -> OnCompleteResponse:
        await self.notifications.put(request)
        return OnCompleteResponse()


async def main(
    caller_host: str,
    handler_host: str,
    caller_ns: str,
    handler_ns: str,
    queue: str,
    *endpoints: str,
) -> None:
    codec = DataConverter(payload_codec=ContextCodec())
    caller = await Client.connect(
        caller_host, namespace=caller_ns, data_converter=codec
    )
    handler = await Client.connect(
        handler_host, namespace=handler_ns, data_converter=codec
    )
    receiver = Notify()
    receiver_queue = "callbacks-" + uuid4().hex
    async with (
        Worker(handler, task_queue=queue, nexus_service_handlers=[Reports()]),
        Worker(
            caller,
            task_queue=receiver_queue,
            nexus_service_handlers=[receiver],
            nexus_completion_source_operations=[("notifications", "on-complete")],
        ),
    ):
        for endpoint in endpoints:
            for fail in (False, True):
                value = uuid4().hex
                handle = await caller.create_nexus_client(
                    "http-nexus-service", endpoint
                ).start_operation(
                    "echo",
                    Report(value, fail),
                    result_type=str,
                    id=value,
                    schedule_to_close_timeout=timedelta(seconds=12),
                    completion_callbacks=[
                        nexus.create_completion_callback(
                            service="notifications",
                            operation="on-complete",
                            task_queue=receiver_queue,
                            source_context="tracking-" + value,
                        ).with_receiving_context()
                    ],
                )
                if fail:
                    try:
                        await handle.result()
                    except NexusOperationFailureError:
                        pass
                    else:
                        raise AssertionError("expected the Nexus operation to fail")
                else:
                    assert await handle.result() == value
                notification = await asyncio.wait_for(
                    receiver.notifications.get(), timeout=10
                )
                assert notification.source_context == "tracking-" + value
                assert notification.source is not None
                if fail:
                    assert isinstance(
                        notification.result, OnCompleteRequestResultFailure
                    )
                    assert notification.result.value.cause.details == (value,), (
                        notification.result.value
                    )
                else:
                    assert notification.result == OnCompleteRequestResultSuccess(value)
                print(
                    f"callback {endpoint} {'failure' if fail else 'success'} passed",
                    flush=True,
                )


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:]))
