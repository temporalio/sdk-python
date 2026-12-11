import asyncio
import dataclasses
import time
from collections.abc import MutableSequence, Sequence

import pytest
from google.protobuf.duration_pb2 import Duration

import temporalio.api.workflowservice.v1.request_response_pb2 as workflowservice_pb2
import temporalio.bridge.worker
import temporalio.converter
import temporalio.exceptions
import temporalio.nexus.system as nexus_system
from temporalio.api.common.v1.message_pb2 import (
    Payload,
    Payloads,
    Priority,
    SearchAttributes,
)
from temporalio.api.failure.v1.message_pb2 import ApplicationFailureInfo, Failure
from temporalio.api.sdk.v1.external_storage_pb2 import ExternalStorageReference
from temporalio.api.sdk.v1.user_metadata_pb2 import UserMetadata
from temporalio.api.stream.v1 import StreamRecord
from temporalio.bridge._visitor import PayloadVisitor
from temporalio.bridge._visitor_functions import VisitorFunctions
from temporalio.bridge.proto.workflow_activation.workflow_activation_pb2 import (
    InitializeWorkflow,
    ResolveStreamAppend,
    ResolveStreamRead,
    StreamPage,
    WorkflowActivation,
    WorkflowActivationJob,
)
from temporalio.bridge.proto.workflow_commands.workflow_commands_pb2 import (
    AppendToStream,
    CompleteWorkflowExecution,
    ContinueAsNewWorkflowExecution,
    ScheduleActivity,
    ScheduleLocalActivity,
    ScheduleNexusOperation,
    SignalExternalWorkflowExecution,
    StartChildWorkflowExecution,
    UpdateResponse,
    WorkflowCommand,
)
from temporalio.bridge.proto.workflow_completion.workflow_completion_pb2 import (
    Success,
    WorkflowActivationCompletion,
)
from temporalio.converter import (
    ExternalStorage,
    StorageDriver,
    StorageDriverClaim,
    StorageDriverRetrieveContext,
    StorageDriverStoreContext,
)
from temporalio.converter._extstore import _REFERENCE_MARKER_KEY
from temporalio.nexus.system.stream_service import workflow as stream_service_workflow
from tests.helpers.streams import CodecCall, ContextCodec, wrapped
from tests.worker.test_workflow import SimpleCodec


class Visitor(VisitorFunctions):
    async def visit_payload(self, payload: Payload) -> None:
        payload.metadata["visited"] = b"True"

    async def visit_payloads(self, payloads: MutableSequence[Payload]) -> None:
        for payload in payloads:
            payload.metadata["visited"] = b"True"


async def test_workflow_activation_completion():
    comp = WorkflowActivationCompletion(
        run_id="1",
        successful=Success(
            commands=[
                WorkflowCommand(
                    schedule_activity=ScheduleActivity(
                        seq=1,
                        activity_id="1",
                        activity_type="",
                        task_queue="",
                        headers={"foo": Payload(data=b"bar")},
                        arguments=[Payload(data=b"baz")],
                        schedule_to_close_timeout=Duration(seconds=5),
                        priority=Priority(),
                    ),
                    user_metadata=UserMetadata(summary=Payload(data=b"Summary")),
                )
            ],
        ),
    )

    await PayloadVisitor().visit(Visitor(), comp)

    cmd = comp.successful.commands[0]
    sa = cmd.schedule_activity
    assert sa.headers["foo"].metadata["visited"]
    assert len(sa.arguments) == 1 and sa.arguments[0].metadata["visited"]

    assert cmd.user_metadata.summary.metadata["visited"]


