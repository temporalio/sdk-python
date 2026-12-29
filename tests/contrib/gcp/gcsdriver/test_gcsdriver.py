"""Tests for the GCS storage driver and its async client adapter."""

from __future__ import annotations

import asyncio
import hashlib
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import (
    ClientConnectionError,
    ClientOSError,
    ClientPayloadError,
    ClientResponseError,
    ServerDisconnectedError,
)
from gcloud.aio.storage import Storage

from temporalio.api.common.v1 import Payload
from temporalio.contrib.gcp.gcsdriver import GCSStorageDriver, GCSStorageDriverClient
from temporalio.contrib.gcp.gcsdriver.gcloud_aio import (
    GcloudAioRetryConfig,
    new_gcloud_aio_client,
)
from temporalio.converter import (
    ExternalStorage,
    StorageDriverActivityInfo,
    StorageDriverClaim,
    StorageDriverNexusInfo,
    StorageDriverRetrieveContext,
    StorageDriverStoreContext,
    StorageDriverTargetInfo,
    StorageDriverWorkflowInfo,
)


class MemoryClient(GCSStorageDriverClient):
    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], bytes] = {}
        self.uploads = 0

    async def object_exists(self, *, bucket: str, object_name: str) -> bool:
        return (bucket, object_name) in self.objects

    async def put_object(self, *, bucket: str, object_name: str, data: bytes) -> None:
        self.uploads += 1
        self.objects.setdefault((bucket, object_name), data)

    async def get_object(self, *, bucket: str, object_name: str) -> bytes:
        return self.objects[bucket, object_name]


@pytest.fixture
def client() -> MemoryClient:
    return MemoryClient()


def payload(value: bytes = b"hello") -> Payload:
    return Payload(
        metadata={"encoding": b"binary/plain", "custom": b"\x00\xff"}, data=value
    )


def test_configuration(client: MemoryClient) -> None:
    driver = GCSStorageDriver(client, "bucket")
    assert driver.name() == driver.type() == "gcp.gcsdriver"
    assert GCSStorageDriver(client, "bucket", driver_name="archive").name() == "archive"
    for limit in (0, -1):
        with pytest.raises(ValueError, match="max_payload_size"):
            GCSStorageDriver(client, "bucket", max_payload_size=limit)


@pytest.mark.parametrize(
    "target,prefix",
    [
        (None, "v0/ns/null"),
        (
            StorageDriverWorkflowInfo(namespace=""),
            "v0/ns/null/wt/null/wi/null/ri/null",
        ),
        (
            StorageDriverActivityInfo(namespace=""),
            "v0/ns/null/at/null/ai/null/ri/null",
        ),
        (
            StorageDriverWorkflowInfo(
                namespace="ns", type="Workflow", id="wf", run_id="run"
            ),
            "v0/ns/ns/wt/Workflow/wi/wf/ri/run",
        ),
        (
            StorageDriverActivityInfo(namespace="ns", type="Activity", id="act"),
            "v0/ns/ns/at/Activity/ai/act/ri/null",
        ),
        (
            StorageDriverWorkflowInfo(namespace="ns"),
            "v0/ns/ns/wt/null/wi/null/ri/null",
        ),
        (
            StorageDriverWorkflowInfo(namespace="ns /%", id="日本語 😀", type="A+B=C"),
            "v0/ns/ns %2F%25/wt/A+B=C/wi/日本語 😀/ri/null",
        ),
        (
            StorageDriverNexusInfo(
                endpoint="my endpoint/", service="Service", operation="op"
            ),
            "v0/ep/my endpoint%2F/sv/Service/op/op",
        ),
        (StorageDriverNexusInfo(endpoint="ep"), "v0/ep/ep/sv/null/op/null"),
    ],
)
async def test_object_names(
    client: MemoryClient,
    target: StorageDriverTargetInfo | None,
    prefix: str,
) -> None:
    original = payload()
    [claim] = await GCSStorageDriver(client, "bucket").store(
        StorageDriverStoreContext(target=target), [original]
    )
    digest = hashlib.sha256(original.SerializeToString()).hexdigest()
    assert claim.claim_data == {
        "bucket": "bucket",
        "object_name": f"{prefix}/d/sha256/{digest}",
        "hash_algorithm": "sha256",
        "hash_value": digest,
    }


