"""Stream Stores, and the configuration that picks a Store for each Stream call."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING, Any, NamedTuple

import temporalio.api.enums.v1
import temporalio.api.streamservice.v1

from ._errors import StreamError

if TYPE_CHECKING:
    from temporalio.nexus.system.stream_service import StreamRef


class StreamStore(ABC):
    """Base class for a Store, which keeps the Records of Streams.

    Clients and Workers on different event loops can share a Store, and Workflow
    threads call :py:meth:`name`, so make each method concurrent-safe/thread-safe.
    A Store can receive the same create or append more than once. Handle a repeat as
    described in :py:meth:`create_stream` and :py:meth:`append_records`.

    A Workflow that replays reads its Records again and must get the same ones.
    So keep Records for as long as a Workflow History can replay them,
    and pick a long-enough retention.

    Raise :py:class:`temporalio.streams.StreamError` for Store errors. The SDK
    turns any other exception into a ``STORE_UNAVAILABLE`` error, except in an
    append of Workflow code (see :py:meth:`append_records`).

    Each method that takes a request also gets a :py:class:`StreamStoreCallContext`
    with what the call carries besides it, such as its ``rpc_metadata``.

    Only a read in Workflow code needs :py:meth:`due_watches` and
    :py:meth:`remove_watches`. A Store without them still works for all other Stream
    calls.

    A watch says that a Workflow run is waiting for a Record after a given offset. Core
    registers the watch with its last read before it completes the Workflow Task. The
    watch is due when the Stream has a Record after that offset. The Store then sends it
    to a notifier, which runs on one of the Workers and wakes the run.

    A Store with watches follows these rules:

    * A read sees the Records of each append that returned before the read started.
    * If a read with a watch and an append run at the same time, either the read returns
      the Record or the Store sends the watch. One way is that an append writes its
      Records and marks its Stream as due in one atomic step, and a read checks for a
      Record and registers the watch in one atomic step. Another way is to compare the
      offsets of the watches with their Streams periodically.
    * A new iterator of :py:meth:`due_watches` starts with the watches that are already
      due, because a watch can become due while no iterator is open.
    * The ``id``, the Stream and the offset together identify a watch. If the same run
      waits at two different offsets, keep both watches.
    * Keep a watch until :py:meth:`remove_watches` removes it, because a notifier can
      crash after it received the watch. Wait at least ``redeliver_after`` before you
      send the watch again, even on another iterator. The default is 10 seconds.
    * Two Workers can each have an iterator for the same notifier for a short time. Send
      each watch on only one of them.
    * When the notifier falls behind, take turns between the Streams. Read at most 100
      watches ahead of the notifier.
    * If the connection fails, raise an error, and the notifier opens a new iterator. If
      only some Streams are affected, keep sending the watches of the others.
    * An expired Stream doesn't make a watch due, and the Store can drop the watches of
      the Stream that aren't due. A run that waits between Workflow Tasks receives the
      error when it reads again in its next Workflow Task.

    .. warning::
        This API is experimental and subject to change.
    """

    @abstractmethod
    def name(self) -> str:
        """Return the Store name registered in :py:class:`StreamConfig`.

        Keep this name stable. The SDK uses the name saved in a
        :py:class:`temporalio.streams.StreamRef` to look up the Store. Instances
        of the same Store class can use different names.
        """
        raise NotImplementedError

    @abstractmethod
    async def create_stream(
        self,
        request: temporalio.api.streamservice.v1.CreateStreamRequest,
        *,
        request_id: str,
        context: StreamStoreCallContext,
    ) -> temporalio.api.streamservice.v1.CreateStreamResponse:
        """Create a Stream, or reuse it if the conflict policy allows that.

        A resend with the nonempty ``request_id`` that created the Stream returns
        ``created=True`` again, unless the Stream has expired.

        For an existing Stream and another request id, ``USE_EXISTING`` returns
        ``created=False``. ``FAIL`` or an unset policy raises ``ALREADY_EXISTS``.
        """
        raise NotImplementedError

    @abstractmethod
    async def append_records(
        self,
        request: temporalio.api.streamservice.v1.AppendRecordsRequest,
        *,
        request_id: str,
        context: StreamStoreCallContext,
    ) -> temporalio.api.streamservice.v1.AppendRecordsResponse:
        """Append one batch of Records from one Producer.

        Write the Records of a batch in one atomic step, as a consecutive list in
        request order. Keep each Record's body, Producer and attempt, because readers
        get them back.

        Give each Record a nonempty offset. Offsets compare as bytes, and a later
        Record has a larger offset. Never add a Record at or below an offset that a
        response already returned, because a reader that got that offset would miss
        the new Record.

        Check an append in this order:

        1. Raise ``NOT_FOUND`` for a missing Stream, or ``EXPIRED`` for an expired one.
        2. For a nonempty ``request_id`` that the Store remembers, return the saved
           response. Don't compare the Records or restart the retention.
        3. A Store that fences raises ``FENCED`` for an attempt older than the newest
           attempt of the same Producer that wrote to this Stream.
        4. For a Workflow Producer, follow the ``sequence`` rule below.
        5. Otherwise write the batch and restart the retention.

        Return the offset of the last Record in the batch, or leave it empty.

        The Store can receive the same Records again in three cases:

        * The Store retries its own request, such as during an outage. For each batch
          that it can still retry, keep the response under the ``request_id``. A
          nonempty id identifies one batch, so the Store can match it without the
          Producer or the attempt. An empty id matches no batch. A Store that doesn't
          retry a request doesn't need to keep any id.
        * Core replays a Workflow, such as on a new Worker, and again sends the Records
          that have no result in History. They have the same Producer, attempt and
          positions as in the first run, but the batches and the request ids can differ.
          So the positions identify these Records, not the ``request_id``.
        * This method raises an error for a batch of Workflow code. Core then sends the
          oldest append of the batch again. If the batch had more appends, the new batch
          has another ``request_id``.

        The Records that one Workflow Task attempt appends to a Stream have the positions
        1, 2, 3 and so on. The ``sequence`` of a request is the position of its first
        Record. For any other Producer it's 0. The SDK checks this before it calls the
        Store.

        For each attempt on a Stream, keep the positions of the first and the last
        Record that the Store wrote, and the offset of the last one. Use them to skip
        the Records that the Store already wrote, even if a replay groups them in other
        batches. For example, a Store wrote Records 1 to 3 of an attempt. Then it
        receives one of these batches:

        * For Records 4 to 5, write both.
        * For Records 2 to 5, write only 4 and 5.
        * For Records 2 to 3, write nothing and return the offset of Record 3.
        * For Records 1 to 2, write nothing and return an empty offset.
        * For Records 5 to 6, raise ``OUT_OF_SEQUENCE``, because Record 4 is missing.

        The first Record that a Store writes for an attempt can have a position above 1,
        such as after a Workflow reset. For a batch that starts before that Record, raise
        ``OUT_OF_SEQUENCE``.

        Write the Records of a batch and update these values in one atomic step. If
        the Store fails between the two, a repeat of the batch writes its Records a
        second time.

        Keep the values until the Store drops the idle Producer. A Store that fences
        can keep them for the newest attempt only, because it refuses the older ones.

        For Workflow code, Core makes one call at a time for each run and Stream.
        A call can include several appends from the same Workflow Task attempt,
        within the limits of :py:class:`StreamConfig`. After a successful call,
        Core sends the next pending appends.

        If this method raises an error, Core retries:

        * After a call with one append, Core makes the same call again, after a backoff
          or as soon as a new flush waits for the append. If a flush started to wait
          during the call, Core makes the same call again immediately.
        * After a call with several appends, Core immediately makes a call with only the
          oldest one. Once the Store wrote it, a call can have several appends again.

        For client and Activity code, the SDK encodes the Records of each append and
        then calls this method, in the order of the appends. It doesn't wait for the
        results of the calls before it, and it doesn't retry a failed call.

        Follow these rules for the calls:

        * Write the calls for one Stream in call order. The SDK starts the calls in that
          order, so the order is fixed before the first ``await`` of this method.
        * A Store can send several waiting calls in one request. It still checks each
          call for a repeat, by the request id or the positions of that call.
        * To refuse a call, raise the error for that call and continue with the calls
          after it. Write none of its Records. Don't keep its ``request_id`` or its
          positions, because Core sends the same Records again.
        * During an outage, keep the waiting calls and retry them, so that they stay
          pending until the Store responds. If the Store gave up, a call after them
          could reach the Stream first. So for an append of Workflow code, Core turns
          ``STORE_UNAVAILABLE``, and any exception that isn't a
          :py:class:`temporalio.streams.StreamError`, into ``STORE_CORRUPT``.
        * If the SDK cancels a call, don't write it, unless the Store already sent the
          request for it. When the SDK cancels several calls, it cancels the newest one
          first, so the Store doesn't write a call without the ones before it.

        A Store that doesn't batch can queue each call for its Stream before its first
        ``await``, and keep the call in that queue while it retries.
        """
        raise NotImplementedError

    @abstractmethod
    async def read_records(
        self,
        request: temporalio.api.streamservice.v1.ReadRecordsRequest,
        *,
        context: StreamStoreCallContext,
    ) -> temporalio.api.streamservice.v1.ReadRecordsResponse:
        """Read one page after ``after_offset``, in Stream order.

        * Apply ``max_records`` and ``max_bytes``. Zero means the Store's default.
          Include the first Record even if it's over ``max_bytes``, so that every
          read makes progress.
        * Return the stored bodies, Producers and attempts unchanged.
        * The caller starts its next read after the last Record of the page, or
          at the same ``after_offset`` after an empty page.
        * If no Records are there, wait until one arrives or ``wait`` ends. With
          no wait, return immediately. An empty page before the wait ends makes
          callers poll again and again.
        * If the page is empty and the request has a ``watch``, register the watch, set
          ``watched`` in the response and return immediately. Such a request has no
          ``wait``. A Store without :py:meth:`due_watches` can ignore the ``watch``.
        * Accept any offset that a response returned. Raise ``OFFSET_TOO_HIGH``
          only if ``after_offset`` is past the newest Record's offset.
        * A missing Stream raises ``NOT_FOUND``.
        """
        raise NotImplementedError

    @abstractmethod
    async def describe_stream(
        self,
        request: temporalio.api.streamservice.v1.DescribeStreamRequest,
        *,
        context: StreamStoreCallContext,
    ) -> temporalio.api.streamservice.v1.DescribeStreamResponse:
        """Return the newest Record's offset, or empty bytes for an empty Stream.

        A missing Stream raises ``NOT_FOUND``.
        """
        raise NotImplementedError

    def due_watches(
        self,
        request: temporalio.api.streamservice.v1.DueWatchesRequest,  # pyright: ignore[reportUnusedParameter]
        *,
        context: StreamStoreCallContext,  # pyright: ignore[reportUnusedParameter]
    ) -> AsyncIterator[temporalio.api.streamservice.v1.DueWatch]:
        """Return an async iterator of the due watches of one notifier.

        Follow the rules in :py:class:`StreamStore`. The iterator stays open while the
        Store is available. An async generator is the usual way to write this method.
        When the SDK stops listening, it cancels the pending wait and closes the
        generator.

        The default implementation raises ``UNSUPPORTED``.
        """
        raise _no_watches()

    async def remove_watches(
        self,
        request: temporalio.api.streamservice.v1.RemoveWatchesRequest,  # pyright: ignore[reportUnusedParameter]
        *,
        context: StreamStoreCallContext,  # pyright: ignore[reportUnusedParameter]
    ) -> temporalio.api.streamservice.v1.RemoveWatchesResponse:
        """Remove the watches that a notifier has handled. Ignore unknown watches.

        If the request has no watches, check that the Store responds and that this
        process can use :py:meth:`due_watches`. For example, it may need the permission
        to subscribe to a channel. The SDK makes this check before a Worker's first
        Workflow read from the Store, and before a Worker runs the notifier of the
        Store. A replay doesn't make it.

        The default implementation raises ``UNSUPPORTED``.
        """
        raise _no_watches()


def _no_watches() -> StreamError:
    return StreamError(
        "This Store has no due_watches, which a read in Workflow code needs",
        reason=temporalio.api.enums.v1.StreamErrorReason.STREAM_ERROR_REASON_UNSUPPORTED,
    )


@dataclass(frozen=True)
class StreamStoreCallContext:
    """What a Store call carries besides its request.

    .. warning::
        This API is experimental and subject to change.
    """

    rpc_metadata: Mapping[str, str | bytes] = field(default_factory=dict)
    """The ``rpc_metadata`` passed to the Stream call of client or Activity code.

    The client's own ``rpc_metadata`` isn't here, because it holds headers for the
    server. Calls of Workflow code have none.
    """


@dataclass(frozen=True)
class StreamSelectContext:
    """What :py:attr:`StreamConfig.store_selector` gets to pick a Store with.

    .. warning::
        This API is experimental and subject to change.
    """

    id: str
    """Id of the call's Stream."""

    namespace: str | None = None
    """Namespace of the calling client or Worker."""


