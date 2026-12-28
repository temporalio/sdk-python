"""Tests of the memory Stream Store."""

import asyncio
import collections
import random
from collections.abc import Awaitable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

import pytest
from google.protobuf.duration_pb2 import Duration
from google.protobuf.message import Message
from google.protobuf.timestamp_pb2 import Timestamp

import temporalio.api.common.v1
import temporalio.api.enums.v1
import temporalio.api.stream.v1
import temporalio.api.streamservice.v1
import temporalio.client._stream_store
import temporalio.streams
import temporalio.testing
from tests.helpers.streams import FaultStore, failure_note, run_with_virtual_clock

_NOT_FOUND = temporalio.api.enums.v1.StreamErrorReason.STREAM_ERROR_REASON_NOT_FOUND
_EXPIRED = temporalio.api.enums.v1.StreamErrorReason.STREAM_ERROR_REASON_EXPIRED
_FENCED = temporalio.api.enums.v1.StreamErrorReason.STREAM_ERROR_REASON_FENCED
_OUT_OF_SEQUENCE = (
    temporalio.api.enums.v1.StreamErrorReason.STREAM_ERROR_REASON_OUT_OF_SEQUENCE
)
_CALL = temporalio.streams.StreamStoreCallContext()

# The attempts of each attempt message, earliest first. Where a later attempt wins on
# one field, its fields after that one are lower. So a Store that compares the fields
# in another order gets a different answer, and the test catches it.
_TASKS = [
    temporalio.api.stream.v1.WorkflowTaskAttempt(started_event_id=3, attempt=2),
    temporalio.api.stream.v1.WorkflowTaskAttempt(
        started_event_id=3, attempt=2, started_time=Timestamp(seconds=9)
    ),
    temporalio.api.stream.v1.WorkflowTaskAttempt(
        started_event_id=3, attempt=3, started_time=Timestamp(seconds=1)
    ),
    temporalio.api.stream.v1.WorkflowTaskAttempt(started_event_id=5, attempt=1),
]
_ATTEMPTS: dict[type[Message], list[Any]] = {
    temporalio.api.stream.v1.WorkflowTaskAttempt: _TASKS,
    temporalio.api.stream.v1.LocalActivityAttempt: [
        temporalio.api.stream.v1.LocalActivityAttempt(task=_TASKS[0], attempt=2),
        temporalio.api.stream.v1.LocalActivityAttempt(task=_TASKS[0], attempt=3),
        temporalio.api.stream.v1.LocalActivityAttempt(task=_TASKS[1], attempt=1),
        temporalio.api.stream.v1.LocalActivityAttempt(task=_TASKS[3], attempt=1),
    ],
    temporalio.api.stream.v1.ActivityAttempt: [
        temporalio.api.stream.v1.ActivityAttempt(
            attempt_scheduled_time=Timestamp(seconds=4, nanos=7), attempt=2
        ),
        temporalio.api.stream.v1.ActivityAttempt(
            attempt_scheduled_time=Timestamp(seconds=4, nanos=7), attempt=3
        ),
        temporalio.api.stream.v1.ActivityAttempt(
            attempt_scheduled_time=Timestamp(seconds=4, nanos=8), attempt=1
        ),
        temporalio.api.stream.v1.ActivityAttempt(
            attempt_scheduled_time=Timestamp(seconds=5), attempt=1
        ),
    ],
}


@dataclass(frozen=True)
class _Writer:
    """A random Producer, with the values that a Store tells Producers and attempts
    apart by."""

    producer: temporalio.api.stream.v1.Producer
    ids: tuple[str | int, ...]
    """The kind and each id of the Producer."""
    rank: int
    """The rank of the attempt among the Producer's attempts. Higher is later."""