@pytest.mark.parametrize(
    "target,namespace,prefix",
    [
        (None, "ambient /%", "v0/ns/ambient %2F%25"),
        (None, None, "v0/ns/null"),
        (None, "", "v0/ns/null"),
        (StorageDriverWorkflowInfo(namespace="target"), "ambient", "v0/ns/target/wt"),
        (StorageDriverActivityInfo(namespace="target"), "ambient", "v0/ns/target/at"),
        (StorageDriverWorkflowInfo(namespace=""), "ambient", "v0/ns/null/wt"),
        (
            StorageDriverNexusInfo(service="Service", operation="op"),
            "ambient",
            "v0/ns/ambient",
        ),
        (StorageDriverNexusInfo(endpoint="ep"), "ambient", "v0/ep/ep/sv"),
    ],
)
async def test_object_names_ambient_namespace(
    client: MemoryClient,
    target: StorageDriverTargetInfo | None,
    namespace: str | None,
    prefix: str,
) -> None:
    original = payload()
    [claim] = await GCSStorageDriver(client, "bucket").store(
        StorageDriverStoreContext(target=target, namespace=namespace), [original]
    )
    digest = hashlib.sha256(original.SerializeToString()).hexdigest()
    object_name = claim.claim_data["object_name"]
    assert object_name.startswith(f"{prefix}/")
    assert object_name.endswith(f"/d/sha256/{digest}")
    if target is None or (
        isinstance(target, StorageDriverNexusInfo) and not target.endpoint
    ):
        assert object_name == f"{prefix}/d/sha256/{digest}"


async def test_long_nexus_object_name_keeps_endpoint(client: MemoryClient) -> None:
    original = payload()
    digest = hashlib.sha256(original.SerializeToString()).hexdigest()
    [claim] = await GCSStorageDriver(client, "bucket").store(
        StorageDriverStoreContext(
            target=StorageDriverNexusInfo(
                endpoint="ep", service="Service", operation="日" * 400
            ),
            namespace="ambient",
        ),
        [original],
    )
    assert claim.claim_data["object_name"] == f"v0/ep/ep/d/sha256/{digest}"


async def test_long_object_name_without_target_uses_ambient_namespace(
    client: MemoryClient,
) -> None:
    original = payload()
    digest = hashlib.sha256(original.SerializeToString()).hexdigest()
    namespace = "日" * 400
    [claim] = await GCSStorageDriver(client, "bucket").store(
        StorageDriverStoreContext(namespace=namespace), [original]
    )
    assert claim.claim_data["object_name"] == f"v0/ns/{namespace}/d/sha256/{digest}"


@pytest.mark.parametrize(
    "value,encoded",
    [
        ("hello-world_v2.0", "hello-world_v2.0"),
        ("日本語 café 😀", "日本語 café 😀"),
        ("a+b=c@d!$&'();,", "a+b=c@d!$&'();,"),
        ('#[]*?:"<>|/%', "%23%5B%5D%2A%3F%3A%22%3C%3E%7C%2F%25"),
        ("\x00\n\r\x1f\x7f\x80\x9f", "%00%0A%0D%1F%7F%C2%80%C2%9F"),
        (".", "%2E"),
        ("..", "%2E%2E"),
        ("...", "..."),
        ("a.b", "a.b"),
        ("a/b", "a%2Fb"),
        ("a%2Fb", "a%252Fb"),
    ],
)
async def test_object_name_encoding(
    client: MemoryClient, value: str, encoded: str
) -> None:
    [claim] = await GCSStorageDriver(client, "bucket").store(
        StorageDriverStoreContext(
            target=StorageDriverWorkflowInfo(
                namespace=value, type=value, id=value, run_id=value
            )
        ),
        [payload()],
    )
    assert claim.claim_data["object_name"].startswith(
        f"v0/ns/{encoded}/wt/{encoded}/wi/{encoded}/ri/{encoded}/d/sha256/"
    )


async def test_round_trip_and_deduplication(client: MemoryClient) -> None:
    driver = GCSStorageDriver(client, "bucket")
    originals = [payload(), payload(b"world")]
    claims = await driver.store(StorageDriverStoreContext(), originals)
    assert await driver.store(StorageDriverStoreContext(), originals) == claims
    assert client.uploads == 2
    assert (
        await GCSStorageDriver(client, "new-bucket").retrieve(
            StorageDriverRetrieveContext(), claims
        )
        == originals
    )
    assert await driver.store(StorageDriverStoreContext(), []) == []
    assert await driver.retrieve(StorageDriverRetrieveContext(), []) == []


