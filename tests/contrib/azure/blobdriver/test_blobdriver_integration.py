"""Driver and worker integration tests using a local Azurite emulator."""

import asyncio
import contextlib
import dataclasses
import hashlib
import uuid
from datetime import timedelta

import pytest
from azure.core.exceptions import ResourceNotFoundError
from azure.storage.blob.aio import BlobServiceClient

from temporalio.api.common.v1 import Payload
from temporalio.contrib.azure.blobdriver import AzureBlobStorageDriver
from temporalio.contrib.azure.blobdriver.azure_storage import new_azure_storage_client
from temporalio.converter import (
    DataConverter,
    ExternalStorage,
    StorageDriverClaim,
    StorageDriverRetrieveContext,
    StorageDriverStoreContext,
    StorageDriverWorkflowInfo,
)
from temporalio.testing import WorkflowEnvironment
from tests.contrib.azure.blobdriver.workflows import EchoWorkflow, echo_activity
from tests.helpers import new_worker


async def test_azure_adapter_blob_operations(
    azure_blob_service: BlobServiceClient, azure_container: str
) -> None:
    client = new_azure_storage_client(azure_blob_service)
    name = "日本語 café 😀 /%+=#?"
    assert not await client.blob_exists(container=azure_container, blob_name=name)
    with pytest.raises(ResourceNotFoundError):
        await client.get_blob(container=azure_container, blob_name=name)
    await client.put_blob(container=azure_container, blob_name=name, data=b"\x00\xff")
    assert await client.blob_exists(container=azure_container, blob_name=name)
    assert (
        await client.get_blob(container=azure_container, blob_name=name) == b"\x00\xff"
    )
    assert [
        b.name
        async for b in azure_blob_service.get_container_client(
            azure_container
        ).list_blobs()
    ] == [name]
    assert client.describe() == {"account_name": "devstoreaccount1"}


@pytest.mark.parametrize("operation", ["blob_exists", "put_blob", "get_blob"])
async def test_azure_adapter_missing_container(
    azure_blob_service: BlobServiceClient, azure_container: str, operation: str
) -> None:
    client = new_azure_storage_client(azure_blob_service)
    missing = f"{azure_container}-missing"
    if operation == "blob_exists":
        assert not await client.blob_exists(container=missing, blob_name="blob")
    else:
        with pytest.raises(ResourceNotFoundError) as error:
            if operation == "put_blob":
                await client.put_blob(container=missing, blob_name="blob", data=b"data")
            else:
                await client.get_blob(container=missing, blob_name="blob")
        assert getattr(error.value, "error_code", None) == "ContainerNotFound"


async def test_azure_adapter_concurrent_creation(
    azure_blob_service: BlobServiceClient, azure_container: str
) -> None:
    client = new_azure_storage_client(azure_blob_service)
    name = "concurrent-blob"
    candidates = [f"writer-{i}".encode() for i in range(5)]
    await asyncio.gather(
        *(
            client.put_blob(container=azure_container, blob_name=name, data=data)
            for data in candidates
        )
    )
    stored = await client.get_blob(container=azure_container, blob_name=name)
    assert stored in candidates
    blob = azure_blob_service.get_blob_client(azure_container, name)
    before = await blob.get_blob_properties()
    await client.put_blob(
        container=azure_container, blob_name=name, data=b"replacement"
    )
    after = await blob.get_blob_properties()
    assert after.etag == before.etag
    assert await client.get_blob(container=azure_container, blob_name=name) == stored


async def test_azure_retrieve_canonical_claim(
    azure_blob_service: BlobServiceClient, azure_container: str
) -> None:
    original = Payload(metadata={"encoding": b"binary/plain"}, data=b"external-writer")
    data = original.SerializeToString()
    name = "existing/日本語 blob"
    await azure_blob_service.get_blob_client(azure_container, name).upload_blob(data)
    claim = StorageDriverClaim(
        {
            "container": azure_container,
            "blob_name": name,
            "hash_algorithm": "sha256",
            "hash_value": hashlib.sha256(data).hexdigest(),
        }
    )
    driver = AzureBlobStorageDriver(
        new_azure_storage_client(azure_blob_service), "unused-container"
    )
    assert await driver.retrieve(StorageDriverRetrieveContext(), [claim]) == [original]


