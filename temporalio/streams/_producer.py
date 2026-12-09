"""The Producer of a Stream write.

.. warning::
    This module is experimental and subject to change.
"""

from __future__ import annotations

import temporalio.activity
import temporalio.nexus.system._support
import temporalio.nexus.system.stream_service


def current_producer() -> temporalio.nexus.system.stream_service.Producer:
    """Return the Producer of the running Activity attempt.

    Appends in that attempt use it by default. To keep this Producer in a later
    attempt, store it, such as in heartbeat details, and pass it as the
    ``producer`` of each append.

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
