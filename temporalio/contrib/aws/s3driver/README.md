# AWS Integration for Temporal Python SDK

> ⚠️ **This package is currently at an experimental release stage.** ⚠️

This package provides AWS integrations for the Temporal Python SDK, including an Amazon S3 driver for [external storage](../../../README.md#external-storage).

## S3 Driver

`S3StorageDriver` stores and retrieves Temporal payloads in Amazon S3. It accepts any `S3StorageDriverClient` implementation and a `bucket` — either a static name or a callable for dynamic per-payload selection.

### Using the built-in aioboto3 client

The SDK ships with an [`aioboto3`](https://github.com/terrycain/aioboto3)-based client. Install the extra to pull in its dependencies:

    python -m pip install "temporalio[aioboto3]"

```python
import aioboto3
import dataclasses
from temporalio.client import Client
from temporalio.contrib.aws.s3driver import S3StorageDriver
from temporalio.contrib.aws.s3driver.aioboto3 import new_aioboto3_client
from temporalio.converter import DataConverter, ExternalStorage

session = aioboto3.Session()
# To see how to set credentials and region via environment, config objects, or configuration files,
# see:
# https://docs.aws.amazon.com/boto3/latest/guide/configuration.html
async with session.client("s3") as s3_client:
    driver = S3StorageDriver(
        client=new_aioboto3_client(s3_client),
        bucket="my-temporal-payloads",
    )

    client = await Client.connect(
        "localhost:7233",
        data_converter=dataclasses.replace(
            DataConverter.default,
            external_storage=ExternalStorage(drivers=[driver]),
        ),
    )
```

### Custom S3 client implementations

To use a different S3 library, subclass `S3StorageDriverClient` and implement `put_object`, `get_object`, and `object_exists`. The ABC has no external dependencies, so no AWS packages are required to import it.

```python
from temporalio.contrib.aws.s3driver import S3StorageDriverClient

class MyS3Client(S3StorageDriverClient):
    async def put_object(self, *, bucket: str, key: str, data: bytes) -> None: ...
    async def object_exists(self, *, bucket: str, key: str) -> bool: ...
    async def get_object(self, *, bucket: str, key: str) -> bytes: ...

driver = S3StorageDriver(client=MyS3Client(), bucket="my-temporal-payloads")
```

### Key structure

Payloads are stored under content-addressable keys derived from a SHA-256 hash of the serialized payload bytes, segmented by namespace and workflow/activity identifiers, or by Nexus endpoint, service and operation, when a target is available.

Workflow key:

    v0/ns/{namespace}/wt/{workflow-type}/wi/{workflow-id}/ri/{run-id}/d/{hash-algorithm}/{hex-digest}

Activity key:

    v0/ns/{namespace}/at/{activity-type}/ai/{activity-id}/ri/{run-id}/d/{hash-algorithm}/{hex-digest}

Nexus operation key:

    v0/ep/{endpoint}/sv/{service}/op/{operation}/d/{hash-algorithm}/{hex-digest}

Key without a workflow or activity target, or a Nexus target with an endpoint, scoped to the
namespace of the client or worker performing the operation (`null` when it is unknown):

    v0/ns/{namespace}/d/{hash-algorithm}/{hex-digest}

- Missing values (including a missing run ID) are encoded as the literal `null`.
- An empty namespace on a workflow or activity target is written as `/ns/null`.
- A Nexus operation's payloads are scoped by endpoint, not namespace: the caller and the handler of an operation can run in different namespaces, and each reads what the other stores. Grant both access to the `v0/ep/{endpoint}/` prefix. Some of an operation's payloads can be stored without the endpoint, under the storing side's namespace instead, so also grant each side read access to the other side's `v0/ns/{namespace}/` prefix.
- `hex-digest` is the lower-case SHA-256 hex digest (64 characters).
- Dynamic path segments are percent-encoded: any byte outside S3's [safe character set](https://docs.aws.amazon.com/AmazonS3/latest/userguide/object-keys.html) (`0-9`, `a-z`, `A-Z`, and `! - _ . * ' ( )`) is escaped as `%XX` over its UTF-8 bytes.
- Keys exceeding S3's 1,024-byte limit after encoding fall back to `v0/ns/{namespace}/d/sha256/{hex-digest}`, or `v0/ep/{endpoint}/d/sha256/{hex-digest}` for a Nexus operation, retaining the namespace or endpoint for access policies. Existing saved references remain readable, including references with no namespace segment.

### Notes

* Any driver used to store payloads must also be configured on the component that retrieves them. If the client stores workflow inputs using this driver, the worker must include it in its `ExternalStorage.drivers` list to retrieve them.
* The target S3 bucket must already exist; the driver will not create it.
* Identical serialized bytes within the same namespace and workflow (or activity) share the same S3 object — the key is content-addressable within that scope. The same bytes used across different workflows or namespaces produce distinct S3 objects because the key includes the namespace and workflow/activity identifiers.
* Only payloads at or above `ExternalStorage.payload_size_threshold` (default: 256 KiB) are offloaded; smaller payloads are stored inline. Set `ExternalStorage.payload_size_threshold` to `0` to offload every payload regardless of size.
* `S3StorageDriver.max_payload_size` (default: 50 MiB) sets a hard upper limit on the serialized size of any single payload. A `ValueError` is raised at store time if a payload exceeds this limit. Increase it if your workflows produce payloads larger than 50 MiB.
* Override `S3StorageDriver.driver_name` only when registering multiple `S3StorageDriver` instances with distinct configurations under the same `ExternalStorage.drivers` list.

### Dynamic Bucket Selection

To select the S3 bucket per payload, pass a callable as `bucket`:

```python
from temporalio.contrib.aws.s3driver import S3StorageDriver
from temporalio.contrib.aws.s3driver.aioboto3 import new_aioboto3_client

driver = S3StorageDriver(
    client=new_aioboto3_client(s3_client),
    bucket=lambda context, payload: (
        "large-payloads" if payload.ByteSize() > 10 * 1024 * 1024 else "small-payloads"
    ),
)
```

### Required IAM permissions

Components that store payloads with the built-in aioboto3 adapter require `s3:PutObject`, `s3:GetObject`, and `s3:ListBucket`:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": ["s3:PutObject", "s3:GetObject"],
      "Resource": "arn:aws:s3:::my-temporal-payloads/*"
    },
    {
      "Effect": "Allow",
      "Action": "s3:ListBucket",
      "Resource": "arn:aws:s3:::my-temporal-payloads"
    }
  ]
}
```

Uploads check whether an object already exists using `HeadObject`, which requires read permission even for components that only store payloads. Without `s3:ListBucket`, S3 returns 403 instead of 404 for a missing object, so the driver cannot distinguish it from an access denial and stops the upload. See the [AWS HeadObject permissions documentation](https://docs.aws.amazon.com/AmazonS3/latest/API/API_HeadObject.html).

Components that only retrieve payloads require `s3:GetObject`; they do not need `s3:PutObject` or `s3:ListBucket`.
