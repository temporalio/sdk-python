"""Estimate persistence savings using the shape of an exported Workflow history."""

import argparse
import asyncio
import json
import math
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from statistics import median
from time import perf_counter
from urllib.request import urlopen
from uuid import uuid4

from temporalio import activity, workflow
from temporalio.api.enums.v1 import EventType
from temporalio.api.workflowservice.v1 import DescribeNamespaceRequest
from temporalio.client import Client, WorkflowHistory
from temporalio.worker import Replayer, Worker

MODES = ("ordinary", "speculative", "leased", "local")
ACTIVITY_COMPARISON_MODES = ("local", "speculative", "leased")
LOCAL_ACTIVITY_MARKER = "core_local_activity"


@dataclass
class ActivityProfile:
    input_sizes: list[int]
    start_to_close: float
    schedule_to_close: float = 0
    schedule_to_start: float = 0
    heartbeat: float = 0


@dataclass
class Action:
    kind: str
    key: int
    duration: float = 0
    input_size: int = 0
    output_size: int = 0
    speculative_timer: bool = False
    activity_profile: ActivityProfile | None = None


@dataclass
class UpdateArrival:
    key: int
    preceding_activity_event: int
    after_completion: bool
    delay: float
    input_size: int


def make_plan(
    history: WorkflowHistory,
    *,
    compare_activities: bool = False,
    speculate_short_timers: bool = False,
) -> tuple[list[Action], list[UpdateArrival]]:
    """Infer dependencies from event delivery, not from the original task boundaries."""
    actions: list[Action] = []
    updates: list[UpdateArrival] = []
    activities = {}
    arrivals = {}
    results = {}
    timer_ends = {}
    update_outputs = {}
    events_by_id = {event.event_id: event for event in history.events}
    local_per_task: Counter[int] = Counter()
    for event in history.events:
        if event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_STARTED:
            attrs = event.activity_task_started_event_attributes
            activities[event.event_id] = (attrs.scheduled_event_id, event.event_time)
        elif event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED:
            attrs = event.activity_task_completed_event_attributes
            key, started = activities[attrs.started_event_id]
            results[key] = (
                (event.event_time.ToDatetime() - started.ToDatetime()).total_seconds(),
                sum(len(p.data) for p in attrs.result.payloads),
            )
        elif event.event_type == EventType.EVENT_TYPE_TIMER_FIRED:
            timer_ends[event.timer_fired_event_attributes.started_event_id] = "fire"
        elif event.event_type == EventType.EVENT_TYPE_TIMER_CANCELED:
            timer_ends[event.timer_canceled_event_attributes.started_event_id] = (
                "cancel"
            )
        elif (
            event.event_type == EventType.EVENT_TYPE_WORKFLOW_EXECUTION_UPDATE_COMPLETED
        ):
            attrs = event.workflow_execution_update_completed_event_attributes
            update_outputs[attrs.accepted_event_id] = sum(
                len(p.data) for p in attrs.outcome.success.payloads
            )
        elif (
            compare_activities
            and event.event_type == EventType.EVENT_TYPE_MARKER_RECORDED
        ):
            attrs = event.marker_recorded_event_attributes
            if attrs.marker_name == LOCAL_ACTIVITY_MARKER:
                local_per_task[attrs.workflow_task_completed_event_id] += 1

    pending: list[Action] = []
    most_recent_activity: tuple[int, bool, int] | None = None
    for event in history.events:
        key = event.event_id
        kind = event.event_type
        if kind == EventType.EVENT_TYPE_WORKFLOW_TASK_STARTED:
            actions.extend(pending)
            pending.clear()
        elif kind == EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED:
            attrs = event.activity_task_scheduled_event_attributes
            if key not in results:
                raise ValueError("This benchmark requires completed Activities")
            duration, output_size = results[key]
            input_sizes = [len(p.data) for p in attrs.input.payloads]
            actions.append(
                Action(
                    "activity",
                    key,
                    duration,
                    sum(input_sizes),
                    output_size,
                    activity_profile=ActivityProfile(
                        input_sizes,
                        attrs.start_to_close_timeout.ToTimedelta().total_seconds(),
                        attrs.schedule_to_close_timeout.ToTimedelta().total_seconds(),
                        attrs.schedule_to_start_timeout.ToTimedelta().total_seconds(),
                        attrs.heartbeat_timeout.ToTimedelta().total_seconds(),
                    )
                    if compare_activities
                    else None,
                )
            )
        elif kind == EventType.EVENT_TYPE_ACTIVITY_TASK_STARTED:
            most_recent_activity = (activities[key][0], False, key)
        elif kind == EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED:
            scheduled = (
                event.activity_task_completed_event_attributes.scheduled_event_id
            )
            most_recent_activity = (scheduled, True, key)
            pending.append(Action("join_activity", scheduled))
        elif kind == EventType.EVENT_TYPE_TIMER_STARTED:
            duration = event.timer_started_event_attributes.start_to_fire_timeout.ToTimedelta().total_seconds()
            short = duration <= 160
            if compare_activities:
                # Keep the short waits, but compress long idle intervals from hours to seconds.
                scaled = (
                    duration
                    if short or timer_ends.get(key) != "fire"
                    else duration / 3600
                )
            else:
                # Keep long-lived guards outstanding until their recorded cancellation.
                scaled = (
                    duration * 0.075
                    if short
                    else 40
                    if timer_ends.get(key) == "fire"
                    else 1800
                )
            actions.append(
                Action(
                    "timer",
                    key,
                    scaled,
                    speculative_timer=short
                    and (not compare_activities or speculate_short_timers),
                )
            )
        elif kind == EventType.EVENT_TYPE_TIMER_FIRED:
            pending.append(
                Action(
                    "join_timer", event.timer_fired_event_attributes.started_event_id
                )
            )
        elif kind == EventType.EVENT_TYPE_TIMER_CANCELED:
            actions.append(
                Action(
                    "cancel_timer",
                    event.timer_canceled_event_attributes.started_event_id,
                )
            )
        elif kind == EventType.EVENT_TYPE_MARKER_RECORDED:
            attrs = event.marker_recorded_event_attributes
            if attrs.marker_name == "core_patch":
                actions.append(Action("patch", key))
            elif compare_activities and attrs.marker_name == LOCAL_ACTIVITY_MARKER:
                if attrs.HasField("failure"):
                    raise ValueError(
                        "This benchmark requires completed Local Activities"
                    )
                task_id = attrs.workflow_task_completed_event_id
                completed = events_by_id[task_id]
                started = events_by_id[
                    completed.workflow_task_completed_event_attributes.started_event_id
                ]
                task_runtime = (
                    completed.event_time.ToDatetime() - started.event_time.ToDatetime()
                ).total_seconds()
                # Local Activity markers lack inputs and separate event times. Split the
                # enclosing task's duration across its markers, and model a small input.
                actions.extend(
                    (
                        Action(
                            "activity",
                            key,
                            task_runtime / local_per_task[task_id],
                            output_size=sum(
                                len(p.data) for p in attrs.details["result"].payloads
                            ),
                            activity_profile=ActivityProfile([120], start_to_close=60),
                        ),
                        Action("join_activity", key),
                    )
                )
            else:
                raise ValueError(
                    f"Unsupported marker for this trace benchmark: {attrs.marker_name}"
                )
        elif kind == EventType.EVENT_TYPE_WORKFLOW_EXECUTION_UPDATE_ACCEPTED:
            attrs = event.workflow_execution_update_accepted_event_attributes
            if most_recent_activity is None:
                raise ValueError(
                    "Update has no preceding Activity to synchronize against"
                )
            activity_key, after_completion, anchor = most_recent_activity
            gap = (
                event.event_time.ToDatetime()
                - events_by_id[anchor].event_time.ToDatetime()
            ).total_seconds()
            input_size = sum(
                len(p.data) for p in attrs.accepted_request.input.args.payloads
            )
            arrivals[key] = input_size
            updates.append(
                UpdateArrival(
                    key, activity_key, after_completion, min(gap, 3), input_size
                )
            )
            actions.append(Action("join_update", key))
        elif kind == EventType.EVENT_TYPE_WORKFLOW_EXECUTION_UPDATE_COMPLETED:
            accepted = event.workflow_execution_update_completed_event_attributes.accepted_event_id
            actions.append(
                Action("finish_update", accepted, output_size=update_outputs[accepted])
            )
    actions.extend(pending)
    if arrivals.keys() != update_outputs.keys():
        raise ValueError("This benchmark requires completed Updates")
    return actions, updates


