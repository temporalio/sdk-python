"""Per-workflow and -schedule time-skipping API and testing helper."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any

import google.protobuf.field_mask_pb2

import temporalio.api.common.v1
import temporalio.api.enums.v1.event_type_pb2 as _event_type
import temporalio.api.schedule.v1
import temporalio.api.workflow.v1
import temporalio.api.workflowservice.v1
import temporalio.client
from temporalio.api.enums.v1.time_skipping_pb2 import FastForwardPollingResult
from temporalio.common import (
    FastForwardConfig,
    TimeSkippingConfig,
    TimeSkippingFastForwardInfo,
    TimeSkippingInfo,
)

__all__ = [
    "SCHEDULE_FAST_FORWARD_POLL_TIMEOUT",
    "FastForwardConfig",
    "FastForwardInterruptedError",
    "ScheduleFastForwardPollResult",
    "TimeSkipper",
    "TimeSkippingConfig",
    "TimeSkippingFastForwardInfo",
    "TimeSkippingInfo",
]


class FastForwardInterruptedError(RuntimeError):
    """A fast-forward was interrupted by its target ending first.

    Raised when a workflow ends (completed, failed, timed out or terminated)
    before its fast-forward reaches the target time, and when a schedule's
    ``end_at`` falls before that target time, leaving part of the skipped
    span with no schedule left to act.

    .. warning::
       This API is experimental and unstable.
    """


@dataclass(frozen=True)
class ScheduleFastForwardPollResult:
    """Outcome of waiting for a schedule's fast-forward.

    A fast-forward that stops without completing is reported as a
    :py:class:`ScheduleFastForwardPollResult` rather than as an error.

    .. warning::
       This API is experimental and unstable.
    """

    completed: bool
    """True when the fast-forward completed its full duration."""

    failed_reason: str = ""
    """Why the fast-forward stopped without completing. Empty when
    :py:attr:`completed` is true."""

    fast_forward_info: TimeSkippingFastForwardInfo | None = None
    """The fast-forward the schedule is on now, which is not necessarily the
    one that was waited for. `None` when the schedule reports none."""


_SCHEDULE_FAST_FORWARD_POLL_INTERVAL = timedelta(milliseconds=100)
"""Schedules have no long-poll RPC, so their fast-forwards are watched by
re-describing the schedule on this interval."""


_EXECUTION_ENDED_REASON = "the execution ended before the fast-forward completed"
"""The server's ``failed_reason`` when a fast-forward's execution ended first."""

SCHEDULE_FAST_FORWARD_POLL_TIMEOUT = timedelta(seconds=60)
"""Default deadline for :py:meth:`TimeSkipper.poll_schedule_fast_forward`."""


_TERMINAL_EVENT_TYPES = frozenset(
    {
        _event_type.EVENT_TYPE_WORKFLOW_EXECUTION_COMPLETED,
        _event_type.EVENT_TYPE_WORKFLOW_EXECUTION_FAILED,
        _event_type.EVENT_TYPE_WORKFLOW_EXECUTION_TIMED_OUT,
        _event_type.EVENT_TYPE_WORKFLOW_EXECUTION_TERMINATED,
        _event_type.EVENT_TYPE_WORKFLOW_EXECUTION_CANCELED,
        _event_type.EVENT_TYPE_WORKFLOW_EXECUTION_CONTINUED_AS_NEW,
    }
)


class TimeSkipper:
    """Client wrapper for per-workflow time skipping.

    .. warning::
       This API is experimental and unstable.

    Wraps a client with an interceptor that stamps a `TimeSkippingConfig`
    on every workflow started through :py:attr:`client`.

    Workflows:

    - :py:meth:`fast_forward`: advance a running workflow's virtual clock and
      wait for the fast-forward to complete.
    - :py:meth:`get_time_skipping_info`: the server's view of a workflow's
      time skipping.
    - :py:meth:`get_current_time`: a workflow's virtual clock.
    - :py:meth:`with_time_skipping_disabled`: stop stamping newly started
      workflows for the duration of a block.

    Schedules:

    - :py:meth:`fast_forward_schedule`: advance a schedule's virtual clock and
      wait for the fast-forward.
    - :py:meth:`poll_schedule_fast_forward`: wait for a fast-forward issued
      elsewhere, bounded by a deadline.
    - :py:meth:`set_schedule_time_skipping_config`: set or clear a schedule's
      configuration.
    - :py:meth:`get_schedule_time_skipping_info`: the server's view of a
      schedule's time skipping.
    - :py:meth:`get_schedule_current_time`: a schedule's virtual clock.

    In tests, the same functionality is available via
    :py:class:`WorkflowEnvironment.start_time_skipping_v2`. Use
    ``TimeSkipper`` directly outside test environments.
    """

    def __init__(
        self,
        client: temporalio.client.Client,
        *,
        config: TimeSkippingConfig = TimeSkippingConfig(),
    ) -> None:
        """Create a time skipper.

        Args:
            client: Client to wrap. A cloned client is created; the original
                is untouched.
            config: Default config stamped on every workflow started via
                :py:attr:`client`.
        """
        self._config = config
        self._ts_enabled = True
        client_config = client.config()
        client_config["interceptors"] = [
            *client_config["interceptors"],
            _TimeSkippingConfigInterceptor(self),
        ]
        self._client = temporalio.client.Client(**client_config)

    @property
    def client(self) -> temporalio.client.Client:
        """Client that stamps time-skipping config on every started workflow."""
        return self._client

    @property
    def config(self) -> TimeSkippingConfig:
        """Configuration applied to future start_workflow calls."""
        return self._config

    @config.setter
    def config(self, value: TimeSkippingConfig) -> None:
        self._config = value

    async def fast_forward(
        self,
        handle: temporalio.client.WorkflowHandle[Any, Any],
        duration: timedelta | float | None = None,
        /,
        *,
        enable_propagation: bool = False,
    ) -> bool:
        """Issue a fast-forward on a workflow and wait for it to complete.

        Sends an ``UpdateWorkflowExecutionOptions`` with the new
        ``TimeSkippingConfig``. For a bounded ``duration``, long-polls
        ``PollWorkflowExecutionTimeSkipping`` for completion, which
        follows the workflow across multiple runs.

        Args:
            handle: Target workflow execution.
            duration: One-shot advance by this amount (``timedelta`` or
                seconds as a ``float``). If ``None``, enable unbounded
                skipping and wait for the workflow to terminate.
            enable_propagation: Apply the fast-forward's target time to this
                workflow's children too. The wait still covers only this
                workflow; children reach the target at their own physical
                times, so poll each one you need to wait for.

                Rejected when ``duration`` is ``None``: unbounded skipping
                sends no fast-forward for the flag to live on. Children of an
                unbounded workflow inherit skipping through
                :py:attr:`TimeSkippingConfig.disable_propagation` instead,
                which is already off by default.

        Returns:
            For a bounded ``duration``: True if the fast-forward completes.
            For ``duration=None``: always False (there is no fast-forward
            completion to observe; the call waits until the workflow's
            terminal event).

        Raises:
            ValueError: If ``enable_propagation`` is set without a ``duration``.
            FastForwardInterruptedError: If the workflow chain ends before the
                fast-forward reaches its target.
            RuntimeError: If a later fast-forward overrides this one.
        """
        if duration is not None and not isinstance(duration, timedelta):
            duration = timedelta(seconds=duration)
        if duration is None:
            if enable_propagation:
                raise ValueError(
                    "enable_propagation needs a duration: it sets a field on the "
                    "fast-forward, and unbounded skipping sends no fast-forward. "
                    "Children inherit unbounded skipping via the config's "
                    "disable_propagation, which is off by default."
                )
            return await self._wait_for_unbounded_fast_forward_completion(handle)
        fast_forward_id = str(uuid.uuid4())
        await self._update_time_skipping_config(
            handle,
            TimeSkippingConfig(
                enabled=True,
                fast_forward_config=FastForwardConfig(
                    id=fast_forward_id,
                    duration=duration,
                    enable_propagation=enable_propagation,
                ),
                disable_propagation=self._config.disable_propagation,
                max_session_skip_count=self._config.max_session_skip_count,
            ),
        )
        return await self._poll_fast_forward_completion(handle, fast_forward_id)

    async def _wait_for_unbounded_fast_forward_completion(
        self,
        handle: temporalio.client.WorkflowHandle[Any, Any],
    ) -> bool:
        """Enable unbounded time skipping and wait for the workflow to terminate.

        There is no fast-forward id to poll on, so we watch history events
        for a terminal event on the current run. Always returns False —
        unbounded skipping has no completion event of its own; the wait
        ends on the workflow's terminal event.
        """
        await self._update_time_skipping_config(
            handle,
            TimeSkippingConfig(
                enabled=True,
                disable_propagation=self._config.disable_propagation,
                max_session_skip_count=self._config.max_session_skip_count,
            ),
        )
        async for event in handle.fetch_history_events(wait_new_event=True):
            if event.event_type in _TERMINAL_EVENT_TYPES:
                return False
        return False

    async def _poll_fast_forward_completion(
        self,
        handle: temporalio.client.WorkflowHandle[Any, Any],
        fast_forward_id: str,
    ) -> bool:
        """Long-poll for a bounded fast-forward to complete.

        Passes ``run_id=""`` so the server resolves to the current run in
        the chain (retry / CAN / cron) and follows the FF across the chain
        boundary. Retries on server-side long-poll timeout until a
        terminal poll result arrives.
        """
        req = (
            temporalio.api.workflowservice.v1.PollWorkflowExecutionTimeSkippingRequest(
                namespace=self._client.namespace,
                workflow_execution=temporalio.api.common.v1.WorkflowExecution(
                    workflow_id=handle.id,
                    run_id="",
                ),
                fast_forward_id=fast_forward_id,
            )
        )
        while True:
            resp = await self._client.workflow_service.poll_workflow_execution_time_skipping(
                req, retry=True
            )
            if (
                resp.fast_forward_polling_result
                == FastForwardPollingResult.FAST_FORWARD_POLLING_RESULT_FAST_FORWARD_COMPLETED
            ):
                return True
            if (
                resp.fast_forward_polling_result
                == FastForwardPollingResult.FAST_FORWARD_POLLING_RESULT_FAST_FORWARD_FAILED
            ):
                # An ID mismatch means this fast-forward was overridden by a laster one,
                # so raise in that case; otherwise, return False.
                if "fast_forward_id does not match" in resp.failed_reason:
                    raise RuntimeError(
                        f"PollWorkflowExecutionTimeSkipping failed for id "
                        f"{fast_forward_id!r}: {resp.failed_reason}: overridden by a "
                        "later fast-forward."
                    )
                # The workflow finished before the fast-forward reached its
                # target, so the time that was asked for was not fully skipped.
                if _EXECUTION_ENDED_REASON in resp.failed_reason:
                    raise FastForwardInterruptedError(
                        f"fast-forward {fast_forward_id!r} on workflow "
                        f"{handle.id!r} was interrupted: {resp.failed_reason}"
                    )
                return False

    async def get_time_skipping_info(
        self,
        handle: temporalio.client.WorkflowHandle[Any, Any],
    ) -> temporalio.api.common.v1.TimeSkippingInfo | None:
        """Fetch a workflow's `TimeSkippingInfo` via ``DescribeWorkflowExecution``.

        Returns `None` if time skipping has never been enabled on the
        workflow.
        """
        desc = await handle.describe()
        ext = desc.raw_description.workflow_extended_info
        if not ext.HasField("time_skipping_info"):
            return None
        return ext.time_skipping_info

    async def get_current_time(
        self,
        handle: temporalio.client.WorkflowHandle[Any, Any],
    ) -> datetime:
        """Get a workflow's current virtual time.

        Reads ``TimeSkippingInfo.current_time`` via
        :py:meth:`get_time_skipping_info`. If time skipping has never been
        enabled on the workflow, falls back to wall-clock time (the two
        coincide when no skipping has ever happened).
        """
        tsi = await self.get_time_skipping_info(handle)
        if tsi is None:
            return datetime.now(timezone.utc)
        return tsi.current_time.ToDatetime().replace(tzinfo=timezone.utc)

    async def _update_time_skipping_config(
        self,
        handle: temporalio.client.WorkflowHandle[Any, Any],
        config: TimeSkippingConfig,
    ) -> temporalio.api.workflowservice.v1.UpdateWorkflowExecutionOptionsResponse:
        """Replace the stored time-skipping config for a running workflow.

        The server accepts the whole ``TimeSkippingConfig`` field only, so
        callers must send a complete config. Public callers should use
        :py:meth:`fast_forward`.
        """
        return await self._client.workflow_service.update_workflow_execution_options(
            temporalio.api.workflowservice.v1.UpdateWorkflowExecutionOptionsRequest(
                namespace=self._client.namespace,
                workflow_execution=temporalio.api.common.v1.WorkflowExecution(
                    workflow_id=handle.id,
                    run_id=handle.run_id or "",
                ),
                workflow_execution_options=temporalio.api.workflow.v1.WorkflowExecutionOptions(
                    time_skipping_config=config._to_proto(),
                ),
                update_mask=google.protobuf.field_mask_pb2.FieldMask(
                    paths=["time_skipping_config"],
                ),
                identity=self._client.identity,
            ),
            retry=True,
        )

    async def set_schedule_time_skipping_config(
        self,
        handle: temporalio.client.ScheduleHandle,
        config: TimeSkippingConfig | None,
        /,
    ) -> None:
        """Replace a schedule's time-skipping configuration.

        Args:
            handle: Target schedule.
            config: Configuration to apply. `None` clears it; the server reads
                an absent config as "leave it alone", so this sends an explicitly
                disabled one instead.
        """
        proto = (
            config._to_proto()
            if config is not None
            else temporalio.api.common.v1.TimeSkippingConfig(enabled=False)
        )
        await self._client.workflow_service.patch_schedule(
            temporalio.api.workflowservice.v1.PatchScheduleRequest(
                namespace=self._client.namespace,
                schedule_id=handle.id,
                patch=temporalio.api.schedule.v1.SchedulePatch(
                    time_skipping_config=proto,
                ),
                identity=self._client.identity,
                request_id=str(uuid.uuid4()),
            ),
            retry=True,
        )

    async def get_schedule_time_skipping_info(
        self,
        handle: temporalio.client.ScheduleHandle,
    ) -> TimeSkippingInfo | None:
        """Fetch a schedule's `TimeSkippingInfo` via ``DescribeSchedule``.

        Returns:
            The schedule's time-skipping state, or ``None`` if time skipping has
            never been enabled on it.
        """
        desc = await handle.describe()
        return desc.info.time_skipping_info

    async def get_schedule_current_time(
        self,
        handle: temporalio.client.ScheduleHandle,
    ) -> datetime:
        """Get a schedule's current virtual time.

        Returns:
            The schedule's virtual clock, falling back to wall-clock time when
            it has never had time skipping enabled.
        """
        info = await self.get_schedule_time_skipping_info(handle)
        if info is None:
            return datetime.now(timezone.utc)
        return info.current_time

    async def fast_forward_schedule(
        self,
        handle: temporalio.client.ScheduleHandle,
        duration: timedelta | float,
        /,
        *,
        timeout: timedelta | float | None = SCHEDULE_FAST_FORWARD_POLL_TIMEOUT,
        enable_propagation: bool = False,
    ) -> bool:
        """Advance a schedule's virtual clock and wait for the fast-forward.

        Args:
            handle: Target schedule.
            duration: Advance by this amount (`timedelta`, or seconds as a
                `float`). Must be positive: a schedule has no terminal state to
                skip to, so the server rejects unbounded time skipping on one.
            timeout: How long to wait for the fast-forward, as passed to
                :py:meth:`poll_schedule_fast_forward`. `None` waits forever.
            enable_propagation: Apply the fast-forward's target time to the
                workflows this schedule starts. The wait still covers only the
                schedule; each action reaches the target at its own physical
                time, so poll each one you need to wait for.

        Returns:
            True once the fast-forward reaches its target, and False if it
            stopped first — time skipping switched off, or the session's skip
            budget spent.

        Raises:
            ValueError: If ``duration`` is not positive.
            FastForwardInterruptedError: If the schedule's ``end_at`` falls
                before the fast-forward's target time.
            RuntimeError: If a later fast-forward replaced this one, which means
                this one can never complete.
            TimeoutError: If ``timeout`` elapses first. The message says what the
                schedule was last seen doing.
        """
        if not isinstance(duration, timedelta):
            duration = timedelta(seconds=duration)
        if duration <= timedelta():
            raise ValueError(
                f"Duration must be positive, got {duration}: a schedule has no "
                "terminal state to skip to, so the server rejects unbounded time "
                "skipping on one"
            )
        fast_forward_id = str(uuid.uuid4())
        config = TimeSkippingConfig(
            enabled=True,
            fast_forward_config=FastForwardConfig(
                id=fast_forward_id,
                duration=duration,
                enable_propagation=enable_propagation,
            ),
        )
        # A write replaces the whole config, so carry over the fields it would
        # otherwise reset.
        current = await self.get_schedule_time_skipping_info(handle)
        if current is not None and current.effective_config is not None:
            config = replace(
                config,
                disable_propagation=current.effective_config.disable_propagation,
                max_session_skip_count=current.effective_config.max_session_skip_count,
            )
        await self.set_schedule_time_skipping_config(handle, config)
        result = await self.poll_schedule_fast_forward(
            handle, fast_forward_id, timeout=timeout
        )
        current_info = result.fast_forward_info
        if current_info is not None and current_info.id not in ("", fast_forward_id):
            raise RuntimeError(
                f"Fast-forward {fast_forward_id!r} was replaced by "
                f"{current_info.id!r} on schedule {handle.id!r}: {result.failed_reason}"
            )
        return result.completed

    async def poll_schedule_fast_forward(
        self,
        handle: temporalio.client.ScheduleHandle,
        fast_forward_id: str,
        /,
        *,
        timeout: timedelta | float | None = SCHEDULE_FAST_FORWARD_POLL_TIMEOUT,
    ) -> ScheduleFastForwardPollResult:
        """Wait for a fast-forward on a schedule to finish.

        This is a client-side poll.

        A poll on a fast-forward that stops without completing returns a result
        with :py:attr:`ScheduleFastForwardPollResult.failed_reason` set, not as an
        exception.

        The loop ignores the schedule's state until it has gotten a server
        response containing the ``fast_forward_id`` that it's waiting for.

        Args:
            handle: Target schedule.
            fast_forward_id: The `FastForwardConfig.id` to wait for.
            timeout: How long to wait. `None` waits forever.

        Returns:
            The outcome of the wait.

        Raises:
            ValueError: If ``fast_forward_id`` is empty.
            FastForwardInterruptedError: If the schedule's ``end_at`` falls
                before the fast-forward's target time. The clock still reached
                the target; part of the span it skipped had no schedule left
                to fire into.
            TimeoutError: If ``timeout`` elapses first. The message says what the
                schedule was last seen doing, since a schedule's clock only
                advances while it is idle.
        """
        if not fast_forward_id:
            raise ValueError("fast_forward_id is required")
        if timeout is not None and not isinstance(timeout, timedelta):
            timeout = timedelta(seconds=timeout)
        deadline = (
            None
            if timeout is None
            else asyncio.get_running_loop().time() + timeout.total_seconds()
        )
        # Set to true once we confirm that our config write has happened.
        observed_own_write = False
        # Kept for the timeout message.
        last_paused = False
        last_actions = 0
        last_reported_id = ""
        while True:
            desc = await handle.describe()
            last_paused = desc.schedule.state.paused
            last_actions = desc.info.num_actions
            info = desc.info.time_skipping_info
            current_info = None if info is None else info.fast_forward_info
            if current_info is not None and current_info.id:
                last_reported_id = current_info.id
            if current_info is not None and current_info.id == fast_forward_id:
                observed_own_write = True
                if current_info.has_completed:
                    # The clock reached the target, but the schedule may have
                    # expired partway: the rest was skipped with nothing left
                    # to fire into.
                    stopped = self._schedule_expired_before_target(
                        desc, current_info.target_time
                    )
                    if stopped is not None:
                        raise FastForwardInterruptedError(
                            f"fast-forward {fast_forward_id!r} on schedule "
                            f"{handle.id!r} was interrupted: {stopped}"
                        )
                    return ScheduleFastForwardPollResult(
                        completed=True, fast_forward_info=current_info
                    )
            elif observed_own_write and current_info is not None and current_info.id:
                return ScheduleFastForwardPollResult(
                    completed=False,
                    failed_reason=(
                        f"the schedule's current fast-forward is {current_info.id!r}, "
                        "so this one was replaced by a later call"
                    ),
                    fast_forward_info=current_info,
                )
            if (
                observed_own_write
                and info is not None
                and info.effective_config is not None
                and not info.effective_config.enabled
            ):
                return ScheduleFastForwardPollResult(
                    completed=False,
                    failed_reason=(
                        "time skipping is no longer enabled on this schedule — it "
                        "was either disabled by another caller or stopped because "
                        "max_session_skip_count was reached"
                    ),
                    fast_forward_info=current_info,
                )
            if deadline is not None and asyncio.get_running_loop().time() >= deadline:
                raise TimeoutError(
                    self._schedule_fast_forward_timeout_message(
                        handle,
                        fast_forward_id,
                        observed_own_write=observed_own_write,
                        paused=last_paused,
                        actions=last_actions,
                        reported_id=last_reported_id,
                    )
                )
            await asyncio.sleep(_SCHEDULE_FAST_FORWARD_POLL_INTERVAL.total_seconds())

    @staticmethod
    def _schedule_expired_before_target(
        desc: temporalio.client.ScheduleDescription,
        target_time: datetime,
    ) -> str | None:
        """If a schedule stopped acting inside the span a fast-forward skipped,
        return a string saying so, otherwise None.
        """
        end_at = desc.schedule.spec.end_at
        if end_at is None or end_at >= target_time:
            return None
        return (
            f"the schedule passed its end_at ({end_at}) before the "
            f"fast-forward reached its target time ({target_time})"
        )

    @staticmethod
    def _schedule_fast_forward_timeout_message(
        handle: temporalio.client.ScheduleHandle,
        fast_forward_id: str,
        *,
        observed_own_write: bool,
        paused: bool,
        actions: int,
        reported_id: str,
    ) -> str:
        if not observed_own_write:
            if reported_id:
                return (
                    f"schedule {handle.id!r} never reported fast-forward "
                    f"{fast_forward_id!r} (paused={paused}, actions so far="
                    f"{actions}). Its current fast-forward is {reported_id!r}, "
                    "so check the ID that was passed."
                )
            return (
                f"schedule {handle.id!r} never reported fast-forward "
                f"{fast_forward_id!r}, and reports no time skipping at all "
                f"(paused={paused}, actions so far={actions}). Either nothing "
                "applied that config, or this server ignores it — a build "
                "predating schedule time skipping."
            )
        return (
            f"timeout waiting for fast-forward {fast_forward_id!r} on schedule "
            f"{handle.id!r} (paused={paused}, actions so far={actions})"
        )

    @contextmanager
    def with_time_skipping_disabled(self) -> Iterator[None]:
        """Suspend time-skipping config stamping on newly-started workflows within the block.

        Workflows started via :py:attr:`client` inside the block do not get
        their ``time_skipping_config`` set; existing workflows are unaffected.
        """
        was_enabled = self._ts_enabled
        self._ts_enabled = False
        try:
            yield None
        finally:
            self._ts_enabled = was_enabled


class _TimeSkippingConfigInterceptor(temporalio.client.Interceptor):
    def __init__(self, skipper: TimeSkipper) -> None:
        super().__init__()
        self._skipper = skipper

    def intercept_client(
        self, next: temporalio.client.OutboundInterceptor
    ) -> temporalio.client.OutboundInterceptor:
        return _TimeSkippingConfigOutbound(next, self._skipper)


class _TimeSkippingConfigOutbound(temporalio.client.OutboundInterceptor):
    def __init__(
        self,
        next: temporalio.client.OutboundInterceptor,
        skipper: TimeSkipper,
    ) -> None:
        super().__init__(next)
        self._skipper = skipper

    async def start_workflow(
        self, input: temporalio.client.StartWorkflowInput
    ) -> temporalio.client.WorkflowHandle[Any, Any]:
        if self._skipper._ts_enabled:
            input.time_skipping_config = self._skipper.config
        return await super().start_workflow(input)

    async def start_update_with_start_workflow(
        self, input: temporalio.client.StartWorkflowUpdateWithStartInput
    ) -> temporalio.client.WorkflowUpdateHandle[Any]:
        if self._skipper._ts_enabled:
            input.start_workflow_input.time_skipping_config = self._skipper.config
        return await super().start_update_with_start_workflow(input)