def _writer(rng: random.Random, same: _Writer | None = None) -> _Writer:
    """Return a new Producer, or the Producer of ``same``, with a random attempt."""
    producer = temporalio.api.stream.v1.Producer()
    if same:
        producer.CopyFrom(same.producer)
    name = (
        str(same.ids[0])
        if same
        else rng.choice(
            list(temporalio.api.stream.v1.Producer.DESCRIPTOR.fields_by_name)
        )
    )
    kind = getattr(producer, name)
    kind.SetInParent()
    ids: list[str | int] = [name]
    for id_field in kind.DESCRIPTOR.fields:
        # A number id, such as the scheduled event id of an Activity, can be zero.
        values = {id_field.TYPE_STRING: "aab", id_field.TYPE_INT64: [0, 0, 5]}
        if id_field.type in values:
            if not same:
                setattr(kind, id_field.name, rng.choice(values[id_field.type]))
            ids.append(getattr(kind, id_field.name))
    rank = 0
    if attempt := kind.DESCRIPTOR.fields_by_name.get("attempt"):
        attempts = _ATTEMPTS[type(getattr(kind, attempt.name))]
        rank = rng.randrange(len(attempts))
        getattr(kind, attempt.name).CopyFrom(attempts[rank])
    return _Writer(producer, tuple(ids), rank)


@dataclass
class _ModelStream:
    request_id: str
    records: list[temporalio.api.stream.v1.StreamRecord] = field(default_factory=list)
    origins: list[tuple[_Writer, int]] = field(default_factory=list)
    """The writer of each Record, and its position in the Workflow Task attempt or 0."""

    def fenced(self, writer: _Writer) -> bool:
        return any(
            other.ids == writer.ids and other.rank > writer.rank
            for other, _ in self.origins
        )


@dataclass
class _Model:
    """A plain model of the ``StreamStore`` rules. It keeps every write, and gives
    the answer that a Store must give."""

    fence: bool
    streams: dict[str, _ModelStream] = field(default_factory=dict)

    def create(
        self,
        request: temporalio.api.streamservice.v1.CreateStreamRequest,
        request_id: str,
    ) -> Any:
        stream = self.streams.get(request.stream_id)
        if stream is None:
            self.streams[request.stream_id] = _ModelStream(request_id)
            return temporalio.api.streamservice.v1.CreateStreamResponse(created=True)
        if request_id and request_id == stream.request_id:
            return temporalio.api.streamservice.v1.CreateStreamResponse(created=True)
        use_existing = temporalio.api.enums.v1.StreamIdConflictPolicy.STREAM_ID_CONFLICT_POLICY_USE_EXISTING
        if request.id_conflict_policy == use_existing:
            return temporalio.api.streamservice.v1.CreateStreamResponse()
        return (
            temporalio.api.enums.v1.StreamErrorReason.STREAM_ERROR_REASON_ALREADY_EXISTS
        )

    def append(
        self,
        request: temporalio.api.streamservice.v1.AppendRecordsRequest,
        writer: _Writer,
    ) -> Any:
        stream = self.streams.get(request.stream_id)
        if stream is None:
            return _NOT_FOUND
        if self.fence and stream.fenced(writer):
            return _FENCED
        sequence = request.sequence
        written = {
            position: record.offset
            for (other, position), record in zip(stream.origins, stream.records)
            if position and other == writer
        }
        if written and not {sequence - 1, sequence} & written.keys():
            return _OUT_OF_SEQUENCE
        response = temporalio.api.streamservice.v1.AppendRecordsResponse()
        for at, record in enumerate(request.records):
            position = sequence + at if sequence else 0
            if position in written:
                # Only the last Record of the attempt has an offset that a Store keeps.
                last = position == max(written)
                response.last_offset = written[position] if last else b""
                continue
            offset = (len(stream.records) + 1).to_bytes(8, "big")
            response.last_offset = offset
            stream.records.append(
                temporalio.api.stream.v1.StreamRecord(
                    producer=request.producer, body=record.body, offset=offset
                )
            )
            stream.origins.append((writer, position))
        return response

    def read(self, request: temporalio.api.streamservice.v1.ReadRecordsRequest) -> Any:
        stream = self.streams.get(request.stream_id)
        if stream is None:
            return _NOT_FOUND
        start = int.from_bytes(request.after_offset, "big")
        if start > len(stream.records):
            return temporalio.api.enums.v1.StreamErrorReason.STREAM_ERROR_REASON_OFFSET_TOO_HIGH
        records = stream.records[start:][: request.max_records or None]
        return temporalio.api.streamservice.v1.ReadRecordsResponse(records=records)


