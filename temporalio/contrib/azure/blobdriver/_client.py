"""Azure Blob Storage client abstraction for the Azure Blob Storage driver.

.. warning::
    This API is experimental.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping


class AzureBlobStorageDriverClient(ABC):
    """Abstract base class for Azure Blob Storage operations.

    Implementations must support ``blob_exists``, ``put_blob``, and
    ``get_blob``. Uploads must leave existing blobs unchanged.

    .. warning::
        This API is experimental.
    """

    @abstractmethod
    async def put_blob(self, *, container: str, blob_name: str, data: bytes) -> None:
        """Upload *data* as a block blob if no blob exists at *container* and *blob_name*."""

    @abstractmethod
    async def blob_exists(self, *, container: str, blob_name: str) -> bool:
        """Return ``True`` if a blob exists at the given *container* and *blob_name*."""

    @abstractmethod
    async def get_blob(self, *, container: str, blob_name: str) -> bytes:
        """Download and return the bytes stored at the given *container* and *blob_name*."""

    def describe(self) -> Mapping[str, str]:
        """Return client-specific diagnostic metadata (e.g. storage account name)
        that the driver appends to error messages. Implementations may override
        this to surface configuration that is useful for debugging common
        misconfigurations. Returns an empty mapping by default.
        """
        return {}
