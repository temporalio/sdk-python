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

_StoreConfigMillis: TypeAlias = tuple[int, int, int, int]
"""The ``retry_initial_interval``, ``retry_max_interval`` and ``try_deadline`` of
:py:class:`WorkflowStreamStoreConfig` in milliseconds, and its
``max_concurrent_requests``.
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
    turns any other exception into a ``STORE_UNAVAILABLE`` error.

    Each method that takes a request also gets a :py:class:`StreamStoreCallContext`
    with what the call carries besides it, such as its ``rpc_metadata``.

    .. warning::
        This API is experimental and subject to change.
    """

    @abstractmethod
    def name(self) -> str:
        """Return the Store name registered in :py:class:`StreamConfig`.

        A ``StreamRef`` keeps this name, and later calls find the Store by it, so
        never change it. Two instances of one Store class can have different
        names.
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
        Keep the recent request ids of each Producer, at least the one of its last
        batch. For a resend that the Store remembers, return the offsets of the
        first write (don't write again). An empty or forgotten request id makes a new
        write.

        A Store that fences raises ``FENCED`` for an attempt older than the latest
        attempt that the Producer wrote with in this Stream, except for a remembered
        resend. A missing Stream raises ``NOT_FOUND``.

        Return the offsets of the first and last Records in the batch.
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
    """How a Worker retries the Store calls of Workflow code, and how many requests it
    has in flight to a Store.

    SDK Core makes the Store calls of Workflow code and applies this config to each
    Store separately. It retries a call while the Store raises ``STORE_UNAVAILABLE``
    or doesn't answer within :py:attr:`try_deadline`. If a call is still retrying when
    its Workflow Task heartbeats, Core fails the task, and the server retries the task
    later. Client and Activity code make one try per call, so this config doesn't
    apply to them.

    Core gets each duration in whole milliseconds, so it drops any part below 1
    millisecond.

    .. warning::
        This API is experimental and subject to change.
    """

    retry_initial_interval: timedelta = timedelta(milliseconds=100)
    """Wait after the first failed try. Each later wait doubles, up to
    :py:attr:`retry_max_interval`, and varies by up to 20%. Must be at least 1
    millisecond and at most :py:attr:`retry_max_interval`.
    """

    retry_max_interval: timedelta = timedelta(seconds=2)
    """Longest wait between tries, before the variation."""

    try_deadline: timedelta = timedelta(seconds=5)
    """How long each try waits for the Store. Must be at least 1 millisecond."""

    max_concurrent_requests: int = 100
    """The most requests that a Worker has in flight to the Store at once. A call
    over the limit waits for a free slot. A read that waits for a Record keeps its
    request in flight for its wait, so leave room for those reads. Must be at least
    one.
    """

    def __post_init__(self) -> None:
        """Check the config in the constructor.

        Raises :exc:`ValueError` for a value out of its range, and :exc:`TypeError`
        for a :py:attr:`max_concurrent_requests` that isn't an ``int``.
        """
        millisecond = timedelta(milliseconds=1)
        if not millisecond <= self.retry_initial_interval <= self.retry_max_interval:
            raise ValueError(
                "WorkflowStreamStoreConfig.retry_initial_interval must be at least "
                "1 millisecond and at most retry_max_interval."
            )
        if self.try_deadline < millisecond:
            raise ValueError(
                "WorkflowStreamStoreConfig.try_deadline must be at least 1 millisecond."
            )
        requests = self.max_concurrent_requests
        if isinstance(requests, bool) or not isinstance(requests, int):
            raise TypeError(
                "WorkflowStreamStoreConfig.max_concurrent_requests must be an int."
            )
        if requests < 1:
            raise ValueError(
                "WorkflowStreamStoreConfig.max_concurrent_requests must be at least "
                "one."
            )

    def _millis(self) -> _StoreConfigMillis:
        millisecond = timedelta(milliseconds=1)
        return (
            self.retry_initial_interval // millisecond,
            self.retry_max_interval // millisecond,
            self.try_deadline // millisecond,
            self.max_concurrent_requests,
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
    """Pick the Store for a call whose ``StreamRef`` has no Store name.

    Return an instance from :py:attr:`stores`. Several Stores need a selector.
    Without one, the only Store gets these calls.

    A replay of Workflow code calls the selector again. So return the same Store
    for the same call. Clients and Workflow code both call the selector, Workflow
    code on the Worker's Workflow threads, so make it thread-safe, and don't block
    or do I/O in it. Replayed appends and reads fail if the selected Store differs
    from History.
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