_OPERATIONS = ["create", "append", "again", "read"]
_WEIGHTS = [3, 10, 6, 4]


async def _answer(call: Awaitable[Message]) -> Any:
    """Return the response of a Store call, or the reason of its refusal."""
    try:
        return await call
    except temporalio.streams.StreamError as err:
        return err.reason


async def test_workflow_attempt_fencing_is_scoped_to_each_task() -> None:
    store = temporalio.testing.MemoryStreamStore(fence=True)
    await store.create_stream(
        temporalio.api.streamservice.v1.CreateStreamRequest(stream_id="s"),
        request_id="",
        context=_CALL,
    )

    async def append(
        task_id: int, started: int, attempt: int, sequence: int
    ) -> temporalio.api.streamservice.v1.AppendRecordsResponse:
        request = temporalio.api.streamservice.v1.AppendRecordsRequest(
            stream_id="s",
            records=[
                temporalio.api.stream.v1.AppendRecord(
                    body=temporalio.api.common.v1.Payload()
                )
            ],
            sequence=sequence,
        )
        producer = request.producer.workflow
        producer.namespace, producer.workflow_id, producer.run_id = "ns", "wf", "run"
        producer.workflow_task_id = task_id
        producer.attempt.started_event_id = started
        producer.attempt.attempt = attempt
        return await store.append_records(request, request_id="", context=_CALL)

    await append(0, 11, 2, 1)
    await append(11, 19, 1, 1)
    # A late write of the first task competes only with that task's attempts, so the
    # second task doesn't fence it.
    await append(0, 11, 2, 2)
    assert await _answer(append(0, 3, 1, 1)) == _FENCED


async def test_the_memory_store_keeps_the_rules_of_a_stream_store() -> None:
    for seed in range(150):
        with failure_note(f"seed {seed}"):
            await _store_script(random.Random(seed))


