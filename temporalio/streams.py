"""Stream Store contracts and configuration."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Sequence
from dataclasses import dataclass

import temporalio.api.sdk.v1
import temporalio.api.streamservice.v1


class StreamStore(ABC):
    """Base class for a Store that keeps Stream Records.

    Methods must be thread-safe and safe for concurrent calls. Create and append
    calls must be idempotent for the request ids that the Store keeps.

    Keep Records immutable for as long as a Workflow History can replay them.
    Choose a retention policy that covers that period, including Workflow resets.
    If Records have expired, raise :py:class:`temporalio.exceptions.StreamError`
    with ``STREAM_ERROR_REASON_EXPIRED`` from
    :py:attr:`temporalio.api.enums.v1.StreamErrorReason`.

    Use :py:class:`temporalio.exceptions.StreamError` for Store errors. These docs
    omit the ``STREAM_ERROR_REASON_`` prefix from reason names. Other exceptions
    become ``STORE_UNAVAILABLE`` errors.

    .. warning::
        This API is experimental and subject to change.
    """

    @abstractmethod
    def name(self) -> str:
        """Return the Store name registered in :py:class:`StreamConfig`.

        The name must remain stable. Separate instances of one Store class can
        use different names.
        """
        raise NotImplementedError

    @abstractmethod
    async def create_stream(
        self,
        request: temporalio.api.streamservice.v1.CreateStreamRequest,
        *,
        request_id: str,
    ) -> temporalio.api.streamservice.v1.CreateStreamResponse:
        """Create a Stream, or reuse it if the conflict policy permits.

        Repeated calls with the original nonempty ``request_id`` return
        ``created=True``, unless the Stream has expired.

        For an existing Stream with another request id, ``USE_EXISTING`` returns
        ``created=False``. ``FAIL`` or an unset policy raises ``ALREADY_EXISTS``.
        """
        raise NotImplementedError

    @abstractmethod
    async def append_records(
        self,
        request: temporalio.api.streamservice.v1.AppendRecordsRequest,
        *,
        request_id: str,
    ) -> temporalio.api.streamservice.v1.AppendRecordsResponse:
        """Append one batch of Records from one Producer.

        Write the batch atomically, with contiguous Records in request order.
        Preserve each Record's body, Producer and attempt when it is read back.

        Give each Record a nonempty offset of at most 1,024 bytes. Offsets compare
        lexicographically as bytes, and a later Record has a larger offset. Never
        add a Record at or below an offset that a response already returned.

        A resend has the same Producer, attempt and nonempty ``request_id``.
        Keep recent request ids for each Producer, including at least its last
        batch. Return the original offsets for a remembered resend, without
        duplicating Records. An empty or forgotten request id permits a new write.

        Fencing is optional. A Store that fences rejects an attempt older than the
        Producer's latest writer attempt with ``FENCED``, except for a remembered
        resend. Missing Streams fail with ``NOT_FOUND``.

        Return the offsets of the first and last Records in the batch.
        """
        raise NotImplementedError

    @abstractmethod
    async def read_records(
        self, request: temporalio.api.streamservice.v1.ReadRecordsRequest
    ) -> temporalio.api.streamservice.v1.ReadRecordsResponse:
        """Read one page after ``after_offset``, in Stream order.

        * Apply ``max_records`` and ``max_bytes``. Zero uses the Store's default.
          Include the first Record even if it exceeds ``max_bytes``.
        * Return the stored bodies, Producers and attempts unchanged.
        * The next read starts after the last returned Record. An empty page
          leaves ``after_offset`` unchanged.
        * If no Records are available, wait until one arrives or ``wait`` expires.
          An unset wait returns immediately. Returning an empty page before the
          wait expires can cause callers to poll repeatedly.
        * Accept any offset returned by a response. Raise ``OFFSET_TOO_HIGH`` only
          if ``after_offset`` exceeds the newest Record's offset.
        * Missing Streams fail with ``NOT_FOUND``.
        """
        raise NotImplementedError

    @abstractmethod
    async def describe_stream(
        self, request: temporalio.api.streamservice.v1.DescribeStreamRequest
    ) -> temporalio.api.streamservice.v1.DescribeStreamResponse:
        """Return the newest Record's offset, or empty bytes for an empty Stream.

        Missing Streams fail with ``NOT_FOUND``.
        """
        raise NotImplementedError


@dataclass(frozen=True)
class StreamSelectContext:
    """Context passed to :py:attr:`StreamConfig.store_selector` calls.

    .. warning::
        This API is experimental and subject to change.
    """

    id: str
    """Id of the call's Stream."""

    namespace: str | None = None
    """Namespace of the calling client or Worker."""


@dataclass(frozen=True)
class StreamConfig:
    """Stream Stores shared by a client and its Workers.

    Appends that exceed :py:attr:`max_record_bytes`, :py:attr:`max_batch_bytes`
    or :py:attr:`max_batch_records` fail with ``STREAM_ERROR_REASON_TOO_LARGE``
    before reaching the Store. ``rpc_metadata`` has no effect on Store calls.

    Workers read this configuration at startup. A replacement client must use
    the same Store names and limits.

    .. warning::
        This API is experimental and subject to change.
    """

    stores: Sequence[StreamStore]
    """Stores available for Stream calls. At least one is required, and each
    needs a unique, nonempty :py:meth:`StreamStore.name`.
    """

    store_selector: Callable[[StreamSelectContext], StreamStore] | None = None
    """Select the Store for a call whose ``StreamRef`` has no Store name.

    Return an instance from :py:attr:`stores`. A selector is required with
    multiple Stores. Without one, the sole Store handles these calls.

    Workflow calls can invoke the selector on replay. Return the same Store for
    the same call. The selector must be safe across threads and must not block
    or perform I/O. Replayed appends and reads fail if the selected Store
    differs from History.
    """

    max_record_bytes: int = 1536 * 1024
    """Maximum stored Record size for an append or a live Workflow read.

    Includes its Producer. Defaults to 1.5 MiB and must be at least one.
    """

    max_batch_bytes: int = 4 * 1024 * 1024
    """Maximum total stored size of the Records in one append. Defaults to 4 MiB
    and must be at least one.
    """

    max_batch_records: int = 1000
    """Maximum number of Records in one append. Defaults to 1000 and must be at
    least one.
    """

    def __post_init__(self) -> None:
        """Validate the Stores and the limits.

        Raises :exc:`ValueError` for no Store, a limit below one, several Stores
        without a :py:attr:`store_selector`, an empty Store name, or a duplicate
        name.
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

    def _store(self, name: str) -> StreamStore:
        for store in self.stores:
            if store.name() == name:
                return store
        raise ValueError(f"No Stream Store found with name '{name}'")

    def _store_for(
        self, ref: temporalio.api.sdk.v1.StreamRef, namespace: str
    ) -> StreamStore:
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

    def _limits(self) -> tuple[int, int, int]:
        return self.max_record_bytes, self.max_batch_bytes, self.max_batch_records