async def test_workflow_activation():
    original = WorkflowActivation(
        jobs=[
            WorkflowActivationJob(
                initialize_workflow=InitializeWorkflow(
                    arguments=[
                        Payload(data=b"repeated1"),
                        Payload(data=b"repeated2"),
                    ],
                    headers={"header": Payload(data=b"map")},
                    last_completion_result=Payloads(
                        payloads=[
                            Payload(data=b"obj1"),
                            Payload(data=b"obj2"),
                        ]
                    ),
                    search_attributes=SearchAttributes(
                        indexed_fields={
                            "sakey": Payload(data=b"saobj"),
                        }
                    ),
                ),
            )
        ]
    )

    act = original.__deepcopy__()
    await PayloadVisitor().visit(Visitor(), act)
    assert act.jobs[0].initialize_workflow.arguments[0].metadata["visited"]
    assert act.jobs[0].initialize_workflow.arguments[1].metadata["visited"]
    assert act.jobs[0].initialize_workflow.headers["header"].metadata["visited"]
    assert (
        act.jobs[0]
        .initialize_workflow.last_completion_result.payloads[0]
        .metadata["visited"]
    )
    assert (
        act.jobs[0]
        .initialize_workflow.last_completion_result.payloads[1]
        .metadata["visited"]
    )
    assert (
        act.jobs[0]
        .initialize_workflow.search_attributes.indexed_fields["sakey"]
        .metadata["visited"]
    )

    act = original.__deepcopy__()
    await PayloadVisitor(skip_search_attributes=True).visit(Visitor(), act)
    assert (
        not act.jobs[0]
        .initialize_workflow.search_attributes.indexed_fields["sakey"]
        .metadata["visited"]
    )

    act = original.__deepcopy__()
    await PayloadVisitor(skip_headers=True).visit(Visitor(), act)
    assert not act.jobs[0].initialize_workflow.headers["header"].metadata["visited"]


async def test_stream_bodies_skipped_on_request():
    original = WorkflowActivationCompletion(
        successful=Success(
            commands=[
                WorkflowCommand(
                    append_to_stream=AppendToStream(
                        seq=1,
                        bodies=[Payload(data=b"body1"), Payload(data=b"body2")],
                    )
                )
            ]
        )
    )

    comp = original.__deepcopy__()
    await PayloadVisitor().visit(Visitor(), comp)
    bodies = comp.successful.commands[0].append_to_stream.bodies
    assert all("visited" in body.metadata for body in bodies)

    comp = original.__deepcopy__()
    await PayloadVisitor(skip_stream_bodies=True).visit(Visitor(), comp)
    bodies = comp.successful.commands[0].append_to_stream.bodies
    assert not any("visited" in body.metadata for body in bodies)


def _stream_failure() -> Failure:
    return Failure(
        message="fenced",
        application_failure_info=ApplicationFailureInfo(
            type="stream_fenced",
            details=Payloads(payloads=[Payload(data=b"details")]),
        ),
    )


async def test_core_built_stream_failure_not_visited():
    act = WorkflowActivation(
        jobs=[
            WorkflowActivationJob(
                resolve_stream_append=ResolveStreamAppend(
                    seq=1, failed=_stream_failure()
                )
            ),
            WorkflowActivationJob(
                resolve_stream_read=ResolveStreamRead(seq=2, failed=_stream_failure())
            ),
        ]
    )

    await PayloadVisitor().visit(Visitor(), act)
    for failure in [
        act.jobs[0].resolve_stream_append.failed,
        act.jobs[1].resolve_stream_read.failed,
    ]:
        [details] = failure.application_failure_info.details.payloads
        assert "visited" not in details.metadata


async def test_stream_read_bodies_skipped_on_request():
    original = WorkflowActivation(
        jobs=[
            WorkflowActivationJob(
                resolve_stream_read=ResolveStreamRead(
                    seq=1,
                    page=StreamPage(
                        records=[
                            StreamRecord(body=Payload(data=b"body1")),
                            StreamRecord(body=Payload(data=b"body2")),
                        ]
                    ),
                )
            )
        ]
    )

    act = original.__deepcopy__()
    await PayloadVisitor().visit(Visitor(), act)
    records = act.jobs[0].resolve_stream_read.page.records
    assert all("visited" in record.body.metadata for record in records)

    act = original.__deepcopy__()
    await PayloadVisitor(skip_stream_bodies=True).visit(Visitor(), act)
    records = act.jobs[0].resolve_stream_read.page.records
    assert not any("visited" in record.body.metadata for record in records)


