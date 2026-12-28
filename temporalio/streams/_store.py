"""Stream Stores, and the configuration that picks a Store for each Stream call."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING, Any, NamedTuple, TypeAlias

import temporalio.api.enums.v1
import temporalio.api.streamservice.v1

from ._errors import StreamError

if TYPE_CHECKING:
    from temporalio.nexus.system.stream_service import StreamRef

_StoreConfigMillis: TypeAlias = tuple[int, int]
"""The ``outage_deadline`` of :py:class:`WorkflowStreamStoreConfig` in milliseconds,
and its ``max_pending_append_bytes``.
"""

_StoreConfigsForCore: TypeAlias = tuple[
    _StoreConfigMillis, tuple[tuple[str, _StoreConfigMillis], ...]
]
"""The :py:attr:`StreamConfig.default_workflow_store_config`, and the
:py:attr:`StreamConfig.workflow_store_configs` by Store name, in the form that Core
takes.
"""


class StreamStore(ABC):
    """Base class for a Store, which keeps the Records of Streams.

    Clients and Workers on different event loops can share a Store, and Workflow
    threads call :py:meth:`name`, so make each method concurrent-safe/thread-safe.
    A Store can get a create or an append again, and must carry it out only once. See
    :py:meth:`create_stream` and :py:meth:`append_records`.

    A Workflow that replays reads its Records again and must get the same ones.
    So keep Records for as long as a Workflow History can replay them,
    and pick a long-enough retention.

    Raise :py:class:`temporalio.streams.StreamError` for Store errors. The SDK
    turns any other exception into a ``STORE_UNAVAILABLE`` error, except in an
    append of Workflow code (see :py:meth:`append_records`).

    Each method that takes a request also gets a :py:class:`StreamStoreCallContext`
    with what the call carries besides it, such as its ``rpc_metadata``.

    A read in Workflow code also needs :py:meth:`due_watches` and
    :py:meth:`remove_watches`. A Store without them still works for clients, for
    Activities, and for the other Stream calls of Workflow code. The two methods are
    about watches. A watch says that a Workflow run waits for the next Record of a
    Stream. The SDK leaves one with its last read before the run stops waiting in the
    Worker. A watch is due when its Stream has a Record after the offset of that read.
    The Store then sends it to a notifier, which is a loop in one of the Workers that
    wakes the run.

    A Store with watches follows these rules:

    * No lost wake: a read that keeps a watch and an append can't miss each other.
      Either the read returns the Record, or the Store sends the watch. One way is that
      an append writes its Records and marks its Stream as due in one atomic step, and a
      read checks for a Record and writes the watch in one atomic step. Another way is
      that the Store compares the offsets of the watches with their Streams on a timer.
    * A read finds the Records of each append that returned before the read started.
    * A watch can become due while no iterator of :py:meth:`due_watches` is open. So a
      new iterator first returns each watch that is already due.
    * The ``id``, the Stream and the offset together identify a watch. If the same run
      leaves a watch with a later offset, keep both.
    * Keep a watch until a :py:meth:`remove_watches` request has it, because a notifier
      can crash after it received the watch. Wait for the ``redeliver_after`` of the
      request before you send the watch again, also on another iterator. If the request
      has none, wait for 10 seconds.
    * Two Workers can each have an iterator for the same notifier for a short time. Send
      a watch on only one of them.
    * If more watches are due than the notifier takes, the Streams take turns. Don't
      read more than 100 watches ahead of the notifier.
    * If the Store loses its connection, raise an error, and the notifier opens a new
      iterator. If only one Stream or a part of the storage service fails, still send
      the watches of the others.
    * When a Stream expires, the Store can drop its watches that aren't due. An expiry
      makes no watch due. So a run that waits for a Record of the Stream gets the refusal
      of its read only in its next Workflow Task.

    .. warning::
        This API is experimental and subject to change.
    """

    @abstractmethod
    def name(self) -> str:
        """Return the Store name registered in :py:class:`StreamConfig`.

        A :py:class:`temporalio.streams.StreamRef` keeps this name, and later calls
        find the Store by it, so never change it. Two instances of one Store class
        can have different names.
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

        1. A missing Stream raises ``NOT_FOUND``, and an expired one ``EXPIRED``.
        2. If the Store remembers a batch with the same nonempty ``request_id``, return
           the response of that batch. Don't compare the Records or restart the
           retention.
        3. A Store that fences raises ``FENCED`` for an attempt older than the latest
           attempt that the Producer wrote with in this Stream.
        4. For a Workflow Producer, follow the ``sequence`` rule below.
        5. Otherwise write the batch and restart the retention.

        Return the offset of the last Record in the batch, or leave it empty.

        A Store gets the same Records a second time in three cases:

        * The Store sends its own request again, such as through an outage. The
          ``request_id`` identifies the batch. Remember the request ids of the batches
          that the Store can still send again, with their responses. A Store that never
          sends a request again needs none.
        * After a replay, such as on a new Worker, Core again sends the Records that have
          no result in History. They have the same Producer, attempt and positions
          as in the first run, but a replay can group them in other batches.
          This can be long after the first try, so the positions identify the Records,
          not the ``request_id``.
        * If this method raises an error for a batch of Workflow code, Core sends the
          Records of the oldest append in the batch again. If the batch had more
          appends, the new batch has another ``request_id``.

        No other caller sends an append again. An empty request id matches no batch. A
        nonempty one identifies one batch, so a Store can match it without the Producer
        or the attempt.

        The Records that one Workflow Task attempt appends to a Stream have the positions
        1, 2, 3 and so on. The ``sequence`` of a request is the position of its first
        Record. For any other Producer it's 0. The SDK checks this before it calls the
        Store.

        For each attempt on a Stream, keep the positions of the first and the last Record
        that the Store wrote, and the offset of the last one. So the Store writes each
        Record one time, also when it gets the Record again in another batch. For
        example, a Store wrote Records 1 to 3 of an attempt. Then it gets one of these
        batches:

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

        In Workflow code, Core makes one call at a time for the appends of a run to a
        Stream. It makes the next call after the Store wrote the Records of the call. A
        call can have the Records of several appends of one Workflow Task attempt, within
        the limits of the :py:class:`StreamConfig`.

        If a call with one append raises an error, Core makes the same call again, after
        a backoff or at the next flush of the Stream. If a call with several appends
        raises an error, Core immediately makes a call with only the oldest append. If
        that error is ``TOO_LARGE``, Core then makes a separate call for each append of
        the run to the Stream.

        In client or Activity code, the SDK calls this method for each append
        immediately, without waiting for the results of the calls before it. It doesn't
        make a call again after an error.

        A Store handles these cases:

        * Order: write the calls for one Stream in the order of the calls. The SDK
          starts the calls in that order, so the order is fixed before the first
          ``await`` of this method.
        * Batching: a Store can send several waiting calls in one request. It still
          recognizes a repeat of each call by its own request id or positions.
        * Refusal: raise the refusal for one call, and continue with the calls after it.
          Write none of its Records. Keep nothing about the refused call, not its
          ``request_id`` and not its positions, because Core sends the same Records
          again.
        * Outage: keep the waiting calls and retry them, so that they stay pending
          until the Store responds. If the Store gave up instead, the calls after them
          could reach the Stream first. So Workflow code gets ``STORE_CORRUPT``
          for an append that raises ``STORE_UNAVAILABLE`` or an exception that
          isn't a :py:class:`temporalio.streams.StreamError`.
        * Drop: if the SDK cancels a call, don't write it, unless the Store already
          sent the request for it. When the SDK drops several calls, it cancels the
          newest call first, so the Store doesn't write a call without the ones before
          it.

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
        * If no Records are there and the request has a ``watch``, keep the watch, set
          ``watched`` in the response and return immediately. Such a read has no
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
        """Return the due watches of one notifier, as they become due.

        See the rules in :py:class:`StreamStore`. An async generator is the usual way to
        write this method. The iterator doesn't end while the Store works. When the SDK
        stops waiting, it cancels the wait for the next watch, and closes the generator.

        The default raises ``UNSUPPORTED``.
        """
        raise _no_watches()

    async def remove_watches(
        self,
        request: temporalio.api.streamservice.v1.RemoveWatchesRequest,  # pyright: ignore[reportUnusedParameter]
        *,
        context: StreamStoreCallContext,  # pyright: ignore[reportUnusedParameter]
    ) -> temporalio.api.streamservice.v1.RemoveWatchesResponse:
        """Remove the watches that a notifier handled.

        Ignore a watch that the Store doesn't have. If the request has no watch, check
        that the Store responds, and that this process has what :py:meth:`due_watches`
        needs, such as the right to subscribe to a channel. The SDK makes this call before
        the first read of Workflow code in a Worker, and before a Worker runs the
        notifier.

        The default raises ``UNSUPPORTED``.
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
    """How long the oldest pending append of a Stream can have no response before a
    flush of the Stream raises ``STORE_UNAVAILABLE``. The appends stay pending.

    The time restarts when the Store writes the oldest pending append, so a slow Store
    that keeps writing doesn't reach the deadline. It also restarts when Core sends a
    refused append again. Core takes whole milliseconds and drops the rest. Must be at
    least 1 millisecond.
    """

    max_pending_append_bytes: int = 64 * 1024 * 1024
    """Most bytes of Records that a Workflow run can have in pending appends to the
    Store. If other appends to the Store are pending and new ones would pass the limit,
    Core holds the new ones and keeps the Workflow Task open until they fit. If they
    don't fit by the Workflow Task heartbeat, Core fails the Workflow Task with the cause
    ``WORKFLOW_TASK_FAILED_CAUSE_STREAM_FAILURE``, and Workflow code gets no error.

    A flush can still raise the failure of an append that Core sent before it held the
    new ones. A run with no other pending append to the Store can append past the limit.
    Must be at least one.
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

    def _millis(self) -> _StoreConfigMillis:
        return (
            self.outage_deadline // timedelta(milliseconds=1),
            self.max_pending_append_bytes,
        )


