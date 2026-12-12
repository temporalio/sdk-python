import importlib
import pickle
import subprocess
import sys
import textwrap

import pytest


def test_grpc_stubs_are_lazy() -> None:
    # Other tests import grpc at collection time, so check in a fresh interpreter.
    subprocess.run(
        [
            sys.executable,
            "-c",
            textwrap.dedent("""
                import sys
                import temporalio.client, temporalio.worker, temporalio.testing
                import temporalio.api.workflowservice.v1 as service

                assert "WorkflowServiceStub" in service.__all__
                assert "WorkflowServiceStub" in dir(service)
                assert "grpc" not in sys.modules

                from temporalio.api.workflowservice.v1 import WorkflowServiceStub

                assert "grpc" in sys.modules
                assert WorkflowServiceStub is service.service_pb2_grpc.WorkflowServiceStub
            """),
        ],
        check=True,
    )


@pytest.mark.parametrize(
    ("module_name", "type_name"),
    [
        ("temporalio.api.common.v1.message_pb2", "Payload"),
        ("temporalio.bridge.proto.common.common_pb2", "NamespacedWorkflowExecution"),
        (
            "temporalio.api.dependencies.nexusannotations.v1.options_pb2",
            "OperationOptions",
        ),
        (
            "temporalio.api.dependencies.protoc_gen_openapiv2.options.openapiv2_pb2",
            "Info",
        ),
        (
            "tests.worker.workflow_sandbox.testmodules.proto.proto_message_pb2",
            "SomeMessage",
        ),
    ],
)
def test_generated_protobuf_pickle(module_name: str, type_name: str):
    module = importlib.import_module(module_name)
    message = getattr(module, type_name)()

    assert type(message).__module__ == module_name
    assert pickle.loads(pickle.dumps(message)) == message