async def test_retrieve_canonical_claim(client: MemoryClient) -> None:
    original = payload()
    data = original.SerializeToString()
    client.objects["source-bucket", "existing/object"] = data
    claim = StorageDriverClaim(
        {
            "bucket": "source-bucket",
            "object_name": "existing/object",
            "hash_algorithm": "sha256",
            "hash_value": hashlib.sha256(data).hexdigest(),
        }
    )
    assert await GCSStorageDriver(client, "destination-bucket").retrieve(
        StorageDriverRetrieveContext(), [claim]
    ) == [original]


async def test_callable_bucket(client: MemoryClient) -> None:
    context = StorageDriverStoreContext(
        target=StorageDriverWorkflowInfo(namespace="ns")
    )

    def choose_bucket(ctx: StorageDriverStoreContext, value: Payload) -> str:
        assert ctx is context
        return value.data.decode()

    claims = await GCSStorageDriver(client, choose_bucket).store(
        context, [payload(b"first"), payload(b"second")]
    )
    assert [c.claim_data["bucket"] for c in claims] == ["first", "second"]


async def test_size_includes_metadata(client: MemoryClient) -> None:
    original = payload()
    driver = GCSStorageDriver(client, "bucket", max_payload_size=original.ByteSize())
    await driver.store(StorageDriverStoreContext(), [original])
    original.metadata["extra"] = b"too large"
    with pytest.raises(ValueError, match="max_payload_size"):
        await driver.store(StorageDriverStoreContext(), [original])
    assert client.uploads == 1


@pytest.mark.parametrize(
    "target_type", [StorageDriverWorkflowInfo, StorageDriverActivityInfo]
)
@pytest.mark.parametrize("size", [1023, 1024, 1025])
@pytest.mark.parametrize("char", ["x", "日"])
async def test_object_name_limit(
    client: MemoryClient,
    target_type: type[StorageDriverWorkflowInfo] | type[StorageDriverActivityInfo],
    size: int,
    char: str,
) -> None:
    original = payload()
    digest = hashlib.sha256(original.SerializeToString()).hexdigest()
    identity = (
        "wt/Type/wi" if target_type is StorageDriverWorkflowInfo else "at/Type/ai"
    )
    prefix = f"v0/ns/ns/{identity}/"
    suffix = f"/ri/run/d/sha256/{digest}"
    remaining = size - len(prefix) - len(suffix)
    count, padding = divmod(remaining, len(char.encode("utf-8")))
    target_id = char * count + "x" * padding
    context = StorageDriverStoreContext(
        target=target_type(namespace="ns", type="Type", id=target_id, run_id="run")
    )
    driver = GCSStorageDriver(client, "bucket")
    [claim] = await driver.store(context, [original])
    assert claim.claim_data["object_name"] == (
        f"v0/ns/ns/d/sha256/{digest}" if size > 1024 else f"{prefix}{target_id}{suffix}"
    )
    assert await driver.retrieve(StorageDriverRetrieveContext(), [claim]) == [original]


async def test_long_object_names_preserve_namespace(client: MemoryClient) -> None:
    driver = GCSStorageDriver(client, "bucket")
    claims = []
    for namespace in ("first", "second", ""):
        [claim] = await driver.store(
            StorageDriverStoreContext(
                target=StorageDriverWorkflowInfo(namespace=namespace, id="日" * 400)
            ),
            [payload()],
        )
        assert claim.claim_data["object_name"].startswith(
            f"v0/ns/{namespace or 'null'}/d/sha256/"
        )
        claims.append(claim)
    assert len(client.objects) == 3
    assert (
        await driver.retrieve(StorageDriverRetrieveContext(), claims) == [payload()] * 3
    )


@pytest.mark.parametrize(
    "field,value",
    [("hash_algorithm", "md5"), ("hash_value", ""), ("hash_algorithm", "")],
)
async def test_invalid_hash_claim(client: MemoryClient, field: str, value: str) -> None:
    driver = GCSStorageDriver(client, "bucket")
    [claim] = await driver.store(StorageDriverStoreContext(), [payload()])
    data = dict(claim.claim_data)
    data[field] = value
    with pytest.raises(ValueError, match="hash"):
        await driver.retrieve(
            StorageDriverRetrieveContext(), [StorageDriverClaim(data)]
        )


