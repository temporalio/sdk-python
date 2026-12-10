"""Tests for the Azure Blob Storage driver and its async client adapter."""

from __future__ import annotations

import asyncio
import hashlib
from unittest.mock import AsyncMock, MagicMock

import pytest
from azure.core.exceptions import (
    HttpResponseError,
    ResourceExistsError,
    ResourceNotFoundError,
)
from azure.storage.blob import ContentSettings
from azure.storage.blob.aio import BlobServiceClient

from temporalio.api.common.v1 import Payload
from temporalio.contrib.azure.blobdriver import (
    AzureBlobStorageDriver,
    AzureBlobStorageDriverClient,
)
from temporalio.contrib.azure.blobdriver.azure_storage import new_azure_storage_client
from temporalio.converter import (
    ExternalStorage,
    StorageDriverActivityInfo,
    StorageDriverClaim,
    StorageDriverRetrieveContext,
    StorageDriverStoreContext,
    StorageDriverWorkflowInfo,
)


class MemoryClient(AzureBlobStorageDriverClient):
    def __init__(self) -> None:
        self.blobs: dict[tuple[str, str], bytes] = {}
        self.uploads = 0

    async def blob_exists(self, *, container: str, blob_name: str) -> bool:
        return (container, blob_name) in self.blobs

    async def put_blob(self, *, container: str, blob_name: str, data: bytes) -> None:
        self.uploads += 1
        self.blobs.setdefault((container, blob_name), data)

    async def get_blob(self, *, container: str, blob_name: str) -> bytes:
        return self.blobs[container, blob_name]


@pytest.fixture
def client() -> MemoryClient:
    return MemoryClient()


def payload(value: bytes = b"hello") -> Payload:
    return Payload(
        metadata={"encoding": b"binary/plain", "custom": b"\x00\xff"}, data=value
    )


def test_configuration(client: MemoryClient) -> None:
    driver = AzureBlobStorageDriver(client, "container")
    assert driver.name() == driver.type() == "azure.blobdriver"
    assert (
        AzureBlobStorageDriver(client, "container", driver_name="archive").name()
        == "archive"
    )
    for limit in (0, -1):
        with pytest.raises(ValueError, match="max_payload_size"):
            AzureBlobStorageDriver(client, "container", max_payload_size=limit)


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
    ],
)
async def test_blob_names(
    client: MemoryClient,
    target: StorageDriverWorkflowInfo | StorageDriverActivityInfo | None,
    prefix: str,
) -> None:
    original = payload()
    [claim] = await AzureBlobStorageDriver(client, "container").store(
        StorageDriverStoreContext(target=target), [original]
    )
    digest = hashlib.sha256(original.SerializeToString()).hexdigest()
    assert claim.claim_data == {
        "container": "container",
        "blob_name": f"{prefix}/d/sha256/{digest}",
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
    ],
)
async def test_blob_names_ambient_namespace(
    client: MemoryClient,
    target: StorageDriverWorkflowInfo | StorageDriverActivityInfo | None,
    namespace: str | None,
    prefix: str,
) -> None:
    original = payload()
    [claim] = await AzureBlobStorageDriver(client, "container").store(
        StorageDriverStoreContext(target=target, namespace=namespace), [original]
    )
    digest = hashlib.sha256(original.SerializeToString()).hexdigest()
    blob_name = claim.claim_data["blob_name"]
    assert blob_name.startswith(f"{prefix}/")
    assert blob_name.endswith(f"/d/sha256/{digest}")
    if target is None:
        assert blob_name == f"{prefix}/d/sha256/{digest}"


async def test_long_blob_name_without_target_uses_ambient_namespace(
    client: MemoryClient,
) -> None:
    original = payload()
    digest = hashlib.sha256(original.SerializeToString()).hexdigest()
    namespace = "日" * 400
    [claim] = await AzureBlobStorageDriver(client, "container").store(
        StorageDriverStoreContext(namespace=namespace), [original]
    )
    assert claim.claim_data["blob_name"] == f"v0/ns/{namespace}/d/sha256/{digest}"


@pytest.mark.parametrize(
    "value,encoded",
    [
        ("hello-world_v2.0", "hello-world_v2.0"),
        ("日本語 café 😀", "日本語 café 😀"),
        ("a+b=c@d!$&'();,#[]*?:\"<>|", "a+b=c@d!$&'();,#[]*?:\"<>|"),
        ("/\\%", "%2F%5C%25"),
        ("\x00\n\r\x1f\x7f\x80\x9f", "%00%0A%0D%1F%7F%C2%80%C2%9F"),
        ("", "%EE%80%80%EF%A3%BF"),
        ("﷐﷯", "%EF%B7%90%EF%B7%AF"),
        ("￰�￾￿", "%EF%BF%B0%EF%BF%BD%EF%BF%BE%EF%BF%BF"),
        ("\U0001fffe\U0010ffff", "%F0%9F%BF%BE%F4%8F%BF%BF"),
        ("\U000f0000", "%F3%B0%80%80"),
        ("\ud800", "%ED%A0%80"),
        (".", "%2E"),
        ("..", ".%2E"),
        ("a.", "a%2E"),
        ("a..", "a.%2E"),
        (".a", ".a"),
        ("a.b", "a.b"),
        ("a/b", "a%2Fb"),
        ("a%2Fb", "a%252Fb"),
    ],
)
async def test_blob_name_encoding(
    client: MemoryClient, value: str, encoded: str
) -> None:
    [claim] = await AzureBlobStorageDriver(client, "container").store(
        StorageDriverStoreContext(
            target=StorageDriverWorkflowInfo(
                namespace=value, type=value, id=value, run_id=value
            )
        ),
        [payload()],
    )
    assert claim.claim_data["blob_name"].startswith(
        f"v0/ns/{encoded}/wt/{encoded}/wi/{encoded}/ri/{encoded}/d/sha256/"
    )


