"""Private workflow compatibility flags and their runtime context."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from enum import IntEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from temporalio.worker._workflow_instance import _WorkflowInstanceImpl


class _WorkflowLogicFlag(IntEnum):
    """Flags recorded in workflow task metadata to preserve replay behavior."""

    # Raise cancellation errors even when the activity result is already available.
    # Added in version 1.13.0.
    # Not enabled by default.
    RAISE_ON_CANCELLING_COMPLETED_ACTIVITY = 1
    # Process all activation jobs in one batch instead of separate batches by job type.
    # Added in version 1.31.0.
    # Enabled by default in version 1.36.0. Removed from default in version 1.36.1.
    PROCESS_WORKFLOW_ACTIVATION_JOBS_AS_SINGLE_BATCH = 2
    # Recognize sandbox proxies for datetime type hints during payload decoding.
    # Added on 2026-11-05.
    # Not enabled by default.
    # TODO: Enable DECODE_DATETIME_PROXIES by default after version 1.36.0 is released.
    # Remove the explicit overrides for this flag from tests/worker/test_workflow_flags.py
    # when enabling it. Then remove this reminder.
    DECODE_DATETIME_PROXIES = 3
    # Apply all activation jobs before running workflow tasks, as flag 2 does.
    # Send cancellation only to the task that receives it. Flag 2 checks for
    # cancellation across the workflow, so it also cancels shielded waits.
    # When a child workflow or Nexus operation start resolves with the
    # cancellation, send a cancel request to it. Flag 2 sends none.
    # Added on 2026-11-30.
    # Not enabled by default.
    # TODO: When enabling APPLY_ACTIVATION_JOBS_BEFORE_RUNNING_TASKS by default,
    # remove the explicit overrides for this flag from the tests. The changelog
    # must also name the minimum SDK version that replays histories with this
    # flag, because older SDKs can give different replay results without a
    # nondeterminism error. It must also list the behavior changes from
    # docs/workflow-logic-flags.md, because users see them only after that
    # release. Then remove this reminder.
    APPLY_ACTIVATION_JOBS_BEFORE_RUNNING_TASKS = 4


_DEFAULT_ENABLED_WORKFLOW_LOGIC_FLAGS: frozenset[_WorkflowLogicFlag] = frozenset()


@dataclass(frozen=True)
class _WorkflowFlagContext:
    _runtime: _WorkflowInstanceImpl

    def is_flag_enabled(self, flag: _WorkflowLogicFlag) -> bool:
        """Consult live runtime state, not the state at context creation."""
        return self._runtime._workflow_logic_flag_enabled(flag)


_current_workflow_flags: ContextVar[_WorkflowFlagContext | None] = ContextVar(
    "temporal_workflow_flags", default=None
)


@contextmanager
def _workflow_flag_scope(  # type:ignore[reportUnusedFunction]
    *,
    runtime: _WorkflowInstanceImpl,
) -> Generator[None]:
    """Expose live flag decisions without inheriting another workflow's state."""
    context = _WorkflowFlagContext(
        _runtime=runtime,
    )
    token = _current_workflow_flags.set(context)
    try:
        yield
    finally:
        _current_workflow_flags.reset(token)