async def test_corruption(client: MemoryClient) -> None:
    driver = GCSStorageDriver(client, "bucket")
    [claim] = await driver.store(StorageDriverStoreContext(), [payload()])
    client.objects["bucket", claim.claim_data["object_name"]] = b"corrupted"
    with pytest.raises(ValueError, match="integrity check failed") as exc_info:
        await driver.retrieve(StorageDriverRetrieveContext(), [claim])
    assert hashlib.sha256(b"corrupted").hexdigest() not in str(exc_info.value)


async def test_external_storage_reference_and_threshold(client: MemoryClient) -> None:
    driver = GCSStorageDriver(client, "bucket")
    storage = ExternalStorage(drivers=[driver], payload_size_threshold=100)
    original = payload(b"large" * 100)
    assert await storage._store_payload(payload()) == payload()
    reference = await storage._store_payload(original)
    assert reference.metadata["encoding"] == b"json/protobuf"
    assert (
        reference.metadata["messageType"]
        == b"temporal.api.sdk.v1.ExternalStorageReference"
    )
    assert reference.external_payloads[0].size_bytes == original.ByteSize()
    assert await storage._retrieve_payload(reference) == original


@pytest.mark.parametrize("operation", ["object_exists", "put_object", "get_object"])
async def test_provider_error_context(operation: str) -> None:
    client = AsyncMock(spec=GCSStorageDriverClient)
    client.object_exists.return_value = False
    cause = ConnectionError("connection lost")
    getattr(client, operation).side_effect = cause
    driver = GCSStorageDriver(client, "bucket")
    with pytest.raises(RuntimeError, match="bucket=bucket, object_name=") as error:
        if operation == "get_object":
            await driver.retrieve(
                StorageDriverRetrieveContext(),
                [
                    StorageDriverClaim(
                        {"bucket": "bucket", "object_name": "object_name"}
                    )
                ],
            )
        else:
            await driver.store(StorageDriverStoreContext(), [payload()])
    assert error.value.__cause__ is cause


@pytest.mark.parametrize("retrieving", [False, True])
@pytest.mark.parametrize("cancel_parent", [False, True])
async def test_batch_cancellation(retrieving: bool, cancel_parent: bool) -> None:
    client = AsyncMock(spec=GCSStorageDriverClient)
    client.object_exists.return_value = False
    both_started = asyncio.Event()
    release = asyncio.Event()
    started = 0
    cancelled = 0

    async def transfer(**_kwargs: object) -> None:
        nonlocal started, cancelled
        started += 1
        index = started
        if started == 2:
            both_started.set()
        try:
            await release.wait()
            if index == 1:
                raise ConnectionError("failed")
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled += 1
            raise

    client.get_object.side_effect = transfer
    client.put_object.side_effect = transfer
    driver = GCSStorageDriver(client, "bucket")
    task: asyncio.Task[list[Payload]] | asyncio.Task[list[StorageDriverClaim]]
    if retrieving:
        claim = StorageDriverClaim({"bucket": "bucket", "object_name": "object_name"})
        task = asyncio.create_task(
            driver.retrieve(StorageDriverRetrieveContext(), [claim, claim])
        )
    else:
        task = asyncio.create_task(
            driver.store(StorageDriverStoreContext(), [payload(), payload(b"other")])
        )
    await both_started.wait()
    if cancel_parent:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert cancelled == 2
    else:
        release.set()
        with pytest.raises(RuntimeError):
            await task
        assert cancelled == 1


@pytest.mark.parametrize("retrieving", [False, True])
async def test_concurrent_transfers_preserve_order(retrieving: bool) -> None:
    client = AsyncMock(spec=GCSStorageDriverClient)
    client.object_exists.return_value = False
    originals = [payload(str(i).encode()) for i in range(3)]
    futures: list[asyncio.Future[bytes]] = [
        asyncio.get_running_loop().create_future() for _ in originals
    ]
    started = 0
    all_started = asyncio.Event()

    async def transfer(**_kwargs: object) -> bytes:
        nonlocal started
        future = futures[started]
        started += 1
        if started == len(originals):
            all_started.set()
        return await future

    client.get_object.side_effect = transfer
    client.put_object.side_effect = transfer
    driver = GCSStorageDriver(client, "bucket")
    claims = [
        StorageDriverClaim(
            {
                "bucket": "bucket",
                "object_name": str(i),
                "hash_algorithm": "sha256",
                "hash_value": hashlib.sha256(p.SerializeToString()).hexdigest(),
            }
        )
        for i, p in enumerate(originals)
    ]
    task: asyncio.Task[list[Payload]] | asyncio.Task[list[StorageDriverClaim]]
    if retrieving:
        task = asyncio.create_task(
            driver.retrieve(StorageDriverRetrieveContext(), claims)
        )
    else:
        task = asyncio.create_task(driver.store(StorageDriverStoreContext(), originals))
    await all_started.wait()
    for i in reversed(range(len(originals))):
        futures[i].set_result(originals[i].SerializeToString())
        await asyncio.sleep(0)
    if retrieving:
        assert await task == originals
    else:
        for actual, expected in zip(await task, claims, strict=True):
            assert isinstance(actual, StorageDriverClaim)
            assert actual.claim_data["hash_value"] == expected.claim_data["hash_value"]


