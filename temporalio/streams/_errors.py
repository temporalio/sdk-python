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
    Store itself (``STORE_CORRUPT``). ``UNSUPPORTED`` means that the Store or the caller
    can't handle the request. ``UNSPECIFIED`` means that this SDK doesn't know the
    reason. A retry rarely helps with these errors, so check the cause first.

    In Workflow code, a flush raises the refusal of the oldest pending append of the
    Stream. If the Store doesn't respond to that append within the ``outage_deadline``
    of :py:class:`temporalio.streams.WorkflowStreamStoreConfig`, the flush raises
    ``STREAM_ERROR_REASON_STORE_UNAVAILABLE``. The appends stay pending in both cases.
    After a refusal, fix the cause and flush again. During an outage, flush again after
    a Timer. If Workflow code appends the values again, the Store writes the Records
    twice. A Store outage during a create or a describe raises :exc:`RuntimeError`
    instead.

    ``STREAM_ERROR_REASON_OUT_OF_SEQUENCE`` means that the Store refused a batch of
    Workflow code because of its position. The batch leaves a gap after the last Record
    that the Store wrote for the Workflow Task attempt, or it starts before the first
    one. For example, the Store wrote Records 2 to 4. It refuses a batch that starts at
    Record 6, because Record 5 is missing, and a batch that starts at Record 1.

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
