"""azure-storage-blob adapter for the Azure Blob Storage driver client.

.. warning::
    This API is experimental.
"""

from __future__ import annotations

from collections.abc import Mapping

from azure.core.exceptions import ResourceExistsError
from azure.storage.blob import ContentSettings
from azure.storage.blob.aio import BlobServiceClient

from temporalio.contrib.azure.blobdriver._client import AzureBlobStorageDriverClient


class _AzureStorageBlobDriverClient(AzureBlobStorageDriverClient):
    """Adapter for an application-owned azure-storage-blob async client."""

    def __init__(self, client: BlobServiceClient) -> None:
        """Wrap the async blob service client."""
        self._client = client

    async def blob_exists(self, *, container: str, blob_name: str) -> bool:
        """Check existence via blob properties."""
        return await self._client.get_blob_client(container, blob_name).exists()

    async def put_blob(self, *, container: str, blob_name: str, data: bytes) -> None:
        """Upload bytes as a block blob only if no blob exists."""
        try:
            await self._client.get_blob_client(container, blob_name).upload_blob(
                data,
                overwrite=False,
                content_settings=ContentSettings(
                    content_type="application/octet-stream"
                ),
            )
        except ResourceExistsError as err:
            # Another writer may create the content-addressed blob after our check.
            # azure-storage-blob sets error_code on the azure-core exception.
            if getattr(err, "error_code", None) == "BlobAlreadyExists":
                return
            raise

    async def get_blob(self, *, container: str, blob_name: str) -> bytes:
        """Download the blob's bytes."""
        downloader = await self._client.get_blob_client(
            container, blob_name
        ).download_blob()
        return await downloader.readall()

    def describe(self) -> Mapping[str, str]:
        """Report the storage account for error messages."""
        return {"account_name": self._client.account_name or ""}


def new_azure_storage_client(client: BlobServiceClient) -> AzureBlobStorageDriverClient:
    """Create an Azure Blob Storage driver client from an azure-storage-blob client.

    Args:
        client: An application-owned
            ``azure.storage.blob.aio.BlobServiceClient``. Keep it open until all
            Temporal clients and workers using it have stopped.

    .. warning::
        This API is experimental.
    """
    return _AzureStorageBlobDriverClient(client)