class SyntheticActivities:
    def __init__(self, actions: list[Action]) -> None:
        self.profiled = {
            action.key: action for action in actions if action.activity_profile
        }
        self.progress: dict[tuple[str, int, bool], asyncio.Event] = {}

    def reached(self, workflow_id: str, key: int, completed: bool) -> asyncio.Event:
        return self.progress.setdefault((workflow_id, key, completed), asyncio.Event())

    @activity.defn(name="trace_activity")
    async def run(self, payload: bytes) -> bytes:
        key = int.from_bytes(payload[:4], "big")
        duration_ms = int.from_bytes(payload[4:8], "big")
        output_size = int.from_bytes(payload[8:12], "big")
        return await self._run(key, duration_ms / 1000, output_size)

    @activity.defn(name="trace_profiled_activity")
    async def run_profiled(self, *_payloads: bytes) -> bytes:
        action = self.profiled[int(activity.info().activity_id)]
        return await self._run(action.key, action.duration, action.output_size)

    async def _run(self, key: int, duration: float, output_size: int) -> bytes:
        workflow_id = activity.info().workflow_id
        self.reached(workflow_id, key, False).set()
        await asyncio.sleep(duration)
        self.reached(workflow_id, key, True).set()
        return b"r" * output_size


@dataclass
class WorkflowInput:
    mode: str
    actions: list[Action]
    result_size: int | None = None


