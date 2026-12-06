"""The Producer of a Stream write.

.. warning::
    This module is experimental and subject to change.
"""

from __future__ import annotations

import temporalio.activity
import temporalio.api.stream.v1
import temporalio.converter
import temporalio.nexus.system._support
import temporalio.nexus.system.stream_service


def current_producer() -> temporalio.nexus.system.stream_service.Producer:
    """Return the Producer of the running Activity attempt.

    Appends in that attempt use it by default. To resume work as the same Producer
    in a later attempt, store it, such as in heartbeat details, and restore it with
    :py:func:`as_producer`.

    For an Activity of a Workflow, the Producer has the Activity id and the id of
    its ``ActivityTaskScheduled`` event, so a later Activity that reuses the
    Activity id is a separate Producer. A Local Activity keeps the identity of its
    original schedule across retries, including retries after a Workflow timer.

    Raises:
        RuntimeError: The caller isn't in an Activity, or Core didn't give a
            Local Activity its scheduling data.

    .. warning::
        This API is experimental and subject to change.
    """
    return temporalio.nexus.system._support.activity_producer(
        temporalio.activity.info()
    )


def as_producer(value: object) -> temporalio.nexus.system.stream_service.Producer:
    """Restore a Producer that code stored, such as in heartbeat details.

    The default data converter returns a stored Producer as its proto message,
    because the value has no type hint.

    Raises:
        TypeError: ``value`` is neither a Producer nor its proto message.

    .. warning::
        This API is experimental and subject to change.
    """
    if isinstance(value, temporalio.nexus.system.stream_service.Producer):
        return value
    if not isinstance(value, temporalio.api.stream.v1.Producer):
        raise TypeError(f"Expected a Producer, got {type(value).__name__}")
    converter = temporalio.converter.DataConverter.default
    return temporalio.nexus.system._support.model_from_proto(
        value,
        temporalio.nexus.system.stream_service.Producer,
        converter.payload_converter,
        converter.failure_converter,
    )
