"""Amazon S3 storage driver for Temporal external storage.

.. warning::
    This API is experimental.
"""

from __future__ import annotations

import asyncio
import hashlib
import string
from collections.abc import Callable, Coroutine, Sequence
from typing import Any, TypeVar

from temporalio.api.common.v1 import Payload
from temporalio.contrib.aws.s3driver._client import S3StorageDriverClient
from temporalio.converter import (
    StorageDriver,
    StorageDriverActivityInfo,
    StorageDriverClaim,
    StorageDriverNexusInfo,
    StorageDriverRetrieveContext,
    StorageDriverStoreContext,
    StorageDriverWorkflowInfo,
)

_T = TypeVar("_T")

# S3's safe character set for object key names. See
# https://docs.aws.amazon.com/AmazonS3/latest/userguide/object-keys.html
_S3_SAFE_CHARS = frozenset(string.ascii_letters + string.digits + "!-_.*'()")


def _percent_encode(val: str | None) -> str | None:
    """Percent-encode a path segment per the S3 key spec.

    Encodes every byte outside :data:`_S3_SAFE_CHARS` as ``%XX`` with
    upper-case hex digits, operating on the UTF-8 bytes so non-ASCII
    characters are escaped byte by byte. Returns ``None`` for empty or
    missing values so callers can substitute ``"null"``.
    """
    if not val:
        return None
    return "".join(
        chr(byte) if chr(byte) in _S3_SAFE_CHARS else f"%{byte:02X}"
        for byte in val.encode("utf-8")
    )


def _format_client_context(client: S3StorageDriverClient) -> str:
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


