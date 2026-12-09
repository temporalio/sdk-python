"""Run matched activation, live execution, and replay benchmarks for the spike."""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import json
from pathlib import Path
from statistics import median
from time import perf_counter_ns
from typing import TYPE_CHECKING
from uuid import uuid4

from baseline.workflows import WaspyRoundTrip

import temporalio.activity as activity
from temporalio.bridge.proto.workflow_activation import WorkflowActivation
from temporalio.bridge.proto.workflow_completion import WorkflowActivationCompletion
from temporalio.client import Client, WorkflowHistory
from temporalio.converter import DataConverter
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker

if TYPE_CHECKING:
    from temporalio.worker._workflow_wasm import _BridgeInstance

_CONVERTER = DataConverter.default.payload_converter


@activity.defn(name="waspy_echo")
async def echo(value: int) -> int:
    return value + 1


def pss_kib() -> int:
    # Release free host allocator pages so compiler scratch space contributes
    # less noise to the slope of the resident workflow stores.
    if trim := getattr(ctypes.CDLL(None), "malloc_trim", None):
        trim(ctypes.c_size_t(0))
    for line in Path("/proc/self/smaps_rollup").read_text().splitlines():
        if line.startswith("Pss:"):
            return int(line.split()[1])
    raise RuntimeError("Linux process PSS is unavailable")


def direct(bundle_path: Path, counts: list[int], rounds: int) -> dict:
    from temporalio.worker._workflow_wasm import _WasmWorkflowBundle

    start = perf_counter_ns()
    bundle = _WasmWorkflowBundle(bundle_path).component
    load_ms = (perf_counter_ns() - start) / 1e6
    instances = []
    measurements = {}
    for count in counts:
        samples: dict[str, list[float]] = {}
        previous_count = len(instances)
        for i in range(previous_count, count):
            id_ = str(uuid4())
            instance = bundle.instantiate("default", "bench", [], ([], False), False)
            run_direct(
                instance,
                id_,
                rounds,
                i,
                samples if i < previous_count + 16 else None,
            )
            instances.append(instance)
        measurements[count] = {
            "pss_kib": pss_kib(),
            "median_activation_us": {
                name: median(timings) for name, timings in samples.items()
            },
        }
    return {
        "component_bytes": bundle_path.stat().st_size,
        "bundle_load_ms": load_ms,
        "samples": measurements,
        "pss_kib_per_run": {
            f"{a}-{b}": (measurements[b]["pss_kib"] - measurements[a]["pss_kib"])
            / (b - a)
            for a, b in zip(counts, counts[1:])
        },
    }


