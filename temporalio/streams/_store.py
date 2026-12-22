"""Stream Stores, and the configuration that picks a Store for each Stream call."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING, Any, NamedTuple, TypeAlias

import temporalio.api.streamservice.v1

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
    Make create and append idempotent for the request ids, because callers resend them.

    A Workflow that replays reads its Records again and must get the same ones.
    So keep Records for as long as a Workflow History can replay them,
    and pick a long-enough retention.

    Raise :py:class:`temporalio.streams.StreamError` for Store errors. The SDK
    turns any other exception into a ``STORE_UNAVAILABLE`` error, except in an
    append of Workflow code (see :py:meth:`append_records`).

    Each method that takes a request also gets a :py:class:`StreamStoreCallContext`
    with what the call carries besides it, such as its ``rpc_metadata``.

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

        Write the whole batch, or none of it, as a consecutive list of Records in
        request order. Keep each Record's body, Producer and attempt, because readers
        get them back.

        Give each Record a nonempty offset. Offsets compare as bytes, and a later
        Record has a larger offset. Never add a Record at or below an offset that a
        response already returned, because a reader that got that offset would miss
        the new Record.

        A resend has the same Producer, attempt and nonempty ``request_id``.
        Remember every request id of every attempt of a Workflow Producer, until the
        Store drops the idle Producer. After one Worker replaced another, the new
        Worker can send any append of an attempt again. For any other Producer, keep
        a recent window of request ids, at least the one of its last batch. For a
        resend that the Store remembers, return the last offset of the first write
        (don't write again). An empty or forgotten request id makes a new write.

        A Store that fences raises ``FENCED`` for an attempt older than the latest
        attempt that the Producer wrote with in this Stream, except for a remembered
        resend. It may forget the request ids of an older attempt once a later attempt
        writes. A missing Stream raises ``NOT_FOUND``.

        Return the offset of the last Record in the batch, or leave it empty.

        The SDK calls this method for each append as soon as the append arrives, and
        it doesn't wait for the answer to one call before it makes the next one. It
        doesn't retry a call, and it takes an error as the refusal of that append. So
        a Store handles these cases:

        * Order: write the calls for one Stream in the order of the calls. The SDK
          starts the calls in that order, so the order is fixed before the first
          ``await`` of this method.
        * Batching: a Store can send several waiting calls in one request. It still
          recognizes a resend of each call by its own request id, because a later
          Worker can send the same appends again in other groups.
        * Refusal: raise the refusal for one call, and go on with the calls after it.
        * Outage: keep the waiting calls and retry them, so that they stay pending
          until the Store answers. If the Store gave up instead, the later calls
          could reach the Stream first. So Workflow code gets ``STORE_CORRUPT``
          for an append that raises ``STORE_UNAVAILABLE`` or an exception that
          isn't a :py:class:`temporalio.streams.StreamError`.
        * Drop: if the SDK cancels a call, don't write it, unless the request for it
          already went out. When the SDK drops several calls, it cancels the newest
          call first, so the Store doesn't write a later call without the earlier
          ones.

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
    """How long a flush in Workflow code waits for a Store, and how many bytes of
    appends wait for it.

    SDK Core makes the Store calls of Workflow code. It calls the Store for each
    append immediately, and the Store retries an append through an outage. Core
    keeps each pending append until the Store returns its result, and drops the
    ones still pending when the Workflow ends. A flush returns once each append
    before it has a result. If the oldest pending append of the flush's Stream has
    been the oldest for :py:attr:`outage_deadline`, the flush raises
    ``STORE_UNAVAILABLE``, and the appends stay pending.

    Client and Activity code don't use this config. Their appends wait for the Store
    until it answers, and a caller stops the wait when it cancels the flush.

    Core gets the deadline in whole milliseconds, so it drops any part below 1
    millisecond.

    .. warning::
        This API is experimental and subject to change.
    """

    outage_deadline: timedelta = timedelta(minutes=1)
    """How long the oldest pending append of a Stream can stay the oldest before a
    flush that waits for it raises ``STORE_UNAVAILABLE``. An append becomes the
    oldest at its call if no earlier append of the run to the Stream is pending, or
    else once the last earlier one has a result. So a slow Store that makes progress
    doesn't hit it. Must be at least 1 millisecond.
    """

    max_pending_append_bytes: int = 64 * 1024 * 1024
    """Most bytes of Records that a Workflow run can have in appends to the Store
    that have no result yet. If other appends to the Store are pending and new ones
    would pass the limit, Core holds the new ones and keeps the Workflow Task open
    until they fit. If they don't fit by the Workflow Task heartbeat, Core fails the
    Workflow Task, and Workflow code gets no error. A run with no other pending
    append to the Store can append past the limit. Must be at least one.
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
    gets it, and raises ``STREAM_ERROR_REASON_TOO_LARGE`` for any violation.

    A Worker keeps the Stream config of the client that it was created with for the
    Stream calls of Workflow code. A client that replaces the Worker's client changes
    only the Stream calls of Activity code, so give it the same Stream config.

    .. warning::
        This API is experimental and subject to change.
    """

    stores: Sequence[StreamStore]
    """The Stores that Stream calls can use. Give at least one, each with its own
    nonempty :py:meth:`StreamStore.name`.
    """

    store_selector: Callable[[StreamSelectContext], StreamStore] | None = None
    """Pick the Store for a call whose :py:class:`temporalio.streams.StreamRef` has
    no Store name.

    Return an instance from :py:attr:`stores`. Several Stores need a selector.
    Without one, the only Store gets these calls.

    A replay of Workflow code calls the selector again. So return the same Store
    for the same call. Clients and Workflow code both call the selector, Workflow
    code on the Worker's Workflow threads, so make it thread-safe, and don't block
    or do I/O in it. Replayed appends fail if the selected Store differs from
    History.
    """

    max_record_bytes: int = 1536 * 1024
    """Largest stored size of one Record, its Producer included, for an append or
    a live Workflow read. Defaults to 1.5 MiB and must be at least one.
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
                "StreamConfig.workflow_store_configs names a Store that isn't in "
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
            for name, config in sorted(self.workflow_store_configs.items())
        )


class _StreamLimits(NamedTuple):
    """The limits of a :py:class:`StreamConfig` that each append must meet."""

    max_record_bytes: int
    max_batch_bytes: int
    max_batch_records: int