class S3StorageDriver(StorageDriver):
    """Driver for storing and retrieving Temporal payloads in Amazon S3.

    Requires an :class:`S3StorageDriverClient` and a ``bucket``. Payloads are keyed by
    a SHA-256 hash of their serialized bytes, segmented by namespace and
    workflow/activity identifiers, or by Nexus endpoint, service and operation,
    derived from the store context.

    .. warning::
           This API is experimental.
    """

    def __init__(
        self,
        client: S3StorageDriverClient,
        bucket: str | Callable[[StorageDriverStoreContext, Payload], str],
        driver_name: str = "aws.s3driver",
        max_payload_size: int = 50 * 1024 * 1024,
    ):
        """Constructs the S3 driver.

        Args:
            client: An :class:`S3StorageDriverClient` implementation. Use
                :func:`temporalio.contrib.aws.s3driver.aioboto3.new_aioboto3_client` to
                wrap an aioboto3 S3 client.
            bucket: S3 bucket name, access point ARN, or a callable that
                accepts ``(StorageDriverStoreContext, Payload)`` and returns
                a bucket name. A callable allows dynamic per-payload bucket
                selection.
            driver_name: Name of this driver instance. Defaults to
                ``"aws.s3driver"``. Override when registering
                multiple S3StorageDriver instances with distinct configurations
                under the same ``temporalio.extstore.Options.drivers`` list.
            max_payload_size: Maximum serialized payload size in bytes that the
                driver will accept. Defaults to 52428800 (50 MiB). Raise this
                value if your workload requires larger payloads; lower it to
                enforce stricter limits.
        """
        if max_payload_size <= 0:
            raise ValueError("max_payload_size must be greater than zero")
        self._client = client
        self._bucket = bucket
        self._driver_name = driver_name or "aws.s3driver"
        self._max_payload_size = max_payload_size

    def name(self) -> str:
        """Return the driver instance name."""
        return self._driver_name

    def type(self) -> str:
        """Return the driver type identifier."""
        return "aws.s3driver"

    def _get_bucket(self, context: StorageDriverStoreContext, payload: Payload) -> str:
        """Resolve bucket using the configured strategy."""
        if callable(self._bucket):
            return self._bucket(context, payload)
        return self._bucket

    async def store(
        self,
        context: StorageDriverStoreContext,
        payloads: Sequence[Payload],
    ) -> list[StorageDriverClaim]:
        """Stores payloads in S3 and returns a ``temporalio.extstore.DriverClaim`` for each one.

        Payloads are keyed by their SHA-256 hash, so identical serialized bytes
        share the same S3 object. Deduplication is best-effort because the same
        Python value may serialize differently across payload converter versions
        (e.g. proto binary). The returned list is the same length as
        ``payloads``.

        Object keys exceeding 1,024 bytes fall back to a hash key scoped by
        namespace, or by endpoint for a Nexus target. Without a workflow or
        activity target, or a Nexus target with an endpoint, keys are scoped to
        the context's namespace. An empty or missing namespace uses ``"null"``.
        """
        # Build context segments from the target identity.
        match context.target:
            case StorageDriverNexusInfo(
                endpoint=endpoint, service=service, operation=operation
            ) if endpoint:
                # The caller and the handler of an operation can be in different
                # namespaces, but both know its endpoint
                scope_segment = f"/ep/{_percent_encode(endpoint)}"
                context_segments = (
                    f"/sv/{_percent_encode(service) or 'null'}"
                    f"/op/{_percent_encode(operation) or 'null'}"
                )
            case StorageDriverWorkflowInfo(
                namespace=namespace, type=wf_type, id=wf_id, run_id=wf_run_id
            ):
                scope_segment = f"/ns/{_percent_encode(namespace) or 'null'}"
                context_segments = (
                    f"/wt/{_percent_encode(wf_type) or 'null'}"
                    f"/wi/{_percent_encode(wf_id) or 'null'}"
                    f"/ri/{_percent_encode(wf_run_id) or 'null'}"
                )
            case StorageDriverActivityInfo(
                namespace=namespace, type=act_type, id=act_id, run_id=act_run_id
            ):
                scope_segment = f"/ns/{_percent_encode(namespace) or 'null'}"
                context_segments = (
                    f"/at/{_percent_encode(act_type) or 'null'}"
                    f"/ai/{_percent_encode(act_id) or 'null'}"
                    f"/ri/{_percent_encode(act_run_id) or 'null'}"
                )
            case _:
                # No target, a Nexus target without an endpoint, or a target
                # type added later
                scope_segment = f"/ns/{_percent_encode(context.namespace) or 'null'}"
                context_segments = ""

        async def _upload(payload: Payload) -> StorageDriverClaim:
            bucket = self._get_bucket(context, payload)

            payload_bytes = payload.SerializeToString()
            if len(payload_bytes) > self._max_payload_size:
                raise ValueError(
                    f"Payload size {len(payload_bytes)} bytes exceeds the configured "
                    f"max_payload_size of {self._max_payload_size} bytes"
                )

            hash_digest = hashlib.sha256(payload_bytes).hexdigest().lower()

            digest_segments = f"/d/sha256/{hash_digest}"

            key = f"v0{scope_segment}{context_segments}{digest_segments}"
            if len(key.encode("utf-8")) > 1024:
                # Keep the namespace or endpoint scope for prefix-based access policies.
                key = f"v0{scope_segment}{digest_segments}"

            try:
                if not await self._client.object_exists(bucket=bucket, key=key):
                    await self._client.put_object(
                        bucket=bucket, key=key, data=payload_bytes
                    )
            except Exception as e:
                raise RuntimeError(
                    f"S3StorageDriver store failed [bucket={bucket}, key={key}"
                    f"{_format_client_context(self._client)}]"
                ) from e

            return StorageDriverClaim(
                claim_data={
                    "bucket": bucket,
                    "key": key,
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
        """Retrieves payloads from S3 for the given ``temporalio.extstore.DriverClaim`` list."""

        async def _download(claim: StorageDriverClaim) -> Payload:
            bucket = claim.claim_data["bucket"]
            key = claim.claim_data["key"]

            try:
                payload_bytes = await self._client.get_object(bucket=bucket, key=key)
            except Exception as e:
                raise RuntimeError(
                    f"S3StorageDriver retrieve failed [bucket={bucket}, key={key}"
                    f"{_format_client_context(self._client)}]"
                ) from e

            hash_algorithm = claim.claim_data.get("hash_algorithm")
            expected_hash = claim.claim_data.get("hash_value")
            if not hash_algorithm or not expected_hash:
                raise ValueError(
                    f"S3StorageDriver claim is missing required content hash information "
                    f"[bucket={bucket}, key={key}]: "
                    f"claim_data must contain 'hash_algorithm' and 'hash_value'"
                )
            if hash_algorithm != "sha256":
                raise ValueError(
                    f"S3StorageDriver unsupported hash algorithm "
                    f"[bucket={bucket}, key={key}]: "
                    f"expected sha256, got {hash_algorithm}"
                )
            actual_hash = hashlib.sha256(payload_bytes).hexdigest().lower()
            if actual_hash != expected_hash:
                raise ValueError(
                    f"S3StorageDriver integrity check failed "
                    f"[bucket={bucket}, key={key}]: "
                    f"expected {hash_algorithm}:{expected_hash}, "
                    f"got {hash_algorithm}:{actual_hash}"
                )

            payload = Payload()
            payload.ParseFromString(payload_bytes)
            return payload

        return await _gather_with_cancellation([_download(c) for c in claims])
