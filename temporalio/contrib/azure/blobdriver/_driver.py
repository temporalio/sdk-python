"""Azure Blob Storage driver for Temporal external storage.

.. warning::
    This API is experimental.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Callable, Coroutine, Sequence
from typing import Any, TypeVar

from temporalio.api.common.v1 import Payload
from temporalio.contrib.azure.blobdriver._client import AzureBlobStorageDriverClient
from temporalio.converter import (
    StorageDriver,
    StorageDriverActivityInfo,
    StorageDriverClaim,
    StorageDriverRetrieveContext,
    StorageDriverStoreContext,
    StorageDriverWorkflowInfo,
)

_T = TypeVar("_T")

_MAX_BLOB_NAME_BYTES = 1024
_AZURE_UNSAFE_CHARS = frozenset("/\\%")


def _is_unsafe_char(char: str) -> bool:
    """Report whether a character must be percent-encoded in a blob name segment.

    Azure rejects control characters and code points that are not valid Unicode
    characters in blob names, and recommends against several Unicode ranges that
    may fail to decode. Forward slash and backslash would introduce extra path
    segments, and percent keeps the encoding injective.
    See https://learn.microsoft.com/rest/api/storageservices/naming-and-referencing-containers--blobs--and-metadata.
    """
    if char in _AZURE_UNSAFE_CHARS:
        return True
    code_point = ord(char)
    return (
        code_point <= 0x1F  # C0 control characters
        or 0x7F <= code_point <= 0x9F  # DEL and C1 control characters
        or 0xD800 <= code_point <= 0xDFFF  # Surrogates
        or 0xE000 <= code_point <= 0xF8FF  # Private use area
        or 0xFDD0 <= code_point <= 0xFDEF  # Noncharacters
        or 0xFFF0 <= code_point <= 0xFFFF  # Specials, including U+FFFE and U+FFFF
        or code_point & 0xFFFE == 0xFFFE  # U+xFFFE and U+xFFFF on every plane
        or code_point >= 0xF0000  # Supplementary private use areas
    )


def _percent_encode(val: str | None) -> str | None:
    """Percent-encode a segment of an Azure blob name.

    Escape characters that Azure rejects or that would change the path
    structure, preserving readable Unicode. A trailing dot is escaped because
    Azure path segments should not end with a dot. Returns ``None`` for empty
    or missing values so callers can substitute ``"null"``.
    """
    if not val:
        return None
    encoded: list[str] = []
    for char in val:
        if _is_unsafe_char(char):
            encoded.extend(
                f"%{byte:02X}" for byte in char.encode("utf-8", "surrogatepass")
            )
        else:
            encoded.append(char)
    segment = "".join(encoded)
    if segment.endswith("."):
        return f"{segment[:-1]}%2E"
    return segment


def _format_client_context(client: AzureBlobStorageDriverClient) -> str:
    """Format the client's ``describe()`` output as ", k=v, k=v" for error
    messages. Returns an empty string when the client reports no metadata or
    describe itself raises (diagnostic output must never mask the real error).
    """
    try:
        info = client.describe()
    except Exception:
        return ""
    if not info:
        return ""
    return "".join(f", {k}={v}" for k, v in info.items())


async def _gather_with_cancellation(
    coros: Sequence[Coroutine[Any, Any, _T]],
) -> list[_T]:
    """Run coroutines concurrently, cancelling all remaining tasks if one fails."""
    if not coros:
        return []
    tasks = [asyncio.ensure_future(c) for c in coros]
    try:
        return list(await asyncio.gather(*tasks))
    except BaseException:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


class AzureBlobStorageDriver(StorageDriver):
    """Driver for storing and retrieving Temporal payloads in Azure Blob Storage.

    Requires an :class:`AzureBlobStorageDriverClient` and a ``container``.
    Payloads are keyed by a SHA-256 hash of their serialized bytes, segmented
    by namespace and workflow/activity identifiers derived from the
    serialization context.

    .. warning::
           This API is experimental.
    """

    def __init__(
        self,
        client: AzureBlobStorageDriverClient,
        container: str | Callable[[StorageDriverStoreContext, Payload], str],
        driver_name: str = "azure.blobdriver",
        max_payload_size: int = 50 * 1024 * 1024,
    ):
        """Constructs the Azure Blob Storage driver.

        Args:
            client: An :class:`AzureBlobStorageDriverClient` implementation. Use
                :func:`temporalio.contrib.azure.blobdriver.azure_storage.new_azure_storage_client`
                to wrap an ``azure.storage.blob.aio.BlobServiceClient``.
            container: Blob container name or a callable that accepts
                ``(StorageDriverStoreContext, Payload)`` and returns a
                container name. A callable allows dynamic per-payload container
                selection.
            driver_name: Name of this driver instance. Defaults to
                ``"azure.blobdriver"``. Override when registering multiple
                AzureBlobStorageDriver instances with distinct configurations
                under the same ``temporalio.converter.ExternalStorage.drivers`` list.
            max_payload_size: Maximum serialized payload size in bytes that the
                driver will accept. Defaults to 52428800 (50 MiB). Raise this
                value if your workload requires larger payloads; lower it to
                enforce stricter limits.
        """
        if max_payload_size <= 0:
            raise ValueError("max_payload_size must be greater than zero")
        self._client = client
        self._container = container
        self._driver_name = driver_name or "azure.blobdriver"
        self._max_payload_size = max_payload_size

    def name(self) -> str:
        """Return the driver instance name."""
        return self._driver_name

    def type(self) -> str:
        """Return the driver type identifier."""
        return "azure.blobdriver"

    def _get_container(
        self, context: StorageDriverStoreContext, payload: Payload
    ) -> str:
        """Resolve the container using the configured strategy."""
        if callable(self._container):
            return self._container(context, payload)
        return self._container

    async def store(
        self,
        context: StorageDriverStoreContext,
        payloads: Sequence[Payload],
    ) -> list[StorageDriverClaim]:
        """Stores payloads in Azure Blob Storage and returns a ``StorageDriverClaim`` for each one.

        Payloads are keyed by their SHA-256 hash, so identical serialized bytes
        share the same blob. Deduplication is best-effort because the same
        Python value may serialize differently across payload converter versions
        (e.g. proto binary). The returned list is the same length as
        ``payloads``.

        Without a target, blob names are scoped to the context's namespace. An
        empty or missing namespace uses ``"null"``.
        """
        context_segments = ""
        target = context.target
        namespace = target.namespace if target is not None else context.namespace
        namespace_segment = f"/ns/{_percent_encode(namespace) or 'null'}"
        if isinstance(target, StorageDriverWorkflowInfo):
            wf_type = _percent_encode(target.type) or "null"
            wf_id = _percent_encode(target.id) or "null"
            wf_run_id = _percent_encode(target.run_id) or "null"
            context_segments = f"/wt/{wf_type}/wi/{wf_id}/ri/{wf_run_id}"
        elif isinstance(target, StorageDriverActivityInfo):
            act_type = _percent_encode(target.type) or "null"
            act_id = _percent_encode(target.id) or "null"
            act_run_id = _percent_encode(target.run_id) or "null"
            context_segments = f"/at/{act_type}/ai/{act_id}/ri/{act_run_id}"

        async def _upload(payload: Payload) -> StorageDriverClaim:
            container = self._get_container(context, payload)

            payload_bytes = payload.SerializeToString()
            if len(payload_bytes) > self._max_payload_size:
                raise ValueError(
                    f"Payload size {len(payload_bytes)} bytes exceeds the configured "
                    f"max_payload_size of {self._max_payload_size} bytes"
                )

            hash_digest = hashlib.sha256(payload_bytes).hexdigest()

            digest_segments = f"/d/sha256/{hash_digest}"

            blob_name = f"v0{namespace_segment}{context_segments}{digest_segments}"
            if len(blob_name.encode("utf-8")) > _MAX_BLOB_NAME_BYTES:
                # Retain namespace scope for authorization policies on name prefixes.
                blob_name = f"v0{namespace_segment}{digest_segments}"

            try:
                # Checking first avoids re-uploading payloads that already exist,
                # which is common during replay. put_blob is still conditional.
                if not await self._client.blob_exists(
                    container=container, blob_name=blob_name
                ):
                    await self._client.put_blob(
                        container=container, blob_name=blob_name, data=payload_bytes
                    )
            except Exception as e:
                raise RuntimeError(
                    f"AzureBlobStorageDriver store failed [container={container}, "
                    f"blob_name={blob_name}{_format_client_context(self._client)}]"
                ) from e

            return StorageDriverClaim(
                claim_data={
                    "container": container,
                    "blob_name": blob_name,
                    "hash_algorithm": "sha256",
                    "hash_value": hash_digest,
                },
            )

        return await _gather_with_cancellation([_upload(p) for p in payloads])

    async def retrieve(
        self,
        context: StorageDriverRetrieveContext,  # noqa: ARG002
        claims: Sequence[StorageDriverClaim],
    ) -> list[Payload]:
        """Retrieves payloads from Azure Blob Storage for the given ``StorageDriverClaim`` list."""

        async def _download(claim: StorageDriverClaim) -> Payload:
            container = claim.claim_data["container"]
            blob_name = claim.claim_data["blob_name"]

            try:
                payload_bytes = await self._client.get_blob(
                    container=container, blob_name=blob_name
                )
            except Exception as e:
                raise RuntimeError(
                    f"AzureBlobStorageDriver retrieve failed [container={container}, "
                    f"blob_name={blob_name}{_format_client_context(self._client)}]"
                ) from e

            hash_algorithm = claim.claim_data.get("hash_algorithm")
            expected_hash = claim.claim_data.get("hash_value")
            if not hash_algorithm or not expected_hash:
                raise ValueError(
                    f"AzureBlobStorageDriver claim is missing required content hash "
                    f"information [container={container}, blob_name={blob_name}]: "
                    f"claim_data must contain 'hash_algorithm' and 'hash_value'"
                )
            if hash_algorithm != "sha256":
                raise ValueError(
                    f"AzureBlobStorageDriver unsupported hash algorithm "
                    f"[container={container}, blob_name={blob_name}]: "
                    f"expected sha256, got {hash_algorithm}"
                )
            actual_hash = hashlib.sha256(payload_bytes).hexdigest()
            if actual_hash != expected_hash:
                raise ValueError(
                    f"AzureBlobStorageDriver integrity check failed "
                    f"[container={container}, blob_name={blob_name}]: "
                    f"expected {hash_algorithm}:{expected_hash}, "
                    f"got {hash_algorithm}:{actual_hash}"
                )

            payload = Payload()
            payload.ParseFromString(payload_bytes)
            return payload

        return await _gather_with_cancellation([_download(c) for c in claims])