async def _store_script(rng: random.Random) -> None:
    model = _Model(fence=rng.random() < 0.5)
    store = temporalio.testing.MemoryStreamStore(fence=model.fence)
    appends: list[
        tuple[temporalio.api.streamservice.v1.AppendRecordsRequest, _Writer]
    ] = []
    # Core counts the Records of each Workflow Task attempt to each Stream, also the
    # ones that never reach the Store.
    issued: collections.Counter[tuple[str, tuple[str | int, ...], int]] = (
        collections.Counter()
    )
    writers: list[_Writer] = []
    # The SDK makes concurrent appends, so the appends between two other calls run as
    # tasks, in the order of their calls. Some are cancelled before they start.
    started: list[tuple[asyncio.Task[Any], Any, Message]] = []

    async def settle() -> None:
        await asyncio.gather(*(task for task, _, _ in started), return_exceptions=True)
        for task, expected, request in started:
            answer = "cancelled" if task.cancelled() else await _answer(task)
            assert answer == expected, f"{request}"
        started.clear()

    for step in range(50):
        stream_id = rng.choice("xy")
        # Most writes come from another attempt of a Producer that the script already has.
        writer = _writer(
            rng, rng.choice(writers) if rng.random() < 0.7 * bool(writers) else None
        )
        writers.append(writer)
        request: Message
        match rng.choices(_OPERATIONS, _WEIGHTS)[0]:
            case "create":
                request = temporalio.api.streamservice.v1.CreateStreamRequest(
                    stream_id=stream_id,
                    id_conflict_policy=rng.choice(
                        list(temporalio.api.enums.v1.StreamIdConflictPolicy.values())
                    ),
                )
                request_id = rng.choice(["", "r1", "r2"])
                await settle()
                expected = model.create(request, request_id)
                answer = await _answer(
                    store.create_stream(request, request_id=request_id, context=_CALL)
                )
            case "append" | "again" as op:
                # An attempt often appends to one Stream several times in a row.
                if appends and rng.random() < 0.5:
                    stream_id, writer = appends[-1][0].stream_id, appends[-1][1]
                request = temporalio.api.streamservice.v1.AppendRecordsRequest(
                    stream_id=stream_id, producer=writer.producer
                )
                if op == "again" and appends:
                    # A late or a repeated try has the Producer, the attempt and the
                    # sequence of an earlier append. A replay can group the Records in
                    # another way, so the number of Records can differ.
                    earlier, writer = rng.choice(appends)
                    request.CopyFrom(earlier)
                    del request.records[:]
                # The SDK refuses a batch with no Record before a Store gets it.
                count = rng.randrange(1, 5)
                if not request.sequence and writer.ids[0] == "workflow":
                    attempt = (stream_id, writer.ids, writer.rank)
                    request.sequence = issued[attempt] + 1
                    issued[attempt] += count
                for at in range(count):
                    position = request.sequence + at if request.sequence else 0
                    body = temporalio.api.common.v1.Payload(
                        data=bytes([position, rng.randrange(256)])
                    )
                    request.records.append(
                        temporalio.api.stream.v1.AppendRecord(body=body)
                    )
                appends.append((request, writer))
                # The memory Store doesn't use the request id of an append, so each one
                # has the same id.
                task = asyncio.ensure_future(
                    store.append_records(request, request_id="r", context=_CALL)
                )
                if rng.random() < 0.2:
                    task.cancel()
                    started.append((task, "cancelled", request))
                else:
                    started.append((task, model.append(request, writer), request))
                continue
            case _:
                request = temporalio.api.streamservice.v1.ReadRecordsRequest(
                    stream_id=stream_id,
                    after_offset=rng.choice(
                        [b"", *(i.to_bytes(8, "big") for i in range(1, 9))]
                    ),
                    max_records=rng.randrange(4),
                )
                await settle()
                expected = model.read(request)
                answer = await _answer(store.read_records(request, context=_CALL))
        assert answer == expected, f"step {step}: {request}"
    await settle()
    # A Stream has each Record of a Workflow Task attempt once, with none missing
    # between two of them.
    for stream_id in model.streams:
        everything = temporalio.api.streamservice.v1.ReadRecordsRequest(
            stream_id=stream_id
        )
        written: dict[bytes, list[int]] = collections.defaultdict(list)
        for record in (await store.read_records(everything, context=_CALL)).records:
            position, _ = record.body.data
            if position:
                written[record.producer.SerializeToString()].append(position)
        for positions in written.values():
            first = positions[0]
            assert positions == list(range(first, first + len(positions)))


async def test_the_memory_store_writes_each_record_once_in_any_grouping() -> None:
    for seed in range(150):
        rng = random.Random(seed)
        store = temporalio.testing.MemoryStreamStore()
        await store.create_stream(
            temporalio.api.streamservice.v1.CreateStreamRequest(stream_id="s"),
            request_id="",
            context=_CALL,
        )
        # After a Workflow reset, the first Record can have a position above 1.
        first = rng.randrange(1, 4)
        end = first + rng.randrange(20)
        written = first - 1
        with failure_note(f"seed {seed}"):
            while written < end:
                # A batch can repeat Records and have new ones, but it leaves no gap.
                start = rng.randrange(first, written + 2)
                last = rng.randrange(start, end + 1)
                request = temporalio.api.streamservice.v1.AppendRecordsRequest(
                    stream_id="s",
                    sequence=start,
                    records=[
                        temporalio.api.stream.v1.AppendRecord(
                            body=temporalio.api.common.v1.Payload(data=bytes([at]))
                        )
                        for at in range(start, last + 1)
                    ],
                )
                request.producer.workflow.SetInParent()
                await store.append_records(request, request_id="", context=_CALL)
                written = max(written, last)
            everything = temporalio.api.streamservice.v1.ReadRecordsRequest(
                stream_id="s"
            )
            page = await store.read_records(everything, context=_CALL)
            positions = [record.body.data[0] for record in page.records]
            assert positions == list(range(first, end + 1))


def _streams(retention: int = 1) -> temporalio.testing.MemoryStreamStore:
    return temporalio.testing.MemoryStreamStore(retention=timedelta(seconds=retention))