async def test_visit_payloads_on_other_commands():
    comp = WorkflowActivationCompletion(
        run_id="2",
        successful=Success(
            commands=[
                # Continue as new
                WorkflowCommand(
                    continue_as_new_workflow_execution=ContinueAsNewWorkflowExecution(
                        arguments=[Payload(data=b"a1")],
                        headers={"h1": Payload(data=b"a2")},
                        memo={"m1": Payload(data=b"a3")},
                    )
                ),
                # Start child
                WorkflowCommand(
                    start_child_workflow_execution=StartChildWorkflowExecution(
                        input=[Payload(data=b"b1")],
                        headers={"h2": Payload(data=b"b2")},
                        memo={"m2": Payload(data=b"b3")},
                    )
                ),
                # Signal external
                WorkflowCommand(
                    signal_external_workflow_execution=SignalExternalWorkflowExecution(
                        args=[Payload(data=b"c1")],
                        headers={"h3": Payload(data=b"c2")},
                    )
                ),
                # Schedule local activity
                WorkflowCommand(
                    schedule_local_activity=ScheduleLocalActivity(
                        arguments=[Payload(data=b"d1")],
                        headers={"h4": Payload(data=b"d2")},
                    )
                ),
                # Update response completed
                WorkflowCommand(
                    update_response=UpdateResponse(
                        completed=Payload(data=b"e1"),
                    )
                ),
            ]
        ),
    )

    await PayloadVisitor().visit(Visitor(), comp)

    cmds = comp.successful.commands
    can = cmds[0].continue_as_new_workflow_execution
    assert can.arguments[0].metadata["visited"]
    assert can.headers["h1"].metadata["visited"]
    assert can.memo["m1"].metadata["visited"]

    sc = cmds[1].start_child_workflow_execution
    assert sc.input[0].metadata["visited"]
    assert sc.headers["h2"].metadata["visited"]
    assert sc.memo["m2"].metadata["visited"]

    se = cmds[2].signal_external_workflow_execution
    assert se.args[0].metadata["visited"]
    assert se.headers["h3"].metadata["visited"]

    sla = cmds[3].schedule_local_activity
    assert sla.arguments[0].metadata["visited"]
    assert sla.headers["h4"].metadata["visited"]

    ur = cmds[4].update_response
    assert ur.completed.metadata["visited"]


async def test_system_nexus_envelope_is_detected_in_generic_payload_field():
    class SystemNexusVisitor(Visitor):
        def __init__(self) -> None:
            self.visited_payload_count = 0
            self.system_envelope_count = 0

        async def visit_payload(self, payload: Payload) -> None:
            self.visited_payload_count += 1
            await super().visit_payload(payload)

        async def visit_payloads(self, payloads: MutableSequence[Payload]) -> None:
            self.visited_payload_count += len(payloads)
            await super().visit_payloads(payloads)

        async def visit_system_nexus_envelope(self, payload: Payload) -> None:
            _ = payload
            self.system_envelope_count += 1

    system_request = workflowservice_pb2.SignalWithStartWorkflowExecutionRequest(
        input=Payloads(payloads=[Payload(data=b"workflow-input")]),
    )
    data_converter = temporalio.converter.default()
    payload_converter = nexus_system._get_payload_converter(
        data_converter.payload_converter,
        data_converter.failure_converter,
    )
    system_payload = payload_converter.to_payload(system_request)
    assert system_payload is not None
    comp = WorkflowActivationCompletion(
        run_id="3",
        successful=Success(
            commands=[
                WorkflowCommand(
                    update_response=UpdateResponse(completed=system_payload),
                )
            ]
        ),
    )
    visitor = SystemNexusVisitor()

    await PayloadVisitor(concurrency_limit=3).visit(visitor, comp)

    completed = comp.successful.commands[0].update_response.completed
    assert completed.metadata["__temporal_system_payload"] == b"true"
    assert "visited" not in completed.metadata
    decoded = payload_converter.from_payload(completed)
    assert isinstance(
        decoded, workflowservice_pb2.SignalWithStartWorkflowExecutionRequest
    )
    assert decoded.input.payloads[0].metadata["visited"] == b"True"
    assert visitor.visited_payload_count == 1
    assert visitor.system_envelope_count == 1