@dataclass(frozen=True)
class WorkflowStreamStoreConfig:
    """Config of the Store calls that SDK Core makes for Workflow code.

    An append is pending until the Store wrote it, also after a refusal. A flush waits
    for the pending appends to its Stream. Client and Activity code don't use this
    config.

    .. warning::
        This API is experimental and subject to change.
    """

    outage_deadline: timedelta = timedelta(minutes=1)
    """Maximum time for the Store to respond to the oldest pending append of a Stream.

    When this time runs out, a flush of the Stream raises ``STORE_UNAVAILABLE``. The
    appends stay pending.

    The time restarts with each call for the oldest pending append, including a retry
    after a refusal. A flush can wait longer than this if the Store keeps responding
    within the deadline.

    Must be at least 1 millisecond. The SDK drops fractions of a millisecond.
    """

    max_pending_append_bytes: int = 64 * 1024 * 1024
    """Maximum size in bytes of the pending appends of one Workflow run to the Store.

    If other appends to the Store are pending and new ones would pass the limit, Core
    waits to send the new ones and keeps the Workflow Task open until they fit. If they
    still don't fit at the Workflow Task heartbeat, Core fails the Workflow Task with
    the cause ``WORKFLOW_TASK_FAILED_CAUSE_STREAM_FAILURE``. Workflow code can't catch
    this failure. A flush can still raise the failure of an append that Core already
    sent.

    A run with no other pending append to the Store can append past the limit. Must be
    at least one.
    """

    def __post_init__(self) -> None:
        """Check the config in the constructor.

        Raises :exc:`ValueError` for a value out of its range, and :exc:`TypeError`
        for a :py:attr:`max_pending_append_bytes` that isn't an ``int``.
        """
        if self.outage_deadline < timedelta(milliseconds=1):
            raise ValueError(
                "WorkflowStreamStoreConfig.outage_deadline must be at least "
                "1 millisecond."
            )
        pending = self.max_pending_append_bytes
        if isinstance(pending, bool) or not isinstance(pending, int):
            raise TypeError(
                "WorkflowStreamStoreConfig.max_pending_append_bytes must be an int."
            )
        if pending < 1:
            raise ValueError(
                "WorkflowStreamStoreConfig.max_pending_append_bytes must be at least "
                "one."
            )