_S = "s"


def _client_append() -> temporalio.api.streamservice.v1.AppendRecordsRequest:
    request = temporalio.api.streamservice.v1.AppendRecordsRequest(
        stream_id=_S, records=[temporalio.api.stream.v1.AppendRecord()]
    )
    request.producer.client.SetInParent()
    return request


def test_a_stream_expires_after_its_retention_from_its_create_or_last_write() -> None:
    async def script(rng: random.Random) -> None:
        loop = asyncio.get_running_loop()
        retention = rng.randrange(1, 50)
        streams = _streams(retention)
        await streams.create_stream(
            temporalio.api.streamservice.v1.CreateStreamRequest(stream_id=_S),
            request_id="c",
            context=_CALL,
        )
        expires_at = loop.time() + retention
        # Each append is the next one of a Workflow Task attempt, or its last one again.
        # The Store wrote the last one before, so the retention doesn't restart.
        appended = 0
        for step in range(12):
            await asyncio.sleep(rng.randrange(40))
            expired = loop.time() >= expires_at
            match rng.choice(["append", "append", "read", "describe", "create"]):
                case "append":
                    request = _client_append()
                    request.producer.workflow.SetInParent()
                    request.sequence = max(1, appended + rng.randrange(2))
                    append = streams.append_records(
                        request, request_id="", context=_CALL
                    )
                    answer = await _answer(append)
                    expected: Any = (
                        temporalio.api.streamservice.v1.AppendRecordsResponse
                    )
                    if not expired and request.sequence > appended:
                        expires_at = loop.time() + retention
                        appended = request.sequence
                case "read":
                    read = temporalio.api.streamservice.v1.ReadRecordsRequest(
                        stream_id=_S
                    )
                    answer = await _answer(streams.read_records(read, context=_CALL))
                    expected = temporalio.api.streamservice.v1.ReadRecordsResponse
                case "describe":
                    describe = temporalio.api.streamservice.v1.DescribeStreamRequest(
                        stream_id=_S
                    )
                    answer = await _answer(
                        streams.describe_stream(describe, context=_CALL)
                    )
                    expected = temporalio.api.streamservice.v1.DescribeStreamResponse
                case _:
                    use_existing = temporalio.api.enums.v1.StreamIdConflictPolicy.STREAM_ID_CONFLICT_POLICY_USE_EXISTING
                    create = temporalio.api.streamservice.v1.CreateStreamRequest(
                        stream_id=_S, id_conflict_policy=use_existing
                    )
                    answer = await _answer(
                        streams.create_stream(
                            create, request_id=rng.choice("cd"), context=_CALL
                        )
                    )
                    expected = temporalio.api.streamservice.v1.CreateStreamResponse
            if expired:
                expected = _EXPIRED
            assert answer == expected or type(answer) is expected, (
                f"step {step}: {answer} at {loop.time()}"
            )

    for seed in range(200):
        with failure_note(f"seed {seed}"):
            run_with_virtual_clock(script(random.Random(seed)))


@pytest.mark.parametrize(
    "wait,write_in,answered_at,outcome",
    [
        (5, 3, 3, "record"),
        (5, 7, 5, "empty"),
        (5, None, 5, "empty"),
        (20, None, 10, "expired"),
        (10, None, 10, "expired"),
    ],
)
def test_a_read_waits_for_a_write_its_timeout_or_expiry(
    wait: int, write_in: int | None, answered_at: int, outcome: str
) -> None:
    async def script() -> None:
        loop = asyncio.get_running_loop()
        streams = _streams(retention=10)
        await streams.create_stream(
            temporalio.api.streamservice.v1.CreateStreamRequest(stream_id=_S),
            request_id="",
            context=_CALL,
        )
        first = await streams.append_records(
            _client_append(), request_id="", context=_CALL
        )
        request = temporalio.api.streamservice.v1.ReadRecordsRequest(
            stream_id=_S, after_offset=first.last_offset, wait=Duration(seconds=wait)
        )

        async def read() -> tuple[float, Any]:
            response = await _answer(streams.read_records(request, context=_CALL))
            return loop.time(), response

        reader = asyncio.create_task(read())
        if write_in is not None:
            await asyncio.sleep(write_in)
            await streams.append_records(_client_append(), request_id="", context=_CALL)
        ended, page = await reader
        assert ended == answered_at
        if outcome == "expired":
            assert page == _EXPIRED
        elif outcome == "empty":
            assert page == temporalio.api.streamservice.v1.ReadRecordsResponse()
        else:
            [record] = page.records
            assert record.offset > first.last_offset

    run_with_virtual_clock(script())