async def test_round_trip_and_deduplication(client: MemoryClient) -> None:
    driver = AzureBlobStorageDriver(client, "container")
    originals = [payload(), payload(b"world")]
    claims = await driver.store(StorageDriverStoreContext(), originals)
    assert await driver.store(StorageDriverStoreContext(), originals) == claims
    assert client.uploads == 2
    assert (
        await AzureBlobStorageDriver(client, "new-container").retrieve(
            StorageDriverRetrieveContext(), claims
        )
        == originals
    )
    assert await driver.store(StorageDriverStoreContext(), []) == []
    assert await driver.retrieve(StorageDriverRetrieveContext(), []) == []


async def test_retrieve_canonical_claim(client: MemoryClient) -> None:
    original = payload()
    data = original.SerializeToString()
    client.blobs["source-container", "existing/blob"] = data
    claim = StorageDriverClaim(
        {
            "container": "source-container",
            "blob_name": "existing/blob",
            "hash_algorithm": "sha256",
            "hash_value": hashlib.sha256(data).hexdigest(),
        }
    )
    assert await AzureBlobStorageDriver(client, "destination-container").retrieve(
        StorageDriverRetrieveContext(), [claim]
    ) == [original]


async def test_callable_container(client: MemoryClient) -> None:
    context = StorageDriverStoreContext(
        target=StorageDriverWorkflowInfo(namespace="ns")
    )

    def choose_container(ctx: StorageDriverStoreContext, value: Payload) -> str:
        assert ctx is context
        return value.data.decode()

    claims = await AzureBlobStorageDriver(client, choose_container).store(
        context, [payload(b"first"), payload(b"second")]
    )
    assert [c.claim_data["container"] for c in claims] == ["first", "second"]