async def test_system_nexus_envelope_without_payloads_is_visited():
    class SystemNexusVisitor(Visitor):
        def __init__(self) -> None:
            self.system_envelope_count = 0

        async def visit_system_nexus_envelope(self, payload: Payload) -> None:
            _ = payload
            self.system_envelope_count += 1

    response = workflowservice_pb2.SignalWithStartWorkflowExecutionResponse(
        run_id="test-run-id"
    )
    data_converter = temporalio.converter.default()
    payload_converter = nexus_system._get_payload_converter(
        data_converter.payload_converter,
        data_converter.failure_converter,
    )
    system_payload = payload_converter.to_payload(response)
    assert system_payload is not None
    completion = WorkflowActivationCompletion(
        run_id="3",
        successful=Success(
            commands=[
                WorkflowCommand(
                    update_response=UpdateResponse(completed=system_payload),
                )
            ]
        ),
    )
    visitor = SystemNexusVisitor()

    await PayloadVisitor().visit(visitor, completion)

    completed = completion.successful.commands[0].update_response.completed
    assert payload_converter.from_payload(completed) == response
    assert visitor.system_envelope_count == 1


async def test_unknown_system_nexus_payload_raises_application_error():
    data_converter = temporalio.converter.default()
    payload_converter = nexus_system._get_payload_converter(
        data_converter.payload_converter,
        data_converter.failure_converter,
    )
    system_payload = payload_converter.to_payload(
        workflowservice_pb2.StartWorkflowExecutionResponse(run_id="test-run-id")
    )
    assert system_payload is not None
    completion = WorkflowActivationCompletion(
        run_id="3",
        successful=Success(
            commands=[
                WorkflowCommand(
                    update_response=UpdateResponse(completed=system_payload),
                )
            ]
        ),
    )

    with pytest.raises(temporalio.exceptions.ApplicationError) as err:
        await PayloadVisitor().visit(Visitor(), completion)

    assert (
        err.value.message == "Unknown Temporal system payload: "
        "temporal.api.workflowservice.v1.StartWorkflowExecutionResponse"
    )
    assert not err.value.non_retryable


async def test_concurrent_throughput():
    """Demonstrate that concurrent visitation is faster than serialized for I/O-bound codecs."""
    N_CMDS = 10
    N_ARGS = 5
    SLEEP = 0.02

    class SlowVisitor(VisitorFunctions):
        def __init__(self, *, blocking: bool = False):
            self.visit_count = 0
            self._active = 0
            self.max_concurrent = 0
            self._blocking = blocking

        async def visit_payload(self, payload: Payload) -> None:
            return await self._visit(1)

        async def visit_payloads(self, payloads: MutableSequence[Payload]) -> None:
            return await self._visit(len(payloads))

        async def _visit(self, count: int) -> None:
            self._active += 1
            self.max_concurrent = max(self.max_concurrent, self._active)
            try:
                if self._blocking:
                    time.sleep(SLEEP * count)
                else:
                    await asyncio.sleep(SLEEP * count)
                self.visit_count += count
            finally:
                self._active -= 1

    completion = WorkflowActivationCompletion(
        run_id="1",
        successful=Success(
            commands=[
                WorkflowCommand(
                    schedule_activity=ScheduleActivity(
                        seq=i,
                        activity_id=str(i),
                        activity_type="",
                        task_queue="",
                        arguments=[
                            Payload(data=f"cmd_{i}_arg_{j}".encode())
                            for j in range(N_ARGS)
                        ],
                        priority=Priority(),
                    )
                )
                for i in range(N_CMDS)
            ]
        ),
    )

    visitor_default = SlowVisitor()
    await PayloadVisitor().visit(visitor_default, completion)

    assert visitor_default.visit_count == N_CMDS * N_ARGS
    assert visitor_default.max_concurrent == 1

    visitor_concurrent = SlowVisitor()
    await PayloadVisitor(concurrency_limit=5).visit(visitor_concurrent, completion)

    assert visitor_concurrent.visit_count == N_CMDS * N_ARGS
    assert visitor_concurrent.max_concurrent == 5