@dataclass
class _Reader:
    """A Workflow run that reads one Stream."""

    id: str
    stream_id: str
    notifier: str
    offset: bytes = b""
    parked: bool = False
    """Whether the run left a watch and waits for its notifier."""


@dataclass
class _WatchScript:
    """Runs that park with a watch, and Workers that each run a notifier, in a random
    order of steps.
    """

    rng: random.Random
    workers: asyncio.TaskGroup
    store: temporalio.testing.MemoryStreamStore = field(
        default_factory=temporalio.testing.MemoryStreamStore
    )
    readers: dict[str, _Reader] = field(default_factory=dict)
    last_offsets: dict[str, bytes] = field(default_factory=dict)
    open: list[
        tuple[str, asyncio.Task[None], list[temporalio.api.streamservice.v1.DueWatch]]
    ] = field(default_factory=list)
    """The notifier of each open iterator, with its task and the watches that it
    received and didn't handle yet."""
    sent_at: dict[bytes, float] = field(default_factory=dict)
    kept: dict[bytes, temporalio.api.streamservice.v1.DueWatch] = field(
        default_factory=dict
    )
    """Each watch that a read left and that nobody removed."""
    repeated: int = 0
    lost: int = 0
    """The number of watches that a Worker had when it crashed."""
    redeliver_after: int | None = field(init=False)
    """In seconds. ``None`` leaves the time to the Store."""

    def __post_init__(self) -> None:
        self.redeliver_after = self.rng.choice([None, 4])

    async def append(self, stream_id: str) -> None:
        request = _client_append()
        request.stream_id = stream_id
        response = await self.store.append_records(
            request, request_id="", context=_CALL
        )
        self.last_offsets[stream_id] = response.last_offset

    async def read(self, reader: _Reader) -> None:
        request = temporalio.api.streamservice.v1.ReadRecordsRequest(
            stream_id=reader.stream_id,
            after_offset=reader.offset,
            max_records=self.rng.randrange(3),
            watch=temporalio.api.streamservice.v1.StreamWatch(
                id=reader.id, notifier=reader.notifier
            ),
        )
        page = await self.store.read_records(request, context=_CALL)
        assert page.watched != bool(page.records)
        if page.records:
            reader.offset = page.records[-1].offset
        else:
            watch = temporalio.api.streamservice.v1.DueWatch(
                id=reader.id, stream_id=reader.stream_id, after_offset=reader.offset
            )
            self.kept[watch.SerializeToString()] = watch
        reader.parked = page.watched

    def open_iterator(self, notifier: str) -> None:
        received: list[temporalio.api.streamservice.v1.DueWatch] = []

        async def receive() -> None:
            request = temporalio.api.streamservice.v1.DueWatchesRequest(
                notifier=notifier
            )
            if self.redeliver_after:
                request.redeliver_after.FromSeconds(self.redeliver_after)
            async for watch in self.store.due_watches(request, context=_CALL):
                assert self.readers[watch.id].notifier == notifier
                assert self.last_offsets[watch.stream_id] > watch.after_offset
                now, key = asyncio.get_running_loop().time(), watch.SerializeToString()
                if key in self.sent_at:
                    assert now - self.sent_at[key] >= (self.redeliver_after or 10)
                    self.repeated += 1
                self.sent_at[key] = now
                received.append(watch)

        self.open.append((notifier, self.workers.create_task(receive()), received))

    def check_sent(self) -> None:
        """Check that an open iterator doesn't keep a due watch back."""
        notifiers = {notifier for notifier, _, _ in self.open}
        for key, watch in self.kept.items():
            last_offset = self.last_offsets.get(watch.stream_id, b"")
            if (
                self.readers[watch.id].notifier in notifiers
                and last_offset > watch.after_offset
            ):
                assert key in self.sent_at

    async def handle(self) -> None:
        notifier, _, received = self.rng.choice(self.open)
        for watch in received:
            self.readers[watch.id].parked = False
            self.kept.pop(watch.SerializeToString(), None)
        request = temporalio.api.streamservice.v1.RemoveWatchesRequest(
            notifier=notifier, watches=received
        )
        received.clear()
        await self.store.remove_watches(request, context=_CALL)

    def crash(self) -> None:
        at = self.rng.randrange(len(self.open))
        _, worker, received = self.open.pop(at)
        worker.cancel()
        self.lost += len(received)


