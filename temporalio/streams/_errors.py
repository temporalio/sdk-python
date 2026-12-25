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
    ``NOT_FOUND``, ``FENCED``, ``OUT_OF_SEQUENCE`` or ``OFFSET_TOO_HIGH``) or the
    Store itself (``STORE_CORRUPT``). ``UNSUPPORTED`` means that the Store or the
    caller can't handle the request, and ``UNSPECIFIED`` is there for a reason that
    this SDK doesn't support (yet). A blind retry rarely helps with those, so the
    caller decides what to do.

    In Workflow code, a flush raises the refusal of the oldest pending append of the
    Stream. It raises ``STREAM_ERROR_REASON_STORE_UNAVAILABLE`` if the Store has no
    response for that append within the ``outage_deadline`` of
    :py:class:`temporalio.streams.WorkflowStreamStoreConfig`. The appends stay pending
    in both cases. Flush again after the cause of a refusal is gone, or after a Timer
    for an outage. If Workflow code appends again, the Store writes the Records twice.
    A Store outage during a create or a describe raises :exc:`RuntimeError` instead.

    ``STREAM_ERROR_REASON_OUT_OF_SEQUENCE`` is about a batch of Workflow code that
    leaves a gap after the last Record that the Store wrote for its Workflow Task
    attempt, or that starts before the first one. For example, the Store wrote Records
    2 to 4, and the batch starts at Record 6 or at Record 1. The Store didn't write the
    batch.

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
