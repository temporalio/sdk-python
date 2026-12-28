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
* A **request id** marks one create or append call. A call that is sent again has
  the same request id. If the Store still remembers that id, it returns the first
  result and writes nothing.
* A **sequence** is the position of the first Record of a batch among the Records that
  its Workflow Task attempt appends to a Stream. A replay can send Records again long
  after the first try, and in other batches. The Store recognizes each Record by its
  position, and writes it one time.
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