def test_a_run_that_leaves_a_watch_misses_no_record() -> None:
    async def script(rng: random.Random) -> tuple[int, int]:
        async with asyncio.TaskGroup() as workers:
            runs = _WatchScript(rng, workers)
            for stream_id in "xy":
                await runs.store.create_stream(
                    temporalio.api.streamservice.v1.CreateStreamRequest(
                        stream_id=stream_id
                    ),
                    request_id="",
                    context=_CALL,
                )
            for reader in [
                _Reader("a", "x", "n"),
                _Reader("b", "x", "n"),
                _Reader("c", "y", "n"),
                _Reader("d", "x", "m"),
            ]:
                runs.readers[reader.id] = reader
            for _ in range(80):
                match rng.choice(["append", "read", "read", "open", "work", "time"]):
                    case "append":
                        await runs.append(rng.choice("xy"))
                    case "read":
                        reader = rng.choice(list(runs.readers.values()))
                        # Another Worker can have the same run and read while the watch
                        # of the first one is still there.
                        if not reader.parked or rng.random() < 0.3:
                            await runs.read(reader)
                    case "open" if len(runs.open) < 3:
                        runs.open_iterator(rng.choice("nm"))
                    case "work" if runs.open:
                        if rng.random() < 0.3:
                            runs.crash()
                        else:
                            await runs.handle()
                    case _:
                        # The clock is virtual, so this only gives the iterators their turn.
                        await asyncio.sleep(rng.randrange(1, 6))
                        runs.check_sent()
            # No Worker crashes any more, and each notifier has one.
            while runs.open:
                runs.crash()
            for _ in range(3):
                for reader in runs.readers.values():
                    while not reader.parked:
                        await runs.read(reader)
                for notifier in "nm":
                    runs.open_iterator(notifier)
                    await asyncio.sleep(11)
                    await runs.handle()
                    runs.crash()
            for reader in runs.readers.values():
                assert reader.parked
                assert reader.offset == runs.last_offsets.get(reader.stream_id, b"")
        return runs.repeated, runs.lost

    repeated = lost = 0
    for seed in range(200):
        with failure_note(f"seed {seed}"):
            seed_repeated, seed_lost = run_with_virtual_clock(
                script(random.Random(seed))
            )
        repeated += seed_repeated
        lost += seed_lost
    # The rules are easy to keep if no Worker crashes with a watch.
    assert repeated and lost


async def test_a_dropped_store_call_never_reaches_the_store() -> None:
    store = FaultStore()

    def on_task(_task: asyncio.Task[Any]) -> None:
        raise asyncio.CancelledError

    request = _client_append().SerializeToString()
    with pytest.raises(asyncio.CancelledError):
        await temporalio.client._stream_store._StoreCaller(store).append_records(
            request, "id", on_task
        )
    assert not store.calls


async def test_a_store_call_of_workflow_code_has_no_rpc_metadata() -> None:
    store = FaultStore()
    await store.memory.create_stream(
        temporalio.api.streamservice.v1.CreateStreamRequest(stream_id=_S),
        request_id="",
        context=_CALL,
    )
    await temporalio.client._stream_store._StoreCaller(store).append_records(
        _client_append().SerializeToString(), "id", lambda _task: None
    )
    assert store.contexts == [temporalio.streams.StreamStoreCallContext()]