async def test_cancel_drains_background_tasks():
    """Cancelling visit() cancels in-flight tasks and awaits their cleanup."""
    tasks_started = 0
    tasks_cleaned_up = 0
    background_running = asyncio.Event()

    class SlowVisitor(VisitorFunctions):
        async def visit_payload(self, payload: Payload) -> None:
            pass

        async def visit_payloads(self, payloads: MutableSequence[Payload]) -> None:
            nonlocal tasks_started, tasks_cleaned_up
            tasks_started += 1
            background_running.set()
            try:
                await asyncio.sleep(10)
            finally:
                tasks_cleaned_up += 1

    completion = WorkflowActivationCompletion(
        run_id="1",
        successful=Success(
            commands=[
                WorkflowCommand(
                    schedule_activity=ScheduleActivity(
                        seq=i,
                        activity_id=str(i),
                        activity_type="",
                        task_queue="",
                        arguments=[Payload(data=f"arg_{i}".encode())],
                        priority=Priority(),
                    )
                )
                for i in range(5)
            ]
        ),
    )

    task = asyncio.create_task(
        PayloadVisitor(concurrency_limit=5).visit(SlowVisitor(), completion)
    )
    await background_running.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    # All started tasks ran their finally blocks before drain() returned.
    assert tasks_started > 0
    assert tasks_cleaned_up == tasks_started


async def test_system_nexus_envelope_visit_is_bounded():
    active_visits = 0
    max_active_visits = 0
    two_visits_started = asyncio.Event()
    release_visits = asyncio.Event()

    class SlowVisitor(VisitorFunctions):
        async def visit_payload(self, payload: Payload) -> None:
            await self._visit()

        async def visit_payloads(self, payloads: MutableSequence[Payload]) -> None:
            await self._visit()

        async def visit_system_nexus_envelope(self, payload: Payload) -> None:
            await self._visit()

        async def _visit(self) -> None:
            nonlocal active_visits, max_active_visits
            active_visits += 1
            max_active_visits = max(max_active_visits, active_visits)
            if active_visits == 2:
                two_visits_started.set()
            try:
                await release_visits.wait()
            finally:
                active_visits -= 1

    data_converter = temporalio.converter.default()
    payload_converter = nexus_system._get_payload_converter(
        data_converter.payload_converter, data_converter.failure_converter
    )
    system_request = workflowservice_pb2.SignalWithStartWorkflowExecutionRequest(
        input=Payloads(payloads=[Payload(data=b"workflow-input")]),
        signal_input=Payloads(payloads=[Payload(data=b"signal-input")]),
    )
    payload = payload_converter.to_payload(system_request)
    assert payload is not None
    completion = WorkflowActivationCompletion(
        run_id="1",
        successful=Success(
            commands=[
                WorkflowCommand(
                    schedule_nexus_operation=ScheduleNexusOperation(
                        seq=1,
                        endpoint=nexus_system.TEMPORAL_SYSTEM_ENDPOINT,
                        service="temporal.api.workflowservice.v1.WorkflowService",
                        operation="SignalWithStartWorkflowExecution",
                        input=payload,
                    ),
                )
            ],
        ),
    )

    task = asyncio.create_task(
        PayloadVisitor(concurrency_limit=2).visit(SlowVisitor(), completion)
    )
    await two_visits_started.wait()
    await asyncio.sleep(0)
    assert max_active_visits == 2

    release_visits.set()
    await task
    assert max_active_visits == 2


async def test_bridge_encoding():
    comp = WorkflowActivationCompletion(
        run_id="1",
        successful=Success(
            commands=[
                WorkflowCommand(
                    schedule_activity=ScheduleActivity(
                        seq=1,
                        activity_id="1",
                        activity_type="",
                        task_queue="",
                        headers={"foo": Payload(data=b"bar")},
                        arguments=[
                            Payload(data=b"repeated1"),
                            Payload(data=b"repeated2"),
                        ],
                        schedule_to_close_timeout=Duration(seconds=5),
                        priority=Priority(),
                    ),
                    user_metadata=UserMetadata(summary=Payload(data=b"Summary")),
                )
            ],
        ),
    )

    data_converter = dataclasses.replace(
        temporalio.converter.default(),
        payload_codec=SimpleCodec(),
    )

    await temporalio.bridge.worker.encode_completion(
        comp,
        data_converter,
        True,
        storage_concurrency_limit=1,
        context_free_data_converter=data_converter,
        namespace="default",
    )

    cmd = comp.successful.commands[0]
    sa = cmd.schedule_activity
    assert sa.headers["foo"].metadata["simple-codec"]
    assert len(sa.arguments) == 1
    assert sa.arguments[0].metadata["simple-codec"]

    assert cmd.user_metadata.summary.metadata["simple-codec"]