@pytest.mark.parametrize("char", ["x", "日"])
async def test_azure_blob_name_limit_round_trip(
    azure_blob_service: BlobServiceClient, azure_container: str, char: str
) -> None:
    driver = AzureBlobStorageDriver(
        new_azure_storage_client(azure_blob_service), azure_container
    )
    original = Payload(data=b"name-limit")
    digest = hashlib.sha256(original.SerializeToString()).hexdigest()
    prefix = "v0/ns/ns/wt/Type/wi/"
    suffix = f"/ri/run/d/sha256/{digest}"
    count, padding = divmod(1024 - len(prefix) - len(suffix), len(char.encode()))
    target_id = char * count + "x" * padding
    [claim] = await driver.store(
        StorageDriverStoreContext(
            target=StorageDriverWorkflowInfo(
                namespace="ns", type="Type", id=target_id, run_id="run"
            )
        ),
        [original],
    )
    assert claim.claim_data["blob_name"] == f"{prefix}{target_id}{suffix}"
    assert await driver.retrieve(StorageDriverRetrieveContext(), [claim]) == [original]


async def test_azure_long_blob_name_round_trip(
    azure_blob_service: BlobServiceClient, azure_container: str
) -> None:
    driver = AzureBlobStorageDriver(
        new_azure_storage_client(azure_blob_service), azure_container
    )
    original = Payload(data=b"long-identity")
    [claim] = await driver.store(
        StorageDriverStoreContext(
            target=StorageDriverWorkflowInfo(namespace="ns /%.", id="日" * 400)
        ),
        [original],
    )
    assert claim.claim_data["blob_name"].startswith("v0/ns/ns %2F%25%2E/d/sha256/")
    assert await driver.retrieve(StorageDriverRetrieveContext(), [claim]) == [original]


@pytest.mark.parametrize("staged", [False, True])
@pytest.mark.parametrize("size", [0, 6 * 1024 * 1024])
async def test_azure_emulator_round_trip(
    azure_blob_service: BlobServiceClient,
    azure_container: str,
    size: int,
    staged: bool,
) -> None:
    async with contextlib.AsyncExitStack() as stack:
        service = azure_blob_service
        if staged:
            # Force Put Block / Put Block List so the commit carries the condition.
            service = await stack.enter_async_context(
                BlobServiceClient(
                    azure_blob_service.url,
                    credential=azure_blob_service.credential,
                    max_single_put_size=1024 * 1024,
                    max_block_size=1024 * 1024,
                )
            )
        client = new_azure_storage_client(service)
        driver = AzureBlobStorageDriver(client, azure_container)
        original = Payload(
            metadata={"encoding": b"binary/plain", "custom": b"\x00\xff"},
            data=b"x" * size,
        )
        context = StorageDriverStoreContext(
            target=StorageDriverWorkflowInfo(
                namespace="ns", id="日本語 /%+.", type="Workflow"
            )
        )
        claims = await driver.store(context, [original])
        assert await driver.store(context, [original]) == claims
        assert await driver.retrieve(StorageDriverRetrieveContext(), claims) == [
            original
        ]
        blob_name = claims[0].claim_data["blob_name"]
        replacement = b"must not overwrite" + original.data
        await asyncio.gather(
            client.put_blob(
                container=azure_container, blob_name=blob_name, data=replacement
            ),
            client.put_blob(
                container=azure_container, blob_name=blob_name, data=replacement
            ),
        )
        assert (
            await client.get_blob(container=azure_container, blob_name=blob_name)
            == original.SerializeToString()
        )


async def test_azure_workflow_round_trip(
    azure_blob_service: BlobServiceClient,
    azure_container: str,
    env: WorkflowEnvironment,
) -> None:
    driver = AzureBlobStorageDriver(
        new_azure_storage_client(azure_blob_service), azure_container
    )
    client = await env.connect_client(
        data_converter=dataclasses.replace(
            DataConverter.default,
            external_storage=ExternalStorage(
                drivers=[driver], payload_size_threshold=256
            ),
        )
    )
    value = "large workflow input 日本語" * 100
    workflow_id = str(uuid.uuid4())
    async with new_worker(client, EchoWorkflow, activities=[echo_activity]) as worker:
        assert (
            await client.execute_workflow(
                EchoWorkflow.run,
                value,
                id=workflow_id,
                task_queue=worker.task_queue,
                execution_timeout=timedelta(seconds=30),
            )
            == value
        )
    names = [
        b.name
        async for b in azure_blob_service.get_container_client(
            azure_container
        ).list_blobs()
    ]
    assert len(names) == 2
    assert all(f"/wt/EchoWorkflow/wi/{workflow_id}/ri/" in name for name in names)
    assert sum("/ri/null/" in name for name in names) == 1