def timeout(seconds: float) -> timedelta | None:
    return timedelta(seconds=seconds) if seconds else None


@workflow.defn
class HistoryCostBenchmark:
    def __init__(self) -> None:
        self.received: set[int] = set()
        self.update_outputs: dict[int, int] = {}

    @workflow.update
    async def submit(self, payload: bytes) -> bytes:
        key = int.from_bytes(payload[:4], "big")
        self.received.add(key)
        await workflow.wait_condition(lambda: key in self.update_outputs)
        return b"u" * self.update_outputs[key]

    @workflow.run
    async def run(self, args: WorkflowInput, original_input: bytes) -> int | bytes:
        activities: dict[int, asyncio.Future] = {}
        timers: dict[int, asyncio.Task] = {}
        speculative = args.mode in ("speculative", "leased")
        output_size = 0
        for action in args.actions:
            key = action.key
            if action.kind == "activity":
                if (profile := action.activity_profile) is not None:
                    payloads = [b"i" * size for size in profile.input_sizes]
                    if args.mode == "local":
                        activities[key] = workflow.start_local_activity(
                            "trace_profiled_activity",
                            args=payloads,
                            activity_id=str(key),
                            result_type=bytes,
                            schedule_to_close_timeout=timeout(
                                profile.schedule_to_close
                            ),
                            schedule_to_start_timeout=timeout(
                                profile.schedule_to_start
                            ),
                            start_to_close_timeout=timeout(profile.start_to_close),
                        )
                    else:
                        activities[key] = workflow.start_activity(
                            "trace_profiled_activity",
                            args=payloads,
                            activity_id=str(key),
                            result_type=bytes,
                            schedule_to_close_timeout=timeout(
                                profile.schedule_to_close
                            ),
                            schedule_to_start_timeout=timeout(
                                profile.schedule_to_start
                            ),
                            start_to_close_timeout=timeout(profile.start_to_close),
                            heartbeat_timeout=timeout(profile.heartbeat),
                            try_execute_locally=speculative,
                        )
                    continue
                # Fit simulator bookkeeping inside the observed Activity payload size.
                payload = (
                    key.to_bytes(4, "big")
                    + round(action.duration * 1000).to_bytes(4, "big")
                    + action.output_size.to_bytes(4, "big")
                ).ljust(action.input_size, b"i")
                if args.mode == "local":
                    activities[key] = workflow.start_local_activity(
                        "trace_activity",
                        payload,
                        result_type=bytes,
                        start_to_close_timeout=timedelta(minutes=2),
                    )
                else:
                    activities[key] = workflow.start_activity(
                        "trace_activity",
                        payload,
                        result_type=bytes,
                        start_to_close_timeout=timedelta(minutes=2),
                        try_execute_locally=speculative,
                    )
            elif action.kind == "join_activity":
                output_size += len(await activities.pop(key))
            elif action.kind == "timer":
                timers[key] = asyncio.create_task(
                    workflow.sleep(
                        action.duration,
                        try_execute_locally=speculative and action.speculative_timer,
                    )
                )
            elif action.kind == "join_timer":
                await timers.pop(key)
            elif action.kind == "cancel_timer":
                timers.pop(key).cancel()
            elif action.kind == "patch":
                workflow.patched(f"benchmark-patch-{key}")
            elif action.kind == "join_update":
                await workflow.wait_condition(lambda: key in self.received)
            elif action.kind == "finish_update":
                self.update_outputs[key] = action.output_size
        for task in activities.values():
            output_size += len(await task)
        await workflow.wait_condition(workflow.all_handlers_finished)
        if args.result_size is not None:
            assert output_size == sum(
                action.output_size
                for action in args.actions
                if action.kind == "activity"
            )
            return b"w" * args.result_size
        return output_size


