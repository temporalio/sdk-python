"""Fixtures for ``tests/testing/`` test files."""

from collections.abc import AsyncGenerator, Sequence

import pytest_asyncio

from temporalio.testing import WorkflowEnvironment
from tests import DEV_SERVER_DOWNLOAD_VERSION

SCHEDULE_DEV_SERVER_DOWNLOAD_VERSION = "v1.9.4-time-skipping"
"""Schedule time skipping needs a newer server than the repo-wide pin, which
silently ignores a schedule's time skipping config."""

_WORKFLOW_TIME_SKIPPING_ARGS: Sequence[str] = (
    # Both spellings: the key was renamed, and a server ignores keys it does not
    # recognise, so this works either side of the rename.
    "--dynamic-config-value",
    "frontend.WorkflowTimeSkippingEnabled=true",
    "--dynamic-config-value",
    "system.workflowTimeSkippingEnabled=true",
)

_SCHEDULE_TIME_SKIPPING_ARGS: Sequence[str] = (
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
)


@pytest_asyncio.fixture(scope="module")  # type: ignore[reportUntypedFunctionDecorator]
async def ts_env() -> AsyncGenerator[WorkflowEnvironment, None]:
    """Module-scoped time-skipping V2 dev server, shared across tests in a file."""
    async with await WorkflowEnvironment.start_time_skipping_v2(
        dev_server_download_version=SCHEDULE_DEV_SERVER_DOWNLOAD_VERSION,
        dev_server_extra_args=[
            *_WORKFLOW_TIME_SKIPPING_ARGS,
            *_SCHEDULE_TIME_SKIPPING_ARGS,
        ],
    ) as workflow_env:
        yield workflow_env