def response_error(status: int) -> ClientResponseError:
    return ClientResponseError(MagicMock(), (), status=status)


@pytest.mark.parametrize("status", [None, 404, 403, 500])
async def test_adapter_object_exists(status: int | None) -> None:
    storage = AsyncMock(spec=Storage)
    if status:
        storage.download_metadata.side_effect = response_error(status)
    client = new_gcloud_aio_client(
        storage, retry_config=GcloudAioRetryConfig(maximum_attempts=1)
    )
    if status in (403, 500):
        with pytest.raises(ClientResponseError):
            await client.object_exists(bucket="bucket", object_name="object_name")
    else:
        assert await client.object_exists(
            bucket="bucket", object_name="object_name"
        ) is (status is None)
    storage.download_metadata.assert_awaited_once_with("bucket", "object_name")


@pytest.mark.parametrize("status", [None, 412, 403, 404, 500])
async def test_adapter_conditional_upload(status: int | None) -> None:
    storage = AsyncMock(spec=Storage)
    if status:
        storage.upload.side_effect = response_error(status)
    storage.download_metadata.return_value = {"name": "object_name"}
    client = new_gcloud_aio_client(
        storage, retry_config=GcloudAioRetryConfig(maximum_attempts=1)
    )
    if status in (403, 404, 500):
        with pytest.raises(ClientResponseError):
            await client.put_object(
                bucket="bucket", object_name="object_name", data=b"data"
            )
    else:
        await client.put_object(
            bucket="bucket", object_name="object_name", data=b"data"
        )
    storage.upload.assert_awaited_once_with(
        "bucket",
        "object_name",
        b"data",
        content_type="application/octet-stream",
        parameters={"ifGenerationMatch": "0"},
        force_resumable_upload=False,
    )
    storage.download_metadata.assert_not_awaited()


async def test_adapter_download() -> None:
    storage = AsyncMock(spec=Storage)
    storage.download.return_value = b"\x00\xff"
    assert (
        await new_gcloud_aio_client(storage).get_object(
            bucket="bucket", object_name="object_name"
        )
        == b"\x00\xff"
    )
    storage.download.assert_awaited_once_with("bucket", "object_name")


def test_retry_config_validation() -> None:
    with pytest.raises(ValueError, match="maximum_attempts"):
        GcloudAioRetryConfig(maximum_attempts=0)
    with pytest.raises(ValueError, match="initial_interval"):
        GcloudAioRetryConfig(initial_interval=timedelta(seconds=-0.1))
    with pytest.raises(ValueError, match="maximum_interval"):
        GcloudAioRetryConfig(maximum_interval=timedelta(seconds=-1))
    with pytest.raises(ValueError, match="maximum_interval"):
        GcloudAioRetryConfig(
            initial_interval=timedelta(seconds=5),
            maximum_interval=timedelta(seconds=1),
        )
    with pytest.raises(ValueError, match="backoff_coefficient"):
        GcloudAioRetryConfig(backoff_coefficient=0.5)
    with pytest.raises(ValueError, match="request_timeout"):
        GcloudAioRetryConfig(request_timeout=timedelta(seconds=0))
    with pytest.raises(ValueError, match="upload_timeout"):
        GcloudAioRetryConfig(upload_timeout=timedelta(seconds=-5))


def _transient_errors() -> list[Exception]:
    return [
        response_error(408),
        response_error(429),
        response_error(500),
        response_error(502),
        response_error(503),
        response_error(504),
        ClientConnectionError("conn reset"),
        ClientOSError(54, "connection reset by peer"),
        ServerDisconnectedError("disconnected"),
        ClientPayloadError("incomplete body"),
        TimeoutError("timed out"),
    ]


