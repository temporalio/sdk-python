from importlib.util import find_spec
from typing import TYPE_CHECKING

from .request_response_pb2 import (
    AddOrUpdateRemoteClusterRequest,
    AddOrUpdateRemoteClusterResponse,
    AddSearchAttributesRequest,
    AddSearchAttributesResponse,
    ClusterMetadata,
    CreateNexusEndpointRequest,
    CreateNexusEndpointResponse,
    DeleteNamespaceRequest,
    DeleteNamespaceResponse,
    DeleteNexusEndpointRequest,
    DeleteNexusEndpointResponse,
    DescribeNamespaceRestoreRequest,
    DescribeNamespaceRestoreResponse,
    GetNexusEndpointRequest,
    GetNexusEndpointResponse,
    ListClustersRequest,
    ListClustersResponse,
    ListNexusEndpointsRequest,
    ListNexusEndpointsResponse,
    ListSearchAttributesRequest,
    ListSearchAttributesResponse,
    RemoveRemoteClusterRequest,
    RemoveRemoteClusterResponse,
    RemoveSearchAttributesRequest,
    RemoveSearchAttributesResponse,
    RestoreNamespaceRequest,
    RestoreNamespaceResponse,
    SoftDeleteNamespaceRequest,
    SoftDeleteNamespaceResponse,
    UpdateNexusEndpointRequest,
    UpdateNexusEndpointResponse,
)

__all__ = [
    "AddOrUpdateRemoteClusterRequest",
    "AddOrUpdateRemoteClusterResponse",
    "AddSearchAttributesRequest",
    "AddSearchAttributesResponse",
    "ClusterMetadata",
    "CreateNexusEndpointRequest",
    "CreateNexusEndpointResponse",
    "DeleteNamespaceRequest",
    "DeleteNamespaceResponse",
    "DeleteNexusEndpointRequest",
    "DeleteNexusEndpointResponse",
    "DescribeNamespaceRestoreRequest",
    "DescribeNamespaceRestoreResponse",
    "GetNexusEndpointRequest",
    "GetNexusEndpointResponse",
    "ListClustersRequest",
    "ListClustersResponse",
    "ListNexusEndpointsRequest",
    "ListNexusEndpointsResponse",
    "ListSearchAttributesRequest",
    "ListSearchAttributesResponse",
    "RemoveRemoteClusterRequest",
    "RemoveRemoteClusterResponse",
    "RemoveSearchAttributesRequest",
    "RemoveSearchAttributesResponse",
    "RestoreNamespaceRequest",
    "RestoreNamespaceResponse",
    "SoftDeleteNamespaceRequest",
    "SoftDeleteNamespaceResponse",
    "UpdateNexusEndpointRequest",
    "UpdateNexusEndpointResponse",
]

if TYPE_CHECKING or find_spec("grpc") is not None:
    __all__.extend(
        [
            "OperatorService",
            "OperatorServiceServicer",
            "OperatorServiceStub",
            "add_OperatorServiceServicer_to_server",
        ]
    )

if TYPE_CHECKING:
    from .service_pb2_grpc import (
        OperatorService,  # type: ignore
        OperatorServiceServicer,
        OperatorServiceStub,
        add_OperatorServiceServicer_to_server,
    )
else:

    def __getattr__(name: str) -> object:
        if name in __all__:
            from . import service_pb2_grpc

            return getattr(service_pb2_grpc, name)
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

    def __dir__() -> list[str]:
        return sorted(set(globals()) | set(__all__))