class _RecordingDriver(StorageDriver):
    def __init__(self) -> None:
        self.stored: list[tuple[StorageDriverStoreContext, Payload]] = []
        self.retrieved = 0

    def name(self) -> str:
        return "recording"

    async def store(
        self, context: StorageDriverStoreContext, payloads: Sequence[Payload]
    ) -> list[StorageDriverClaim]:
        claims = []
        for payload in payloads:
            claims.append(StorageDriverClaim(claim_data={"key": str(len(self.stored))}))
            self.stored.append(
                (context, Payload.FromString(payload.SerializeToString()))
            )
        return claims

    async def retrieve(
        self,
        context: StorageDriverRetrieveContext,
        claims: Sequence[StorageDriverClaim],
    ) -> list[Payload]:
        self.retrieved += len(claims)
        return [self.stored[int(claim.claim_data["key"])][1] for claim in claims]


def _append_completion(*commands: WorkflowCommand) -> WorkflowActivationCompletion:
    return WorkflowActivationCompletion(
        run_id="1",
        successful=Success(
            commands=[
                WorkflowCommand(
                    append_to_stream=AppendToStream(
                        seq=1,
                        bodies=[Payload(data=b"body1"), Payload(data=b"body2")],
                    )
                ),
                *commands,
            ]
        ),
    )


async def test_bridge_encoding_stream_bodies():
    calls: list[CodecCall] = []
    driver = _RecordingDriver()
    context_free = temporalio.converter.DataConverter(
        payload_codec=ContextCodec(calls),
        external_storage=ExternalStorage(drivers=[driver], payload_size_threshold=0),
    )
    context = temporalio.converter.WorkflowSerializationContext(
        namespace="default", workflow_id="workflow-id"
    )
    comp = _append_completion(
        WorkflowCommand(
            complete_workflow_execution=CompleteWorkflowExecution(
                result=Payload(data=b"result")
            )
        )
    )

    await temporalio.bridge.worker.encode_completion(
        comp,
        context_free.with_context(context),
        True,
        storage_concurrency_limit=1,
        context_free_data_converter=context_free,
        namespace="default",
    )

    # Each body gets its own codec call with no context, and stays out of external
    # storage, which still takes the result
    assert [call for call in calls if call[1] != context] == [
        ("encode", None, 1),
        ("encode", None, 1),
    ]
    assert [payload for _, payload in driver.stored] == [
        wrapped(Payload(data=b"result"), context)
    ]
    bodies = comp.successful.commands[0].append_to_stream.bodies
    assert await ContextCodec().decode(bodies) == [
        Payload(data=b"body1"),
        Payload(data=b"body2"),
    ]


async def test_bridge_encoding_stream_bodies_follow_operation_definition(
    monkeypatch: pytest.MonkeyPatch,
):
    operation_info = stream_service_workflow.__nexus_operation_registry__[
        ("temporal.api.streamservice.v1.StreamService", "AppendRecords")
    ]
    context = temporalio.converter.WorkflowSerializationContext(
        namespace="default", workflow_id="stream-owner"
    )
    target = temporalio.converter.StorageDriverWorkflowInfo(
        namespace="stream-namespace", id="stream-owner"
    )
    requests: list[AppendToStream] = []

    def serialization_context(
        request: AppendToStream,
    ) -> temporalio.converter.SerializationContext:
        requests.append(request)
        return context

    monkeypatch.setattr(operation_info, "serialization_context", serialization_context)
    monkeypatch.setattr(operation_info, "storage_target", lambda _: target)
    calls: list[CodecCall] = []
    driver = _RecordingDriver()
    converter = temporalio.converter.DataConverter(
        payload_codec=ContextCodec(calls),
        external_storage=ExternalStorage(drivers=[driver], payload_size_threshold=0),
    )
    comp = _append_completion()

    await temporalio.bridge.worker.encode_completion(
        comp,
        converter,
        True,
        storage_concurrency_limit=1,
        context_free_data_converter=converter,
        namespace="default",
    )

    assert requests == [comp.successful.commands[0].append_to_stream]
    assert calls and all(call[1] == context and call[2] == 1 for call in calls)
    assert [store_context for store_context, _ in driver.stored] == [
        StorageDriverStoreContext(namespace="default", target=target)
    ] * 2


