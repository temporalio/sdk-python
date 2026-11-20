"""Fixtures for ``tests/testing/`` test files."""

from collections.abc import AsyncGenerator

import pytest_asyncio

from temporalio.testing import WorkflowEnvironment
from tests import DEV_SERVER_DOWNLOAD_VERSION

SCHEDULE_DEV_SERVER_DOWNLOAD_VERSION = "v1.9.4-time-skipping"
"""Schedule time skipping needs a newer server than the repo-wide pin, which
accepts a schedule's time skipping config and then ignores it."""


@pytest_asyncio.fixture(scope="module")  # type: ignore[reportUntypedFunctionDecorator]
async def ts_env() -> AsyncGenerator[WorkflowEnvironment, None]:
    """Module-scoped time-skipping V2 dev server, shared across tests in a file."""
    async with await WorkflowEnvironment.start_time_skipping_v2(
        dev_server_download_version=DEV_SERVER_DOWNLOAD_VERSION,
        dev_server_extra_args=[
            "--dynamic-config-value",
            "frontend.WorkflowTimeSkippingEnabled=true",
        ],
    ) as workflow_env:
        yield workflow_env


@pytest_asyncio.fixture(scope="module")  # type: ignore[reportUntypedFunctionDecorator]
async def ts_schedule_env() -> AsyncGenerator[WorkflowEnvironment, None]:
    """Module-scoped V2 dev server with the CHASM scheduler turned on."""
    async with await WorkflowEnvironment.start_time_skipping_v2(
        dev_server_download_version=SCHEDULE_DEV_SERVER_DOWNLOAD_VERSION,
        dev_server_extra_args=[
            # Both spellings of the workflow key: it was renamed, and a server
            # ignores keys it does not recognise, so this works either side.
            "--dynamic-config-value",
            "frontend.WorkflowTimeSkippingEnabled=true",
            "--dynamic-config-value",
            "system.workflowTimeSkippingEnabled=true",
            "--dynamic-config-value",
            "system.chasmSchedulerTimeSkippingEnabled=true",
            "--dynamic-config-value",
            "history.enableCHASMSchedulerTimeSkipping=true",
            "--dynamic-config-value",
            "history.enableCHASMSchedulerCreation=true",
            "--dynamic-config-value",
            "history.chasmSchedulerCreationRolloutPercent=100",
            "--dynamic-config-value",
            "history.enableCHASMSchedulerRouting=true",
        ],
    ) as workflow_env:
        yield workflow_env
