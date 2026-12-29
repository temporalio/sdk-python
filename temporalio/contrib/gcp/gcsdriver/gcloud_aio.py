"""Gcloud-aio-storage adapter for the GCS storage driver client.

.. warning::
    This API is experimental.
"""

from __future__ import annotations

import asyncio
import logging
import math
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, TypeVar

from aiohttp import ClientConnectionError, ClientPayloadError, ClientResponseError
from gcloud.aio.storage import Storage

from temporalio.contrib.gcp.gcsdriver._client import GCSStorageDriverClient

logger = logging.getLogger(__name__)

_T = TypeVar("_T")

# Transient HTTP status codes recommended for retry by GCS:
# https://cloud.google.com/storage/docs/retry-strategy
_RETRYABLE_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504})


@dataclass(frozen=True)
class GcloudAioRetryConfig:
    """Retry and timeout configuration for :func:`new_gcloud_aio_client`.

    Field names and interval types mirror :class:`temporalio.common.RetryPolicy`.

    .. warning::
        This API is experimental.
    """

    initial_interval: timedelta = timedelta(seconds=1)
    """Backoff interval for the first retry. Default 1s."""

    backoff_coefficient: float = 2.0
    """Coefficient to multiply previous backoff interval by to get new
    interval. Default 2.0.
    """

    maximum_interval: timedelta | None = timedelta(seconds=16)
    """Maximum backoff interval between retries. Default 16s. If ``None``,
    defaults to ``100 * initial_interval``.
    """

    maximum_attempts: int = 5
    """Maximum number of attempts per GCS operation, including the initial
    attempt. Set to ``1`` to disable retries. Default 5.
    """

    request_timeout: timedelta | None = None
    """Optional per-request timeout for metadata and download calls. When
    ``None``, uses the ``gcloud-aio-storage`` default.
    """

    upload_timeout: timedelta | None = None
    """Optional per-request timeout for upload calls. When ``None``, uses the
    ``gcloud-aio-storage`` default.
    """

    def __post_init__(self) -> None:
        """Validate retry and timeout bounds."""
        if self.maximum_attempts < 1:
            raise ValueError("maximum_attempts must be at least 1")
        if self.initial_interval.total_seconds() < 0:
            raise ValueError("initial_interval cannot be negative")
        if self.backoff_coefficient < 1:
            raise ValueError("backoff_coefficient cannot be less than 1")
        if self.maximum_interval is not None:
            if self.maximum_interval.total_seconds() < 0:
                raise ValueError("maximum_interval cannot be negative")
            if self.maximum_interval < self.initial_interval:
                raise ValueError(
                    "maximum_interval cannot be less than initial_interval"
                )
        if (
            self.request_timeout is not None
            and self.request_timeout.total_seconds() <= 0
        ):
            raise ValueError("request_timeout must be greater than zero")
        if self.upload_timeout is not None and self.upload_timeout.total_seconds() <= 0:
            raise ValueError("upload_timeout must be greater than zero")


def _is_retryable_error(err: Exception) -> bool:
    """Return ``True`` for transient GCS or network errors safe to retry."""
    if isinstance(err, ClientResponseError):
        return err.status in _RETRYABLE_STATUS_CODES
    return isinstance(err, (ClientConnectionError, ClientPayloadError, TimeoutError))


class _GcloudAioStorageDriverClient(GCSStorageDriverClient):
    """Adapter for an application-owned gcloud-aio-storage client."""

    def __init__(
        self,
        client: Storage,
        retry_config: GcloudAioRetryConfig | None = None,
    ) -> None:
        """Wrap the async storage client."""
        self._client = client
        self._retry_config = retry_config or GcloudAioRetryConfig()

    async def _with_retry(
        self, operation_name: str, func: Callable[[], Awaitable[_T]]
    ) -> _T:
        """Execute an async GCS operation with bounded exponential backoff and jitter."""
        max_interval = (
            self._retry_config.maximum_interval
            if self._retry_config.maximum_interval is not None
            else self._retry_config.initial_interval * 100
        )
        delay = self._retry_config.initial_interval.total_seconds()
        max_delay = max_interval.total_seconds()
        for attempt in range(1, self._retry_config.maximum_attempts + 1):
            try:
                return await func()
            except Exception as err:
                if (
                    attempt >= self._retry_config.maximum_attempts
                    or not _is_retryable_error(err)
                ):
                    raise
                capped_delay = min(delay, max_delay)
                sleep_seconds = random.uniform(0, capped_delay)
                logger.warning(
                    "Transient GCS error during %s (attempt %d/%d), "
                    "retrying in %.2fs: %s",
                    operation_name,
                    attempt,
                    self._retry_config.maximum_attempts,
                    sleep_seconds,
                    err,
                )
                await asyncio.sleep(sleep_seconds)
                delay = min(
                    delay * self._retry_config.backoff_coefficient,
                    max_delay,
                )
        raise AssertionError("unreachable")  # pragma: no cover

    async def object_exists(self, *, bucket: str, object_name: str) -> bool:
        """Check existence via object metadata."""
        kwargs: dict[str, Any] = {}
        if self._retry_config.request_timeout is not None:
            kwargs["timeout"] = math.ceil(
                self._retry_config.request_timeout.total_seconds()
            )
        try:
            await self._with_retry(
                "download_metadata",
                lambda: self._client.download_metadata(bucket, object_name, **kwargs),
            )
            return True
        except ClientResponseError as err:
            if err.status == 404:
                return False
            raise

    async def put_object(self, *, bucket: str, object_name: str, data: bytes) -> None:
        """Upload bytes using conditional object creation."""
        kwargs: dict[str, Any] = {
            "content_type": "application/octet-stream",
            "parameters": {"ifGenerationMatch": "0"},
            "force_resumable_upload": False,
        }
        if self._retry_config.upload_timeout is not None:
            kwargs["timeout"] = math.ceil(
                self._retry_config.upload_timeout.total_seconds()
            )
        try:
            await self._with_retry(
                "upload",
                lambda: self._client.upload(bucket, object_name, data, **kwargs),
            )
        except ClientResponseError as err:
            # Another writer may create the content-addressed object after our check.
            if err.status == 412:
                return
            raise

    async def get_object(self, *, bucket: str, object_name: str) -> bytes:
        """Download the object's bytes."""
        kwargs: dict[str, Any] = {}
        if self._retry_config.request_timeout is not None:
            kwargs["timeout"] = math.ceil(
                self._retry_config.request_timeout.total_seconds()
            )
        return await self._with_retry(
            "download",
            lambda: self._client.download(bucket, object_name, **kwargs),
        )


def new_gcloud_aio_client(
    client: Storage,
    *,
    retry_config: GcloudAioRetryConfig | None = None,
) -> GCSStorageDriverClient:
    """Create a GCS storage driver client from a gcloud-aio-storage client.

    Args:
        client: An application-owned ``gcloud.aio.storage.Storage`` client. Keep
            it open until all Temporal clients and workers using it have stopped.
        retry_config: Optional retry and timeout configuration for transient GCS
            errors. Uses :class:`GcloudAioRetryConfig` defaults when omitted.

    .. warning::
        This API is experimental.
    """
    return _GcloudAioStorageDriverClient(client, retry_config=retry_config)