@dataclass(frozen=True)
class StreamConfig:
    """The Stream Stores of a client and its Workers.

    The SDK checks each append against :py:attr:`max_record_bytes`,
    :py:attr:`max_batch_bytes` and :py:attr:`max_batch_records` before the Store
    gets it. In client or Activity code, an append over one of them fails the next flush
    with ``STREAM_ERROR_REASON_TOO_LARGE``. In Workflow code, it fails the Workflow Task
    with the cause ``WORKFLOW_TASK_FAILED_CAUSE_STREAM_FAILURE``, and Workflow code gets
    no error.

    For the Stream calls of Workflow code, a Worker keeps the Stream config of the
    client that it was created with. If you replace the Worker's client, only the Stream
    calls of Activity code change, so give the new client the same Stream config.

    .. warning::
        This API is experimental and subject to change.
    """

    stores: Sequence[StreamStore]
    """The Stores that Stream calls can use. Give at least one, each with its own
    nonempty :py:meth:`StreamStore.name`.

    Don't give two Stores that write to the same place. The SDK counts the Records that
    a Workflow Task appends to a Stream per Store name. An append through one name could
    then look like a repeat of an append through the other, and the Store wouldn't write
    it.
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
    """Largest stored size of one Record in an append, its Producer included. Defaults
    to 1.5 MiB and must be at least one. A read has no such limit.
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
    """How a Worker makes the Store calls of Workflow code, for each Store with no
    entry in :py:attr:`workflow_store_configs`.
    """

    workflow_store_configs: Mapping[str, WorkflowStreamStoreConfig] = field(
        default_factory=dict
    )
    """How a Worker makes the Store calls of Workflow code, by Store name. An entry
    replaces :py:attr:`default_workflow_store_config` as a whole for its Store, and its
    name must be the name of a Store in :py:attr:`stores`.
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

    def _workflow_store_configs_for_core(self) -> _StoreConfigsForCore:
        return self.default_workflow_store_config._millis(), tuple(
            (name, config._millis())
            for name, config in self.workflow_store_configs.items()
        )


class _StreamLimits(NamedTuple):
    """The limits of a :py:class:`StreamConfig` that each append must meet."""

    max_record_bytes: int
    max_batch_bytes: int
    max_batch_records: int
