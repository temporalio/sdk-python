from importlib.util import find_spec
from typing import TYPE_CHECKING

from .request_response_pb2 import (
    GetCurrentTimeResponse,
    LockTimeSkippingRequest,
    LockTimeSkippingResponse,
    SleepRequest,
    SleepResponse,
    SleepUntilRequest,
    UnlockTimeSkippingRequest,
    UnlockTimeSkippingResponse,
)

__all__ = [
    "GetCurrentTimeResponse",
    "LockTimeSkippingRequest",
    "LockTimeSkippingResponse",
    "SleepRequest",
    "SleepResponse",
    "SleepUntilRequest",
    "UnlockTimeSkippingRequest",
    "UnlockTimeSkippingResponse",
]

if TYPE_CHECKING or find_spec("grpc") is not None:
    __all__.extend(
        [
            "TestService",
            "TestServiceServicer",
            "TestServiceStub",
            "add_TestServiceServicer_to_server",
        ]
    )

if TYPE_CHECKING:
    from .service_pb2_grpc import (
        TestService,  # type: ignore
        TestServiceServicer,
        TestServiceStub,
        add_TestServiceServicer_to_server,
    )
else:

    def __getattr__(name: str) -> object:
        if name in __all__:
            from . import service_pb2_grpc

            return getattr(service_pb2_grpc, name)
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

    def __dir__() -> list[str]:
        return sorted(set(globals()) | set(__all__))
