"""Streams, and the Stores that keep their Records.

A Stream is an ordered list of Records that code appends to and reads. Temporal
doesn't keep the Records. A Store does: a :py:class:`StreamStore` subclass that
wraps a streaming service or database.
A client and its Workers find the configured Stores in :py:class:`StreamConfig`.

The rules of :py:class:`StreamStore` use these ideas:

* A **Producer** is the writer of a batch: a client, a Workflow Task or an
  Activity. Retries share the Producer of their Workflow Task or Activity.
  The Store keeps the Producer of each Record, so readers can tell who wrote it.
* An **attempt** is one try via a Producer. A Workflow Task or an Activity that
  fails runs again as a later attempt of the same Producer. The Records of the
  failed attempt stay in the Stream, and readers can use the attempt to skip or
  replace them.
* A **request id** identifies one create or append call. If the Store receives an id
  that it remembers, it returns the saved result and writes nothing.
* A **sequence** is the position of the first Record in a batch. Core numbers the
  Records that a Workflow Task attempt appends to a Stream as 1, 2, 3 and so on. A
  replay can group the Records into different batches, so the Store uses their positions
  to skip the ones that it already wrote.
* **Fencing** is optional. A Store that fences refuses a write once a later
  attempt of the same Producer has written to that Stream, so a stale attempt
  can't add Records after its retry did.
* An **offset** is the place of a Record in its Stream. Offsets are
  sorted in Stream order. A reader passes the last offset it got, and gets the
  Records after it (exclusive).
* A **watch** says that a Workflow run waits for the next Record of a Stream. When the
  Record comes, the Store sends the watch to a **notifier**, which wakes the run.

.. warning::
    This package is experimental and subject to change.
"""

# BEGIN GENERATED NEXUS SYSTEM EXPORTS
from temporalio.nexus.system.stream_service import (
    Producer,
    StreamRef,
)
from temporalio.nexus.system.stream_service.client import (
    Stream,
    StreamServiceClientExtension,
)

# END GENERATED NEXUS SYSTEM EXPORTS
from ._errors import StreamError
from ._producer import current_producer
from ._store import (
    StreamConfig,
    StreamSelectContext,
    StreamStore,
    StreamStoreCallContext,
    WorkflowStreamStoreConfig,
)

__all__ = [
    "StreamConfig",
    "StreamError",
    "StreamSelectContext",
    "StreamStore",
    "StreamStoreCallContext",
    "WorkflowStreamStoreConfig",
    "current_producer",
    # BEGIN GENERATED NEXUS SYSTEM __ALL__
    "Producer",
    "Stream",
    "StreamRef",
    "StreamServiceClientExtension",
    # END GENERATED NEXUS SYSTEM __ALL__
]
