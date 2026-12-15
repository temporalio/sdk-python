from collections.abc import Sequence
from typing import Any, cast

import nexusrpc
import pytest

from temporalio.api.common.v1 import Payload
from temporalio.api.failure.v1 import Failure
from temporalio.api.notificationservice.v1 import (
    CompletionSource,
    NexusCompletionSource,
)
from temporalio.api.notificationservice.v1 import OnCompleteRequest as WireRequest
from temporalio.converter import (
    DataConverter,
    NexusSerializationContext,
    PayloadCodec,
    SerializationContext,
)
from temporalio.exceptions import ApplicationError
from temporalio.nexus.notifications import (
    OnCompleteRequest,
    OnCompleteRequestResultFailure,
    OnCompleteRequestResultSuccess,
)
from temporalio.nexus.system import _SystemNexusOuterPayloadConverter
from temporalio.worker._nexus import _NexusPayloadSerializer

SOURCE = NexusSerializationContext(
    endpoint="reports-e", service="reports", operation="export"
)
RECEIVER = NexusSerializationContext(
    endpoint="", service="notifications", operation="on-complete"
)


class ContextCheckingCodec(PayloadCodec):
    def __init__(self, context: SerializationContext | None = None) -> None:
        self.context = context

    def with_context(self, context: SerializationContext) -> "ContextCheckingCodec":
        return ContextCheckingCodec(context)

    async def encode(self, payloads: Sequence[Payload]) -> list[Payload]:
        context = cast(NexusSerializationContext, self.context)
        return [
            Payload(
                metadata={**payload.metadata, "test-context": repr(context).encode()},
                data=payload.data,
            )
            for payload in payloads
        ]

    async def decode(self, payloads: Sequence[Payload]) -> list[Payload]:
        for payload in payloads:
            assert payload.metadata["test-context"] == repr(self.context).encode()
        return list(payloads)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [False, True])
async def test_completion_source_selects_context_per_field(failure: bool) -> None:
    dc = DataConverter(payload_codec=ContextCheckingCodec())
    source_dc = dc.with_context(SOURCE)
    receiver_dc = dc.with_context(RECEIVER)
    [tracking] = await receiver_dc.encode(["tracking-id"])
    request = WireRequest(
        source_context=tracking,
        source=CompletionSource(
            nexus=NexusCompletionSource(
                endpoint=SOURCE.endpoint,
                service=SOURCE.service,
                operation=SOURCE.operation,
                operation_id="op-123",
            )
        ),
    )
    if failure:
        encoded_failure = Failure()
        await source_dc.encode_failure(
            ApplicationError("export failed", "failure detail"), encoded_failure
        )
        request.failure.CopyFrom(encoded_failure)
    else:
        [success] = await source_dc.encode(["report URL"])
        request.success.CopyFrom(success)

    [payload] = _SystemNexusOuterPayloadConverter().to_payloads([request])
    notification = await _NexusPayloadSerializer(
        receiver_dc, payload, source_aware=True
    ).deserialize(cast(Any, None), OnCompleteRequest[str, str])

    assert notification.source_context == "tracking-id"
    if failure:
        assert isinstance(notification.result, OnCompleteRequestResultFailure)
        assert notification.result.value.details == ("failure detail",)
    else:
        assert notification.result == OnCompleteRequestResultSuccess("report URL")


@pytest.mark.asyncio
async def test_older_completion_envelope_requires_opt_in_to_reject() -> None:
    receiver_dc = DataConverter(payload_codec=ContextCheckingCodec()).with_context(
        RECEIVER
    )
    success, tracking = await receiver_dc.encode(["report URL", "tracking-id"])
    [payload] = _SystemNexusOuterPayloadConverter().to_payloads(
        [WireRequest(success=success, source_context=tracking)]
    )
    request_type = OnCompleteRequest[str, str]
    with pytest.raises(nexusrpc.HandlerError, match="requires the original Nexus"):
        await _NexusPayloadSerializer(
            receiver_dc, payload, source_aware=True
        ).deserialize(cast(Any, None), request_type)
    legacy = await _NexusPayloadSerializer(receiver_dc, payload).deserialize(
        cast(Any, None), request_type
    )
    assert legacy.result == OnCompleteRequestResultSuccess("report URL")
    assert legacy.source_context == "tracking-id"