def run_direct(
    instance: _BridgeInstance,
    id_: str,
    rounds: int,
    signal_offset: int,
    samples: dict[str, list[float]] | None,
) -> None:
    event_index = 0

    def act(name: str, activate: WorkflowActivation):
        nonlocal event_index
        event_index += 1
        activate.timestamp.seconds = 1_700_000_000 + event_index
        activate.history_length = event_index
        encoded = activate.SerializeToString()
        start = perf_counter_ns()
        output = instance.activate(encoded)
        if samples is not None:
            samples.setdefault(name, []).append((perf_counter_ns() - start) / 1e3)
        result = WorkflowActivationCompletion.FromString(output)
        assert result.WhichOneof("status") == "successful", result
        return result.successful.commands

    activation = WorkflowActivation(run_id=id_)
    init = activation.jobs.add().initialize_workflow
    init.workflow_type = "WaspyRoundTrip"
    init.workflow_id = id_
    init.randomness_seed = 17
    init.arguments.extend(_CONVERTER.to_payloads([rounds + 1]))
    assert not act("initialize", activation)

    for n in range(1, rounds + 1):
        activation = WorkflowActivation(run_id=id_)
        signal = activation.jobs.add().signal_workflow
        signal.signal_name = "advance"
        signal.input.extend(_CONVERTER.to_payloads([signal_offset + n]))
        (command,) = act("signal", activation)
        if (n - 1) % 128 == 0:
            assert command.start_timer.seq == (n - 1) // 128 + 1
            activation = WorkflowActivation(run_id=id_)
            activation.jobs.add().fire_timer.seq = command.start_timer.seq
            (command,) = act("timer", activation)
        scheduled = command.schedule_activity
        assert scheduled.seq == n and scheduled.activity_type == "waspy_echo"
        assert _CONVERTER.from_payloads(scheduled.arguments) == [n * (n + 1) // 2 - 1]
        activation = WorkflowActivation(run_id=id_)
        activity_job = activation.jobs.add().resolve_activity
        activity_job.seq = scheduled.seq
        (payload,) = _CONVERTER.to_payloads([n * (n + 1) // 2])
        activity_job.result.completed.result.CopyFrom(payload)
        assert not act("activity", activation)

    # Keep each run waiting for another signal to measure warm, resident state.


async def live(
    bundle: Path | None, server: Path, rounds: int, history_path: Path
) -> dict:
    async with await WorkflowEnvironment.start_local(
        dev_server_existing_path=str(server),
        dev_server_log_level="error",
    ) as env:
        # The test environment's native assertion interceptor cannot run in
        # the Wasm guest. Give all three variants the same client settings.
        client_config = env.client.config()
        client_config["interceptors"] = []
        client = Client(**client_config)
        queue = str(uuid4())
        config = (
            {"wasm_workflow_bundle": bundle}
            if bundle
            else {"workflows": [WaspyRoundTrip]}
        )
        start = perf_counter_ns()
        worker = Worker(client, task_queue=queue, activities=[echo], **config)
        setup_ms = (perf_counter_ns() - start) / 1e6
        async with asyncio.timeout(120), worker:
            start = perf_counter_ns()
            handle = await client.start_workflow(
                "WaspyRoundTrip", rounds, id=str(uuid4()), task_queue=queue
            )
            for batch in range(1, rounds + 1, 32):
                await asyncio.gather(
                    *(
                        handle.signal("advance", n)
                        for n in range(batch, min(batch + 32, rounds + 1))
                    )
                )
            result = await handle.result()
            elapsed_ms = (perf_counter_ns() - start) / 1e6
            assert result == rounds * (rounds + 1), result
            history = await handle.fetch_history()
    history_path.write_text(history.to_json())
    return {
        "events": len(history.events),
        "result": result,
        "setup_ms": setup_ms,
        "live_ms": elapsed_ms,
    }


async def replay(bundle: Path | None, history_path: Path, trials: int) -> dict:
    history = WorkflowHistory.from_json("waspy-replay", history_path.read_text())
    config = (
        {"wasm_workflow_bundle": bundle} if bundle else {"workflows": [WaspyRoundTrip]}
    )
    setup_ms = []
    elapsed_ms = []

    async def histories():
        yield history

    for _ in range(trials):
        start = perf_counter_ns()
        replayer = Replayer(**config)
        async with (
            asyncio.timeout(120),
            replayer.workflow_replay_iterator(histories()) as iterator,
        ):
            setup_ms.append((perf_counter_ns() - start) / 1e6)
            start = perf_counter_ns()
            result = await anext(iterator)
            elapsed_ms.append((perf_counter_ns() - start) / 1e6)
            if result.replay_failure:
                raise result.replay_failure
    return {
        "events": len(history.events),
        "setup_ms": median(setup_ms),
        "replay_ms": median(elapsed_ms),
        "trials_ms": elapsed_ms,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    direct_parser = commands.add_parser("direct")
    direct_parser.add_argument("bundle", type=Path)
    direct_parser.add_argument("--counts", nargs="+", type=int, default=[16, 64])
    direct_parser.add_argument("--rounds", type=int, default=10)
    live_parser = commands.add_parser("live")
    live_parser.add_argument("--bundle", type=Path)
    live_parser.add_argument("--server", type=Path, required=True)
    live_parser.add_argument("--rounds", type=int, default=1400)
    live_parser.add_argument("--history", type=Path, required=True)
    replay_parser = commands.add_parser("replay")
    replay_parser.add_argument("--bundle", type=Path)
    replay_parser.add_argument("--history", type=Path, required=True)
    replay_parser.add_argument("--trials", type=int, default=3)
    args = parser.parse_args()
    if args.command == "direct":
        result = direct(args.bundle, args.counts, args.rounds)
    elif args.command == "live":
        result = asyncio.run(live(args.bundle, args.server, args.rounds, args.history))
    else:
        result = asyncio.run(replay(args.bundle, args.history, args.trials))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