@pytest.mark.parametrize("operation", ["object_exists", "put_object", "get_object"])
@pytest.mark.parametrize("err", _transient_errors())
async def test_adapter_retries_transient_errors(operation: str, err: Exception) -> None:
    storage = AsyncMock(spec=Storage)
    config = GcloudAioRetryConfig(
        maximum_attempts=4,
        initial_interval=timedelta(milliseconds=200),
        maximum_interval=timedelta(seconds=1),
        backoff_coefficient=2.0,
    )
    client = new_gcloud_aio_client(storage, retry_config=config)

    sleep_mock = AsyncMock()
    with patch("temporalio.contrib.gcp.gcsdriver.gcloud_aio.asyncio.sleep", sleep_mock):
        if operation == "object_exists":
            storage.download_metadata.side_effect = [err, err, {"name": "obj"}]
            assert await client.object_exists(bucket="b", object_name="obj") is True
            assert storage.download_metadata.await_count == 3
        elif operation == "put_object":
            storage.upload.side_effect = [err, err, {"name": "obj"}]
            await client.put_object(bucket="b", object_name="obj", data=b"data")
            assert storage.upload.await_count == 3
        else:
            storage.download.side_effect = [err, err, b"data"]
            assert await client.get_object(bucket="b", object_name="obj") == b"data"
            assert storage.download.await_count == 3

    assert sleep_mock.await_count == 2
    first_delay = sleep_mock.await_args_list[0].args[0]
    second_delay = sleep_mock.await_args_list[1].args[0]
    assert 0.0 <= first_delay <= 0.2
    assert 0.0 <= second_delay <= 0.4


@pytest.mark.parametrize("operation", ["object_exists", "put_object", "get_object"])
@pytest.mark.parametrize(
    "err",
    [
        response_error(400),
        response_error(401),
        response_error(403),
        ValueError("unexpected"),
    ],
)
async def test_adapter_fails_fast_on_non_retryable_errors(
    operation: str, err: Exception
) -> None:
    storage = AsyncMock(spec=Storage)
    client = new_gcloud_aio_client(storage)
    sleep_mock = AsyncMock()
    with patch("temporalio.contrib.gcp.gcsdriver.gcloud_aio.asyncio.sleep", sleep_mock):
        with pytest.raises(type(err)):
            if operation == "object_exists":
                storage.download_metadata.side_effect = err
                await client.object_exists(bucket="b", object_name="obj")
            elif operation == "put_object":
                storage.upload.side_effect = err
                await client.put_object(bucket="b", object_name="obj", data=b"data")
            else:
                storage.download.side_effect = err
                await client.get_object(bucket="b", object_name="obj")

    sleep_mock.assert_not_awaited()


async def test_adapter_exhausts_retries() -> None:
    storage = AsyncMock(spec=Storage)
    storage.download.side_effect = TimeoutError("timed out")
    client = new_gcloud_aio_client(
        storage,
        retry_config=GcloudAioRetryConfig(
            maximum_attempts=3,
            initial_interval=timedelta(milliseconds=100),
            maximum_interval=timedelta(milliseconds=200),
        ),
    )
    sleep_mock = AsyncMock()
    with patch("temporalio.contrib.gcp.gcsdriver.gcloud_aio.asyncio.sleep", sleep_mock):
        with pytest.raises(TimeoutError):
            await client.get_object(bucket="b", object_name="obj")

    assert storage.download.await_count == 3
    assert sleep_mock.await_count == 2


async def test_adapter_custom_timeouts() -> None:
    storage = AsyncMock(spec=Storage)
    storage.download.return_value = b"ok"
    client = new_gcloud_aio_client(
        storage,
        retry_config=GcloudAioRetryConfig(
            request_timeout=timedelta(seconds=15),
            upload_timeout=timedelta(seconds=45),
        ),
    )

    assert await client.object_exists(bucket="b", object_name="obj") is True
    storage.download_metadata.assert_awaited_once_with("b", "obj", timeout=15)

    await client.put_object(bucket="b", object_name="obj", data=b"data")
    storage.upload.assert_awaited_once_with(
        "b",
        "obj",
        b"data",
        content_type="application/octet-stream",
        parameters={"ifGenerationMatch": "0"},
        force_resumable_upload=False,
        timeout=45,
    )

    assert await client.get_object(bucket="b", object_name="obj") == b"ok"
    storage.download.assert_awaited_once_with("b", "obj", timeout=15)
