# Azure Blob Storage Driver

> ⚠️ **This package is experimental.** ⚠️

`AzureBlobStorageDriver` stores and retrieves Temporal payloads in Azure Blob Storage.

Install the async Azure Blob Storage client:

```bash
python -m pip install "temporalio[azure-storage-blob]" azure-identity
```

```python
import dataclasses

from azure.identity.aio import DefaultAzureCredential
from azure.storage.blob.aio import BlobServiceClient

from temporalio.client import Client
from temporalio.contrib.azure.blobdriver import AzureBlobStorageDriver
from temporalio.contrib.azure.blobdriver.azure_storage import new_azure_storage_client
from temporalio.converter import DataConverter, ExternalStorage

async with DefaultAzureCredential() as credential, BlobServiceClient(
    "https://myaccount.blob.core.windows.net", credential=credential
) as blob_service:
    driver = AzureBlobStorageDriver(
        client=new_azure_storage_client(blob_service),
        container="temporal-payloads",
    )
    client = await Client.connect(
        "localhost:7233",
        data_converter=dataclasses.replace(
            DataConverter.default,
            external_storage=ExternalStorage(drivers=[driver]),
        ),
    )
    # Run clients and workers inside this context so their storage client stays open.
```

Configure credentials, timeouts, and retries through the `BlobServiceClient`. See the
[azure-storage-blob documentation](https://learn.microsoft.com/python/api/overview/azure/storage-blob-readme)
for details. Any credential the client accepts works, including Microsoft Entra
Workload Identity through `azure-identity`.

## Configuration

- Configure this driver on every Temporal client and worker that stores or retrieves
  its payloads, using the same `driver_name` (default: `azure.blobdriver`).
- `container` accepts a name or a function taking `(context, payload)` and returning
  a container name. Downloads use the container recorded at upload time, in the
  storage account of the `BlobServiceClient` performing the download.
- The container must already exist. Grant credentials the
  `Microsoft.Storage/storageAccounts/blobServices/containers/blobs/read` and
  `.../blobs/write` data actions, for example through the
  `Storage Blob Data Contributor` role scoped to the container.
- `ExternalStorage.payload_size_threshold` defaults to 256 KiB. The driver accepts
  serialized payloads up to `max_payload_size` (default: 50 MiB).
- Retain blobs for as long as workflow histories may need them, including replay.
  The driver leaves deletion and lifecycle management policies to the application.

Payloads up to the client's `max_single_put_size` (default: 64 MiB) upload in a
single request. Larger payloads upload as staged blocks, and an existing blob is
detected only when the block list is committed.

To use another async Azure client, implement `AzureBlobStorageDriverClient` with
`blob_exists`, `put_blob`, and `get_blob`. `put_blob` must leave an existing
blob unchanged.

## Blob names and integrity

Blobs store the full Temporal payload, including metadata. Names include the
namespace, available workflow or activity identifiers, and a SHA-256 hash:

```text
v0/ns/{namespace}/wt/{workflow-type}/wi/{workflow-id}/ri/{run-id}/d/sha256/{hex-digest}
v0/ns/{namespace}/at/{activity-type}/ai/{activity-id}/ri/{run-id}/d/sha256/{hex-digest}
v0/ns/{namespace}/d/sha256/{hex-digest}
```

The last form is used when no target is available, with the namespace of the
client or worker performing the operation. Empty or missing fields use
`null`, including an empty namespace on a workflow or activity target. Names
preserve readable Unicode and percent-encode, within individual fields:

- `/`, `\`, and `%`;
- control characters, surrogates, private-use code points, and Unicode
  noncharacters that
  [Azure blob names](https://learn.microsoft.com/rest/api/storageservices/naming-and-referencing-containers--blobs--and-metadata)
  do not allow or recommend against;
- a trailing `.`, because Azure path segments should not end with a dot.

Names over 1,024 UTF-8 bytes fall back to
`v0/ns/{namespace}/d/sha256/{hex-digest}`, retaining the namespace for access policies.
A namespace too long to fit in that name, over about 940 bytes, makes Azure
reject the upload, and the store fails.
Identical payload bytes in the same context reuse a blob. Uploads never
overwrite existing blobs, and downloads verify the hash before decoding.

## Testing

Run the tests:

```bash
poe test -s tests/contrib/azure/blobdriver
```

Pytest installs [Azurite](https://github.com/Azure/Azurite), Microsoft's Azure
Storage emulator, from npm into `.pytest_cache`, starts it locally with in-memory
storage, and stops it after the tests. This requires Node.js 22 or later. To use a
preinstalled emulator, put `azurite-blob` on `PATH`.