def history_writes(metrics: str, namespace: str) -> int:
    operations = {"CreateWorkflowExecution", "UpdateWorkflowExecution", "AddTasks"}
    with urlopen(metrics, timeout=5) as response:
        lines = response.read().decode().splitlines()
    total = 0
    for line in lines:
        if not line.startswith("persistence_requests{"):
            continue
        labels, value = line.split("} ", 1)
        tags = dict(re.findall(r"(\w+)=\"([^\"]*)\"", labels))
        if (
            tags.get("namespace") == namespace.replace("-", "_")
            and tags.get("service_name") == "history"
            and tags.get("operation") in operations
        ):
            total += int(float(value))
    return total


@dataclass
class Benchmark:
    actions: list[Action]
    updates: list[UpdateArrival]
    task_timeout: timedelta
    original_input_size: int
    address: str
    metrics: str
    db: Path
    workflows: int
    expected: dict[int, int] = field(default_factory=dict)
    result_size: int | None = None

    async def run(
        self,
        mode: str,
        namespace: str,
        omit_inputs: bool = False,
        defer_commands: bool = False,
        update_checkpoint_seconds: float | None = None,
        verify_replay: bool = False,
    ) -> None:
        client = await Client.connect(self.address, namespace=namespace)
        if mode == "activity-progress":
            description = await client.workflow_service.describe_namespace(
                DescribeNamespaceRequest(namespace=namespace)
            )
            if not description.namespace_info.capabilities.workflow_progress_commit:
                raise ValueError(
                    f"Enable history.enableWorkflowProgressCommit for {namespace}"
                )
        prefix = f"trace-{mode}-{uuid4().hex[:8]}"
        activities = SyntheticActivities(self.actions)
        before = history_writes(self.metrics, namespace)
        start = perf_counter()
        async with Worker(
            client,
            task_queue=prefix,
            workflows=[HistoryCostBenchmark],
            activities=[activities.run, activities.run_profiled],
            use_workflow_task_lease=mode == "leased",
            speculative_workflow_task_on_activity_completion=mode
            == "activity-progress",
            omit_completed_speculative_activity_inputs=omit_inputs,
            defer_server_commands_during_speculation=defer_commands,
            speculative_update_checkpoint_timeout=(
                timedelta(seconds=update_checkpoint_seconds)
                if update_checkpoint_seconds is not None
                else None
            ),
            max_workflow_task_lease_duration=timedelta(minutes=4),
        ):
            results = await asyncio.gather(
                *(
                    self.execute(client, activities, mode, prefix, i)
                    for i in range(self.workflows)
                )
            )
            elapsed = perf_counter() - start
        await asyncio.sleep(
            1.25
        )  # Let Prometheus counters publish their next interval.
        mutations = history_writes(self.metrics, namespace) - before
        with sqlite3.connect(f"{self.db.resolve().as_uri()}?mode=ro", uri=True) as conn:
            runs, rows, size = conn.execute(
                """SELECT count(DISTINCT e.run_id), count(h.node_id), sum(length(h.data))
                   FROM executions e JOIN history_node h
                   ON h.shard_id = e.shard_id AND h.tree_id = e.run_id
                   WHERE e.workflow_id LIKE ?""",
                (prefix + "-%",),
            ).fetchone()
        assert runs == self.workflows, (runs, self.workflows)
        counts: Counter[int] = Counter()
        plan_bytes = 0
        same_task_activities = 0
        same_task_activities_past_timeout = 0
        same_task_timers = 0
        local_activities = 0
        activity_progress_commits = 0
        update_latencies = []
        expected_activities = self.expected[
            EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED
        ]
        expected_patches = sum(action.kind == "patch" for action in self.actions)
        for history, latencies in results:
            update_latencies.extend(latencies)
            events_by_id = {event.event_id: event for event in history.events}
            markers: Counter[str] = Counter()
            for event in history.events:
                if event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED:
                    if mode == "activity-progress":
                        activity_progress_commits += event.HasField(
                            "workflow_progress_metadata"
                        )
                    scheduled_id = event.activity_task_completed_event_attributes.scheduled_event_id
                    checkpoint_id = events_by_id[
                        scheduled_id
                    ].activity_task_scheduled_event_attributes.workflow_task_completed_event_id
                    if scheduled_id < event.event_id < checkpoint_id:
                        same_task_activities += 1
                        task_started_id = events_by_id[
                            checkpoint_id
                        ].workflow_task_completed_event_attributes.started_event_id
                        task_started = events_by_id[
                            task_started_id
                        ].event_time.ToDatetime()
                        same_task_activities_past_timeout += (
                            event.event_time.ToDatetime() - task_started
                            > self.task_timeout
                        )
                elif event.event_type == EventType.EVENT_TYPE_TIMER_FIRED:
                    started_id = event.timer_fired_event_attributes.started_event_id
                    checkpoint_id = events_by_id[
                        started_id
                    ].timer_started_event_attributes.workflow_task_completed_event_id
                    same_task_timers += started_id < event.event_id < checkpoint_id
                elif event.event_type == EventType.EVENT_TYPE_MARKER_RECORDED:
                    markers[event.marker_recorded_event_attributes.marker_name] += 1
            local_count = markers[LOCAL_ACTIVITY_MARKER]
            assert local_count == (expected_activities if mode == "local" else 0), (
                mode,
                markers,
            )
            assert markers["core_patch"] == expected_patches, (mode, markers)
            local_activities += local_count
            plan_bytes += len(
                history.events[0]
                .workflow_execution_started_event_attributes.input.payloads[0]
                .data
            )
            observed = Counter(event.event_type for event in history.events)
            # An arm and cancellation can be coalesced in the same task. Every
            # Timer that fired or remained pending must still be represented.
            timer_starts_elided = (
                self.expected[EventType.EVENT_TYPE_TIMER_STARTED]
                - observed[EventType.EVENT_TYPE_TIMER_STARTED]
            )
            assert (
                0
                <= timer_starts_elided
                <= self.expected[EventType.EVENT_TYPE_TIMER_CANCELED]
            )
            for event_type, expected in self.expected.items():
                if mode == "local" and event_type in (
                    EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED,
                    EventType.EVENT_TYPE_ACTIVITY_TASK_STARTED,
                    EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED,
                ):
                    expected = 0
                if event_type in (
                    EventType.EVENT_TYPE_TIMER_STARTED,
                    EventType.EVENT_TYPE_TIMER_CANCELED,
                ):
                    expected -= timer_starts_elided
                assert observed[event_type] == expected, (
                    mode,
                    EventType.Name(event_type),
                    observed[event_type],
                    expected,
                )
            counts.update(observed)
        if verify_replay:
            replayer = Replayer(workflows=[HistoryCostBenchmark])
            for history, _ in results:
                await replayer.replay_workflow(history)
        print(
            json.dumps(
                {
                    "mode": mode,
                    "omit_inputs": omit_inputs,
                    "defer_commands": defer_commands,
                    "speculate_short_timers": mode in ("speculative", "leased")
                    and any(action.speculative_timer for action in self.actions),
                    "update_checkpoint_override_seconds": update_checkpoint_seconds,
                    "workflows": runs,
                    "workflow_tasks_per_run": counts[
                        EventType.EVENT_TYPE_WORKFLOW_TASK_COMPLETED
                    ]
                    / runs,
                    "history_mutation_calls_per_run": mutations / runs,
                    "history_rows_per_run": rows / runs,
                    "history_blob_bytes_per_run": size / runs,
                    "history_bytes_less_benchmark_plan_per_run": (size - plan_bytes)
                    / runs,
                    "local_activities_per_run": local_activities / runs,
                    "same_task_activities_per_run": same_task_activities / runs,
                    "same_task_activities_past_task_timeout_per_run": (
                        same_task_activities_past_timeout / runs
                    ),
                    "same_task_timers_per_run": same_task_timers / runs,
                    "cold_replayed_histories": runs if verify_replay else None,
                    "activity_progress_commits_per_run": activity_progress_commits
                    / runs,
                    "update_result_median_ms": (
                        round(median(update_latencies) * 1000, 1)
                        if update_latencies
                        else None
                    ),
                    "wall_seconds": round(elapsed, 2),
                }
            ),
            flush=True,
        )

    async def execute(
        self, client, activities, mode, prefix, index
    ) -> tuple[WorkflowHistory, list[float]]:
        workflow_id = f"{prefix}-{index}"
        handle = await client.start_workflow(
            HistoryCostBenchmark.run,
            args=[
                WorkflowInput(mode, self.actions, self.result_size),
                b"w" * self.original_input_size,
            ],
            id=workflow_id,
            task_queue=prefix,
            task_timeout=self.task_timeout,
        )

        async def send(update: UpdateArrival) -> float:
            await activities.reached(
                workflow_id, update.preceding_activity_event, update.after_completion
            ).wait()
            await asyncio.sleep(update.delay)
            start = perf_counter()
            await handle.execute_update(
                HistoryCostBenchmark.submit,
                update.key.to_bytes(4, "big").ljust(update.input_size, b"q"),
            )
            return perf_counter() - start

        result, *update_latencies = await asyncio.gather(
            handle.result(), *(send(update) for update in self.updates)
        )
        assert result == (
            b"w" * self.result_size
            if self.result_size is not None
            else sum(
                action.output_size
                for action in self.actions
                if action.kind == "activity"
            )
        )
        return await handle.fetch_history(), update_latencies


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("history", type=Path)
    parser.add_argument("--address", default="127.0.0.1:42233")
    parser.add_argument("--metrics", default="http://127.0.0.1:43000/metrics")
    parser.add_argument("--sqlite", type=Path, required=True)
    parser.add_argument("--workflows", type=int, default=4)
    parser.add_argument("--namespace-prefix", default="trace")
    parser.add_argument(
        "--activity-comparison",
        action="store_true",
        help="Compare local, speculative, and leased Activities; default to Server Timers",
    )
    parser.add_argument(
        "--include-activity-progress",
        action="store_true",
        help="Include Activity-driven Speculative Workflow Tasks and their ordinary Activity control",
    )
    parser.add_argument(
        "--speculate-short-timers",
        action="store_true",
        help="With --activity-comparison, opt Timers of at most 160 seconds into speculation",
    )
    parser.add_argument(
        "--defer-commands",
        action="store_true",
        help="Enable deferred cancellations and Updates for the speculative cohorts",
    )
    parser.add_argument(
        "--update-checkpoint-seconds",
        type=float,
        help="Override the five-second Update checkpoint budget with --defer-commands",
    )
    args = parser.parse_args()
    if args.speculate_short_timers and not args.activity_comparison:
        parser.error("--speculate-short-timers requires --activity-comparison")
    if args.update_checkpoint_seconds is not None and (
        not args.defer_commands
        or not math.isfinite(args.update_checkpoint_seconds)
        or args.update_checkpoint_seconds <= 0
    ):
        parser.error(
            "--update-checkpoint-seconds must be positive and requires --defer-commands"
        )
    history = WorkflowHistory.from_json("source", args.history.read_bytes().decode())
    started = history.events[0].workflow_execution_started_event_attributes
    actions, updates = make_plan(
        history,
        compare_activities=args.activity_comparison,
        speculate_short_timers=args.speculate_short_timers,
    )
    types = (
        EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED,
        EventType.EVENT_TYPE_ACTIVITY_TASK_STARTED,
        EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED,
        EventType.EVENT_TYPE_TIMER_STARTED,
        EventType.EVENT_TYPE_TIMER_FIRED,
        EventType.EVENT_TYPE_TIMER_CANCELED,
        EventType.EVENT_TYPE_WORKFLOW_EXECUTION_UPDATE_ACCEPTED,
        EventType.EVENT_TYPE_WORKFLOW_EXECUTION_UPDATE_COMPLETED,
        EventType.EVENT_TYPE_WORKFLOW_TASK_FAILED,
        EventType.EVENT_TYPE_WORKFLOW_TASK_TIMED_OUT,
    )
    counts = Counter(event.event_type for event in history.events)
    if args.activity_comparison:
        activity_count = sum(action.kind == "activity" for action in actions)
        for event_type in (
            EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED,
            EventType.EVENT_TYPE_ACTIVITY_TASK_STARTED,
            EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED,
        ):
            counts[event_type] = activity_count
    result_size = next(
        (
            sum(
                len(p.data)
                for p in event.workflow_execution_completed_event_attributes.result.payloads
            )
            for event in history.events
            if args.activity_comparison
            and event.event_type == EventType.EVENT_TYPE_WORKFLOW_EXECUTION_COMPLETED
        ),
        None,
    )
    benchmark = Benchmark(
        actions,
        updates,
        started.workflow_task_timeout.ToTimedelta(),
        sum(len(p.data) for p in started.input.payloads),
        args.address,
        args.metrics,
        args.sqlite,
        args.workflows,
        {key: counts[key] for key in types},
        result_size=result_size,
    )
    modes = ACTIVITY_COMPARISON_MODES if args.activity_comparison else MODES
    if args.include_activity_progress:
        if args.activity_comparison:
            modes = ("ordinary", *modes)
        modes = (*modes, "activity-progress")
    cohorts = [(mode, f"{args.namespace_prefix}-{mode}", False) for mode in modes]
    if not args.activity_comparison:
        cohorts.append(("leased", f"{args.namespace_prefix}-omit", True))
    async with asyncio.timeout(300):
        results = await asyncio.gather(
            *(
                benchmark.run(
                    mode,
                    namespace,
                    omit_inputs=omit_inputs,
                    defer_commands=args.defer_commands
                    and mode in ("speculative", "leased"),
                    update_checkpoint_seconds=(
                        args.update_checkpoint_seconds
                        if mode in ("speculative", "leased")
                        else None
                    ),
                    verify_replay=args.activity_comparison
                    or args.include_activity_progress,
                )
                for mode, namespace, omit_inputs in cohorts
            ),
            return_exceptions=True,
        )
    errors = [error for error in results if isinstance(error, Exception)]
    if errors:
        raise ExceptionGroup("Invalid benchmark cohorts", errors)


if __name__ == "__main__":
    asyncio.run(main())