def test_stream_operations_declare_no_context_or_storage_target():
    # Client code gives a Record body no context and no external storage, and the
    # Worker gives the factories a Workflow command, not the request model. A Stream
    # operation that declares either needs both changed first.
    for operation in ["AppendRecords", "ReadRecords"]:
        operation_info = stream_service_workflow.__nexus_operation_registry__[
            ("temporal.api.streamservice.v1.StreamService", operation)
        ]
        assert operation_info.serialization_context is None
        assert operation_info.storage_target is None


async def test_bridge_decoding_stream_bodies():
    calls: list[CodecCall] = []
    driver = _RecordingDriver()
    context_free = temporalio.converter.DataConverter(
        payload_codec=ContextCodec(calls),
        external_storage=ExternalStorage(drivers=[driver], payload_size_threshold=0),
    )
    context = temporalio.converter.WorkflowSerializationContext(
        namespace="default", workflow_id="workflow-id"
    )
    to_payload = temporalio.converter.PayloadConverter.default.to_payload
    reference = to_payload(ExternalStorageReference(driver_name=driver.name()))
    marked = Payload.FromString(reference.SerializeToString())
    marked.metadata[_REFERENCE_MARKER_KEY] = b"true"
    bodies = [wrapped(Payload(data=b"body")), reference, marked]
    act = _read_activation(bodies)

    await temporalio.bridge.worker.decode_activation(
        act,
        context_free.with_context(context),
        True,
        storage_concurrency_limit=1,
        context_free_data_converter=context_free,
    )

    # Each body gets its own codec call with no context, and bodies that look like
    # references stay out of external storage
    assert calls == [("decode", None, 1)] * 3
    assert driver.retrieved == 0
    records = act.jobs[0].resolve_stream_read.page.records
    assert [record.body for record in records] == [
        Payload(data=b"body"),
        reference,
        marked,
    ]


async def test_bridge_decoding_stream_bodies_follow_operation_definition(
    monkeypatch: pytest.MonkeyPatch,
):
    operation_info = stream_service_workflow.__nexus_operation_registry__[
        ("temporal.api.streamservice.v1.StreamService", "ReadRecords")
    ]
    context = temporalio.converter.WorkflowSerializationContext(
        namespace="default", workflow_id="stream-owner"
    )
    target = temporalio.converter.StorageDriverWorkflowInfo(
        namespace="default", id="stream-owner"
    )
    requests: list[ResolveStreamRead] = []

    def serialization_context(
        request: ResolveStreamRead,
    ) -> temporalio.converter.SerializationContext:
        requests.append(request)
        return context

    monkeypatch.setattr(operation_info, "serialization_context", serialization_context)
    monkeypatch.setattr(operation_info, "storage_target", lambda _: target)
    calls: list[CodecCall] = []
    driver = _RecordingDriver()
    converter = temporalio.converter.DataConverter(
        payload_codec=ContextCodec(calls),
        external_storage=ExternalStorage(drivers=[driver], payload_size_threshold=0),
    )
    writer = converter.with_context(context)
    [body] = await writer._encode_payload_sequence([Payload(data=b"body")])
    [body] = await writer._external_store_payload_sequence([body])
    [body] = await writer._encode_reference_payload_sequence([body])
    act = _read_activation([body])
    calls.clear()

    await temporalio.bridge.worker.decode_activation(
        act,
        converter,
        True,
        storage_concurrency_limit=1,
        context_free_data_converter=converter,
    )

    assert requests == [act.jobs[0].resolve_stream_read]
    assert calls and all(call[1] == context and call[2] == 1 for call in calls)
    assert driver.retrieved == 1
    [record] = act.jobs[0].resolve_stream_read.page.records
    assert record.body == Payload(data=b"body")


def _read_activation(bodies: Sequence[Payload]) -> WorkflowActivation:
    return WorkflowActivation(
        jobs=[
            WorkflowActivationJob(
                resolve_stream_read=ResolveStreamRead(
                    seq=1,
                    page=StreamPage(
                        records=[StreamRecord(body=body) for body in bodies]
                    ),
                )
            )
        ]
    )