@dataclass(frozen=True)
class StreamConfig:
    """The Stream Stores of a client and its Workers.

    The SDK checks each append against :py:attr:`max_record_bytes`,
    :py:attr:`max_batch_bytes` and :py:attr:`max_batch_records` before the Store
    gets it. In client or Activity code, an append over a limit fails the next flush
    with ``STREAM_ERROR_REASON_TOO_LARGE``. In Workflow code, it fails the Workflow Task
    with the cause ``WORKFLOW_TASK_FAILED_CAUSE_STREAM_FAILURE``, and Workflow code
    can't catch this failure.

    Workflow code uses the Stream config of the client that its Worker was created with.
    If you replace the Worker's client, only the Stream calls of Activity code change,
    so give the new client the same Stream config.

    .. warning::
        This API is experimental and subject to change.
    """

    stores: Sequence[StreamStore]
    """The Stores that Stream calls can use. Give at least one, each with its own
    nonempty :py:meth:`StreamStore.name`.

    Don't register the same storage under two Store names. Core numbers the Records that
    a Workflow Task attempt appends to a Stream, and it counts separately for each Store
    name. Two Records of one Stream could then have the same number, and the Store would
    skip the second one as a duplicate.
    """

    store_selector: Callable[[StreamSelectContext], StreamStore] | None = None
    """Pick the Store for a call whose :py:class:`temporalio.streams.StreamRef` has
    no Store name.

    Return an instance from :py:attr:`stores`. Several Stores need a selector.
    Without one, the only Store gets these calls.

    A replay of Workflow code calls the selector again, so return the same Store for
    the same call. If the Store of an append or a flush differs from the one in History,
    the replay fails.

    Clients call the selector, and Workflow code calls it on the Worker's Workflow
    threads. So make it thread-safe, and don't block or do I/O in it.
    """

    max_record_bytes: int = 1536 * 1024
    """Largest stored size of one Record in an append, including its Producer. Defaults
    to 1.5 MiB and must be at least one. This limit doesn't apply to reads.
    """

    max_batch_bytes: int = 4 * 1024 * 1024
    """Largest stored size of all the Records in one append. Defaults to 4 MiB
    and must be at least one.
    """

    max_batch_records: int = 1000
    """Largest number of Records in one append. Defaults to 1000 and must be at
    least one.
    """

    default_workflow_store_config: WorkflowStreamStoreConfig = (
        WorkflowStreamStoreConfig()
    )
    """Default config for the Store calls of Workflow code. It applies to each Store
    without an entry in :py:attr:`workflow_store_configs`.
    """

    workflow_store_configs: Mapping[str, WorkflowStreamStoreConfig] = field(
        default_factory=dict
    )
    """Configs for the Store calls of Workflow code, by Store name. Each key must be the
    name of a Store in :py:attr:`stores`. An entry replaces every value of
    :py:attr:`default_workflow_store_config` for its Store.
    """

    def __post_init__(self) -> None:
        """Check the Stores and the limits in the constructor, so that a bad config
        fails before the first Stream call.

        Raises :exc:`ValueError` for no Store, a limit below one, several Stores
        without a :py:attr:`store_selector`, an empty Store name, a name that two
        Stores share, or a Workflow Store config for a name that no Store has.
        """
        if not self.stores:
            raise ValueError("StreamConfig.stores must contain at least one Store.")
        for limit in ("max_record_bytes", "max_batch_bytes", "max_batch_records"):
            if getattr(self, limit) < 1:
                raise ValueError(
                    f"StreamConfig.{limit} must be greater than or equal to one."
                )
        if len(self.stores) > 1 and self.store_selector is None:
            raise ValueError(
                "StreamConfig.store_selector must be specified if multiple Stores "
                "are registered."
            )
        names: set[str] = set()
        for store in self.stores:
            name = store.name()
            if not name:
                raise ValueError(
                    "StreamConfig.stores contains a Store with an empty name."
                )
            if name in names:
                raise ValueError(
                    f"StreamConfig.stores contains multiple Stores with name '{name}'. "
                    "Each Store must have a unique name."
                )
            names.add(name)
        unknown = sorted(set(self.workflow_store_configs) - names)
        if unknown:
            raise ValueError(
                "StreamConfig.workflow_store_configs has a Store name that isn't in "
                f"stores: '{unknown[0]}'."
            )

    def _store(self, name: str) -> StreamStore:
        for store in self.stores:
            if store.name() == name:
                return store
        raise ValueError(f"No Stream Store found with name '{name}'")

    def _store_for(self, ref: StreamRef[Any], namespace: str) -> StreamStore:
        if ref.store:
            return self._store(ref.store)
        if self.store_selector is None:
            return self.stores[0]
        selected = self.store_selector(
            StreamSelectContext(id=ref.id, namespace=namespace)
        )
        if not any(selected is store for store in self.stores):
            raise ValueError(
                "Store returned by store_selector is not registered in StreamConfig.stores"
            )
        return selected

    def _limits(self) -> _StreamLimits:
        return _StreamLimits(
            self.max_record_bytes, self.max_batch_bytes, self.max_batch_records
        )


class _StreamLimits(NamedTuple):
    """The limits of a :py:class:`StreamConfig` that each append must meet."""

    max_record_bytes: int
    max_batch_bytes: int
    max_batch_records: int
