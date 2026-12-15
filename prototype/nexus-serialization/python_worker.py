import asyncio
import sys
from dataclasses import dataclass
from datetime import timedelta

import nexusrpc
from nexusrpc.handler import StartOperationContext, service_handler, sync_operation

from temporalio import activity, nexus, workflow
from temporalio.client import Client, WorkflowUpdateStage
from temporalio.exceptions import ApplicationError
from temporalio.worker import Worker


@dataclass
class Report:
    value: str
    fail: bool
    reject: bool = False


@workflow.defn
class ReportWorkflow:
    @workflow.run
    async def run(self, request: Report) -> str:
        if request.fail:
            raise ApplicationError("workflow failed", request.value, non_retryable=True)
        return request.value


@workflow.defn
class UpdateWorkflow:
    @workflow.run
    async def run(self) -> None:
        await workflow.wait_condition(lambda: False)

    @workflow.update
    async def report(self, request: Report) -> str:
        if request.fail:
            raise ApplicationError("update failed", request.value, non_retryable=True)
        return request.value

    @report.validator
    def validate_report(self, request: Report) -> None:
        if request.reject:
            raise ApplicationError("update rejected", request.value, non_retryable=True)


@activity.defn
async def create_report(request: Report) -> str:
    activity.heartbeat("started")
    if request.fail:
        raise ApplicationError("activity failed", request.value, non_retryable=True)
    return request.value


@service_handler(name="http-nexus-service")
class Reports:
    @sync_operation(name="echo")
    async def echo(self, context: StartOperationContext, request: Report) -> str:
        if request.fail:
            raise nexusrpc.OperationError(
                "sync failed", state=nexusrpc.OperationErrorState.FAILED
            ) from ApplicationError("sync failed", request.value, non_retryable=True)
        return request.value

    @nexus.workflow_run_operation(name="workflow")
    async def start_workflow(
        self, context: nexus.WorkflowRunOperationContext, request: Report
    ) -> nexus.WorkflowHandle[str]:
        return await context.start_workflow(
            ReportWorkflow.run, request, id=request.value
        )

    @nexus.temporal_operation(name="update")
    async def update(
        self, client: nexus.TemporalNexusClient, request: Report
    ) -> nexus.TemporalOperationResult[str]:
        return await client.start_workflow_update(
            request.value,
            UpdateWorkflow.report,
            request,
            wait_for_stage=WorkflowUpdateStage.ACCEPTED,
            update_id=request.value,
        )

    @nexus.temporal_operation(name="activity")
    async def start_activity(
        self, client: nexus.TemporalNexusClient, request: Report
    ) -> nexus.TemporalOperationResult[str]:
        return await client.start_activity(
            create_report,
            request,
            id=request.value,
            start_to_close_timeout=timedelta(seconds=10),
        )


async def main(host: str, namespace: str, queue: str) -> None:
    client = await Client.connect(host, namespace=namespace)
    await Worker(
        client,
        task_queue=queue,
        nexus_service_handlers=[Reports()],
        workflows=[ReportWorkflow, UpdateWorkflow],
        activities=[create_report],
    ).run()


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:]))
