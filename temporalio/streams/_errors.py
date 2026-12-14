"""The error of a failed Stream call."""

from __future__ import annotations

import functools
from typing import Any

import temporalio.api.enums.v1
import temporalio.api.stream.v1
from temporalio.exceptions import ApplicationError


class StreamError(ApplicationError):
    """Error raised when a Stream call fails.

    Client, Activity and Workflow code all get this error, and
    :py:attr:`reason` contains the failure reason. Only
    ``STREAM_ERROR_REASON_STORE_UNAVAILABLE`` is retryable: the Store failed or
    didn't answer, so another try can succeed. Each other reason is about
    the request (``INVALID_ARGUMENT``, ``TOO_LARGE``), the Stream (such as
    ``NOT_FOUND``, ``FENCED`` or ``OFFSET_TOO_HIGH``) or the Store itself
    (``STORE_CORRUPT``). ``UNSUPPORTED`` means that the Store or the caller can't
    handle the request, and ``UNSPECIFIED`` is there for a reason that this SDK
    doesn't support (yet). A blind retry rarely helps with those, so the caller
    decides what to do.

    Workflow code never gets ``STREAM_ERROR_REASON_STORE_UNAVAILABLE``. Core fails
    the Workflow Task for an outage during an append or a read, and a create or a
    describe raises :exc:`RuntimeError`.

    .. warning::
        This API is experimental and subject to change.
    """

    def __init__(
        self,
        message: str,
        *,
        reason: temporalio.api.enums.v1.StreamErrorReason.ValueType,
    ) -> None:
        """Initialize a Stream error."""
        reasons = temporalio.api.enums.v1.StreamErrorReason
        super().__init__(
            message,
            temporalio.api.stream.v1.StreamErrorDetails(reason=reason),
            type="stream_"
            + reasons.Name(reason).removeprefix("STREAM_ERROR_REASON_").lower(),
            non_retryable=reason != reasons.STREAM_ERROR_REASON_STORE_UNAVAILABLE,
        )
        self._reason = reason

    @property
    def reason(self) -> temporalio.api.enums.v1.StreamErrorReason.ValueType:
        """Why the Stream call failed."""
        return self._reason

    def __reduce__(self) -> Any:
        """Return the parts that ``copy`` and ``pickle`` build the error from."""
        # The default rebuilds the error from `args` alone, which has no "reason".
        _, *rest = tuple(super().__reduce__())
        return functools.partial(type(self), reason=self._reason), *rest