async def test_size_includes_metadata(client: MemoryClient) -> None:
    original = payload()
    driver = AzureBlobStorageDriver(
        client, "container", max_payload_size=original.ByteSize()
    )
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
async def test_blob_name_limit(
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
    driver = AzureBlobStorageDriver(client, "container")
    [claim] = await driver.store(context, [original])
    assert claim.claim_data["blob_name"] == (
        f"v0/ns/ns/d/sha256/{digest}" if size > 1024 else f"{prefix}{target_id}{suffix}"
    )
    assert await driver.retrieve(StorageDriverRetrieveContext(), [claim]) == [original]


async def test_long_blob_names_preserve_namespace(client: MemoryClient) -> None:
    driver = AzureBlobStorageDriver(client, "container")
    claims = []
    for namespace in ("first", "second", ""):
        [claim] = await driver.store(
            StorageDriverStoreContext(
                target=StorageDriverWorkflowInfo(namespace=namespace, id="日" * 400)
            ),
            [payload()],
        )
        assert claim.claim_data["blob_name"].startswith(
            f"v0/ns/{namespace or 'null'}/d/sha256/"
        )
        claims.append(claim)
    assert len(client.blobs) == 3
    assert (
        await driver.retrieve(StorageDriverRetrieveContext(), claims) == [payload()] * 3
    )


@pytest.mark.parametrize(
    "field,value",
    [("hash_algorithm", "md5"), ("hash_value", ""), ("hash_algorithm", "")],
)
async def test_invalid_hash_claim(client: MemoryClient, field: str, value: str) -> None:
    driver = AzureBlobStorageDriver(client, "container")
    [claim] = await driver.store(StorageDriverStoreContext(), [payload()])
    data = dict(claim.claim_data)
    data[field] = value
    with pytest.raises(ValueError, match="hash"):
        await driver.retrieve(
            StorageDriverRetrieveContext(), [StorageDriverClaim(data)]
        )


async def test_corruption(client: MemoryClient) -> None:
    driver = AzureBlobStorageDriver(client, "container")
    [claim] = await driver.store(StorageDriverStoreContext(), [payload()])
    client.blobs["container", claim.claim_data["blob_name"]] = b"corrupted"
    with pytest.raises(ValueError, match="integrity check failed"):
        await driver.retrieve(StorageDriverRetrieveContext(), [claim])


async def test_external_storage_reference_and_threshold(client: MemoryClient) -> None:
    driver = AzureBlobStorageDriver(client, "container")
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


@pytest.mark.parametrize("operation", ["blob_exists", "put_blob", "get_blob"])
async def test_provider_error_context(operation: str) -> None:
    client = AsyncMock(spec=AzureBlobStorageDriverClient)
    client.blob_exists.return_value = False
    client.describe = MagicMock(return_value={"account_name": "acct"})
    cause = ConnectionError("connection lost")
    getattr(client, operation).side_effect = cause
    driver = AzureBlobStorageDriver(client, "container")
    with pytest.raises(
        RuntimeError, match="container=container, blob_name=.*, account_name=acct"
    ) as error:
        if operation == "get_blob":
            await driver.retrieve(
                StorageDriverRetrieveContext(),
                [StorageDriverClaim({"container": "container", "blob_name": "blob"})],
            )
        else:
            await driver.store(StorageDriverStoreContext(), [payload()])
    assert error.value.__cause__ is cause


async def test_failing_describe_does_not_mask_error() -> None:
    client = AsyncMock(spec=AzureBlobStorageDriverClient)
    client.describe = MagicMock(side_effect=Exception("describe failed"))
    cause = ConnectionError("connection lost")
    client.get_blob.side_effect = cause
    with pytest.raises(RuntimeError, match=r"blob_name=blob\]") as error:
        await AzureBlobStorageDriver(client, "container").retrieve(
            StorageDriverRetrieveContext(),
            [StorageDriverClaim({"container": "container", "blob_name": "blob"})],
        )
    assert error.value.__cause__ is cause


@pytest.mark.parametrize("retrieving", [False, True])
@pytest.mark.parametrize("cancel_parent", [False, True])
async def test_batch_cancellation(retrieving: bool, cancel_parent: bool) -> None:
    client = AsyncMock(spec=AzureBlobStorageDriverClient)
    client.blob_exists.return_value = False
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

    client.get_blob.side_effect = transfer
    client.put_blob.side_effect = transfer
    driver = AzureBlobStorageDriver(client, "container")
    task: asyncio.Task[list[Payload]] | asyncio.Task[list[StorageDriverClaim]]
    if retrieving:
        claim = StorageDriverClaim({"container": "container", "blob_name": "blob"})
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
    client = AsyncMock(spec=AzureBlobStorageDriverClient)
    client.blob_exists.return_value = False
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

    client.get_blob.side_effect = transfer
    client.put_blob.side_effect = transfer
    driver = AzureBlobStorageDriver(client, "container")
    claims = [
        StorageDriverClaim(
            {
                "container": "container",
                "blob_name": str(i),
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


def mock_service() -> tuple[MagicMock, MagicMock]:
    service = MagicMock(spec=BlobServiceClient)
    service.account_name = "acct"
    blob = MagicMock()
    blob.exists = AsyncMock()
    blob.upload_blob = AsyncMock()
    blob.download_blob = AsyncMock()
    service.get_blob_client.return_value = blob
    return service, blob


def storage_error(error_type: type[HttpResponseError], code: str) -> HttpResponseError:
    error = error_type(message=code)
    setattr(error, "error_code", code)
    return error


@pytest.mark.parametrize("exists", [True, False])
async def test_adapter_blob_exists(exists: bool) -> None:
    service, blob = mock_service()
    blob.exists.return_value = exists
    client = new_azure_storage_client(service)
    assert await client.blob_exists(container="container", blob_name="blob") is exists
    service.get_blob_client.assert_called_once_with("container", "blob")
    blob.exists.assert_awaited_once_with()


@pytest.mark.parametrize(
    "error",
    [
        None,
        storage_error(ResourceExistsError, "BlobAlreadyExists"),
        storage_error(ResourceExistsError, "LeaseIdMissing"),
        storage_error(ResourceNotFoundError, "ContainerNotFound"),
        storage_error(HttpResponseError, "AuthorizationPermissionMismatch"),
    ],
)
async def test_adapter_conditional_upload(error: HttpResponseError | None) -> None:
    service, blob = mock_service()
    blob.upload_blob.side_effect = error
    client = new_azure_storage_client(service)
    if error is None or getattr(error, "error_code", None) == "BlobAlreadyExists":
        await client.put_blob(container="container", blob_name="blob", data=b"data")
    else:
        with pytest.raises(type(error)):
            await client.put_blob(container="container", blob_name="blob", data=b"data")
    service.get_blob_client.assert_called_once_with("container", "blob")
    blob.upload_blob.assert_awaited_once()
    args, kwargs = blob.upload_blob.call_args
    assert args == (b"data",)
    assert kwargs["overwrite"] is False
    assert kwargs["content_settings"] == ContentSettings(
        content_type="application/octet-stream"
    )
    blob.exists.assert_not_awaited()


async def test_adapter_download() -> None:
    service, blob = mock_service()
    downloader = MagicMock()
    downloader.readall = AsyncMock(return_value=b"\x00\xff")
    blob.download_blob.return_value = downloader
    client = new_azure_storage_client(service)
    assert await client.get_blob(container="container", blob_name="blob") == b"\x00\xff"
    service.get_blob_client.assert_called_once_with("container", "blob")


def test_adapter_describe() -> None:
    service, _ = mock_service()
    assert new_azure_storage_client(service).describe() == {"account_name": "acct"}
