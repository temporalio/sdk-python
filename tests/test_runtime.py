import asyncio
import dataclasses
import gc
import logging
import logging.handlers
import pickle
import queue
import re
import subprocess
import sys
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any, cast
from urllib.request import urlopen

import pytest

import temporalio.bridge.metric
import temporalio.bridge.runtime
import temporalio.worker
from temporalio import workflow
from temporalio.client import Client
from temporalio.runtime import (
    LogForwardingConfig,
    LoggingConfig,
    LoggingFormat,
    OpenTelemetryConfig,
    PrometheusConfig,
    Runtime,
    TelemetryConfig,
    TelemetryFilter,
    _RuntimeRef,
)
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker
from tests.helpers import (
    LogHandler,
    assert_eq_eventually,
    assert_eventually,
    find_free_port,
)


def make_hello_workflow_history_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[HelloWorkflow],
    )


def make_task_fail_workflow_history_replayer() -> temporalio.worker.Replayer:
    return temporalio.worker.Replayer(
        workflows=[TaskFailWorkflow],
    )


@workflow.defn
class HelloWorkflow:
    @workflow.run
    async def run(self, name: str) -> str:
        return f"Hello, {name}!"


@pytest.mark.export_history(replay_factory=make_hello_workflow_history_replayer)
async def test_different_runtimes(env: WorkflowEnvironment):
    # Create two workers in separate runtimes and run workflows on them.
    # Confirm they each have different Prometheus addresses.
    prom_addr1 = f"127.0.0.1:{find_free_port()}"
    client1 = await env.connect_client(
        runtime=Runtime(
            telemetry=TelemetryConfig(metrics=PrometheusConfig(bind_address=prom_addr1))
        ),
    )

    prom_addr2 = f"127.0.0.1:{find_free_port()}"
    client2 = await env.connect_client(
        runtime=Runtime(
            telemetry=TelemetryConfig(metrics=PrometheusConfig(bind_address=prom_addr2))
        ),
    )

    async def run_workflow(client: Client):
        task_queue = f"task-queue-{uuid.uuid4()}"
        async with Worker(client, task_queue=task_queue, workflows=[HelloWorkflow]):
            assert "Hello, World!" == await client.execute_workflow(
                HelloWorkflow.run,
                "World",
                id=f"workflow-{uuid.uuid4()}",
                task_queue=task_queue,
            )

    await run_workflow(client1)
    await run_workflow(client2)

    # Get prom metrics on each
    with urlopen(url=f"http://{prom_addr1}/metrics") as f:
        assert "long_request" in f.read().decode("utf-8")
    with urlopen(url=f"http://{prom_addr2}/metrics") as f:
        assert "long_request" in f.read().decode("utf-8")


async def test_runtime_shutdown_after_completed_rpc(env: WorkflowEnvironment):
    # Preserve connection credentials, but let the child create its own native runtime.
    result = await asyncio.to_thread(
        subprocess.run,
        [
            sys.executable,
            "-X",
            "faulthandler",
            str(Path(__file__).with_name("bridge") / "runtime_shutdown.py"),
            "client",
        ],
        input=pickle.dumps(
            (
                dataclasses.replace(env.client.service_client.config, runtime=None),
                env.client.namespace,
            )
        ),
        capture_output=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr.decode()
    assert result.stdout.strip() == b"completed callbacks: 1"
    assert result.stderr == b""


async def test_runtime_log_forwarding():
    # Create logger with record capture
    log_queue: queue.Queue[logging.LogRecord] = queue.Queue()
    log_queue_list = cast(list[logging.LogRecord], log_queue.queue)
    handler = logging.handlers.QueueHandler(log_queue)
    logger = logging.getLogger(f"log-{uuid.uuid4()}")

    async def log_queue_len() -> int:
        return len(log_queue_list)

    # Create runtime
    runtime = Runtime(
        telemetry=TelemetryConfig(
            logging=LoggingConfig(
                filter=TelemetryFilter(core_level="DEBUG", other_level="ERROR"),
                forwarding=LogForwardingConfig(logger=logger),
            )
        )
    )

    with LogHandler.apply(logger, handler):
        # Set capture only info logs
        logger.setLevel(logging.INFO)
        # Write some logs
        runtime._core_runtime.write_test_info_log("info1", "extra1")
        runtime._core_runtime.write_test_debug_log("debug2", "extra2")
        runtime._core_runtime.write_test_info_log("info3", "extra3")

        # Check the expected records
        await assert_eq_eventually(2, log_queue_len)
        assert log_queue_list[0].levelno == logging.INFO
        assert log_queue_list[0].message.startswith(
            "[sdk_core::temporal_sdk_bridge::runtime] info1"
        )
        assert (
            log_queue_list[0].name
            == f"{logger.name}-sdk_core::temporal_sdk_bridge::runtime"
        )
        assert log_queue_list[0].created == log_queue_list[0].temporal_log.time  # type: ignore
        assert log_queue_list[0].temporal_log.fields == {"extra_data": "extra1"}  # type: ignore
        assert log_queue_list[1].levelno == logging.INFO
        assert log_queue_list[1].message.startswith(
            "[sdk_core::temporal_sdk_bridge::runtime] info3"
        )

        # Clear logs and enable debug and try again
        log_queue_list.clear()
        logger.setLevel(logging.DEBUG)
        runtime._core_runtime.write_test_info_log("info4", "extra4")
        runtime._core_runtime.write_test_debug_log("debug5", "extra5")
        runtime._core_runtime.write_test_info_log("info6", "extra6")
        await assert_eq_eventually(3, log_queue_len)
        assert log_queue_list[0].levelno == logging.INFO
        assert log_queue_list[0].message.startswith(
            "[sdk_core::temporal_sdk_bridge::runtime] info4"
        )
        assert log_queue_list[1].levelno == logging.DEBUG
        assert log_queue_list[1].message.startswith(
            "[sdk_core::temporal_sdk_bridge::runtime] debug5"
        )
        assert log_queue_list[2].levelno == logging.INFO
        assert log_queue_list[2].message.startswith(
            "[sdk_core::temporal_sdk_bridge::runtime] info6"
        )


async def test_runtime_log_forwarding_after_client_dropped(env: WorkflowEnvironment):
    log_queue: queue.Queue[logging.LogRecord] = queue.Queue()
    log_queue_list = cast(list[logging.LogRecord], log_queue.queue)
    handler = logging.handlers.QueueHandler(log_queue)
    logger = logging.getLogger(f"log-{uuid.uuid4()}")
    logger.setLevel(logging.INFO)

    async def log_queue_len() -> int:
        return len(log_queue_list)

    runtime = Runtime(
        telemetry=TelemetryConfig(
            logging=LoggingConfig(
                filter=TelemetryFilter(core_level="INFO", other_level="ERROR"),
                forwarding=LogForwardingConfig(logger=logger),
            )
        )
    )

    # Every client holds its own handle to the runtime, so dropping one client
    # must not stop log forwarding for everything else on the runtime
    client = await env.connect_client(runtime=runtime)
    del client
    gc.collect()

    with LogHandler.apply(logger, handler):
        runtime._core_runtime.write_test_info_log("info1", "extra1")
        await assert_eq_eventually(1, log_queue_len)
        assert log_queue_list[0].message.startswith(
            "[sdk_core::temporal_sdk_bridge::runtime] info1"
        )


def test_runtime_console_logging_format():
    config = LoggingConfig(filter="INFO", format=LoggingFormat.JSON)._to_bridge_config()
    assert config.format == "json"


@workflow.defn
class TaskFailWorkflow:
    @workflow.run
    async def run(self) -> None:
        raise RuntimeError("Intentional error")


@pytest.mark.export_history(replay_factory=make_task_fail_workflow_history_replayer)
async def test_runtime_task_fail_log_forwarding(env: WorkflowEnvironment):
    # Client with lo capturing runtime
    log_queue: queue.Queue[logging.LogRecord] = queue.Queue()
    log_queue_list = cast(list[logging.LogRecord], log_queue.queue)
    handler = logging.handlers.QueueHandler(log_queue)
    logger = logging.getLogger(f"log-{uuid.uuid4()}")
    logger.setLevel(logging.WARN)
    client = await env.connect_client(
        runtime=Runtime(
            telemetry=TelemetryConfig(
                logging=LoggingConfig(
                    filter=TelemetryFilter(core_level="WARN", other_level="ERROR"),
                    forwarding=LogForwardingConfig(logger=logger),
                )
            )
        ),
    )

    with LogHandler.apply(logger, handler):
        # Start workflow
        task_queue = f"task-queue-{uuid.uuid4()}"
        async with Worker(client, task_queue=task_queue, workflows=[TaskFailWorkflow]):
            handle = await client.start_workflow(
                TaskFailWorkflow.run,
                id=f"workflow-{uuid.uuid4()}",
                task_queue=task_queue,
            )

            # Wait for log to appear
            async def has_log() -> bool:
                return any(
                    l for l in log_queue_list if "Failing workflow task" in l.message
                )

            await assert_eq_eventually(True, has_log)

        # Check record
        record = next(l for l in log_queue_list if "Failing workflow task" in l.message)
        assert record.levelno == logging.WARNING
        assert (
            record.name
            == f"{logger.name}-sdk_core::temporalio_sdk_core::worker::workflow"
        )
        assert record.temporal_log.fields["run_id"] == handle.result_run_id  # type: ignore


@pytest.mark.export_history(replay_factory=make_hello_workflow_history_replayer)
async def test_prometheus_histogram_bucket_overrides(env: WorkflowEnvironment):
    # Set up a Prometheus configuration with custom histogram bucket overrides
    prom_addr = f"127.0.0.1:{find_free_port()}"
    special_value = float(1234.5678)
    histogram_overrides = {
        "temporal_long_request_latency": [special_value / 2, special_value],
        "custom_histogram": [special_value / 2, special_value],
    }

    runtime = Runtime(
        telemetry=TelemetryConfig(
            metrics=PrometheusConfig(
                bind_address=prom_addr,
                counters_total_suffix=False,
                unit_suffix=False,
                durations_as_seconds=False,
                histogram_bucket_overrides=histogram_overrides,
            ),
        ),
    )

    # Create a custom histogram metric
    custom_histogram = runtime.metric_meter.create_histogram(
        "custom_histogram", "Custom histogram", "ms"
    )

    # Record a value to the custom histogram
    custom_histogram.record(600)

    # Create client with overrides
    client_with_overrides = await env.connect_client(
        runtime=runtime,
    )

    async def run_workflow(client: Client):
        task_queue = f"task-queue-{uuid.uuid4()}"
        async with Worker(
            client,
            task_queue=task_queue,
            workflows=[HelloWorkflow],
        ):
            assert "Hello, World!" == await client.execute_workflow(
                HelloWorkflow.run,
                "World",
                id=f"workflow-{uuid.uuid4()}",
                task_queue=task_queue,
            )

    await run_workflow(client_with_overrides)

    async def check_metrics() -> None:
        with urlopen(url=f"http://{prom_addr}/metrics") as f:
            metrics_output = f.read().decode("utf-8")

            for key, buckets in histogram_overrides.items():
                assert key in metrics_output, (
                    f"Missing {key} in full output: {metrics_output}"
                )
                for bucket in buckets:
                    # expect to have {key}_bucket and le={bucket} in the same line with arbitrary strings between them
                    regex = re.compile(f'{key}_bucket.*le="{bucket}"')
                    assert regex.search(metrics_output), (
                        f"Missing bucket for {key} in full output: {metrics_output}"
                    )

    # Wait for metrics to appear and match the expected buckets
    await assert_eventually(check_metrics)


@pytest.mark.export_history(replay_factory=make_hello_workflow_history_replayer)
async def test_opentelemetry_histogram_bucket_overrides(env: WorkflowEnvironment):
    # Set up an OpenTelemetry configuration with custom histogram bucket overrides
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import (
        ExportMetricsServiceRequest,
        ExportMetricsServiceResponse,
    )

    special_value = float(1234.5678)
    histogram_overrides = {
        "temporal_long_request_latency": [special_value / 2, special_value],
        "custom_histogram": [special_value / 2, special_value],
    }

    captured: dict[str, list[float]] = {}
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any):
            pass  # silence default stderr logging

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            req = ExportMetricsServiceRequest()
            req.ParseFromString(self.rfile.read(length))
            with lock:
                for rm in req.resource_metrics:
                    for sm in rm.scope_metrics:
                        for m in sm.metrics:
                            if m.HasField("histogram"):
                                for dp in m.histogram.data_points:
                                    captured[m.name] = list(dp.explicit_bounds)
            body = ExportMetricsServiceResponse().SerializeToString()
            self.send_response(200)
            self.send_header("Content-Type", "application/x-protobuf")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    otel_port = find_free_port()
    server = HTTPServer(("127.0.0.1", otel_port), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        runtime = Runtime(
            telemetry=TelemetryConfig(
                metrics=OpenTelemetryConfig(
                    url=f"http://127.0.0.1:{otel_port}/v1/metrics",
                    http=True,
                    metric_periodicity=timedelta(milliseconds=100),
                    durations_as_seconds=False,
                    histogram_bucket_overrides=histogram_overrides,
                ),
            ),
        )

        # Create and record to a custom histogram
        custom_histogram = runtime.metric_meter.create_histogram(
            "custom_histogram", "Custom histogram", "ms"
        )
        custom_histogram.record(600)

        # Run a workflow so built-in histograms (e.g. temporal_long_request_latency)
        # are recorded and exported.
        client_with_overrides = await env.connect_client(
            runtime=runtime,
        )
        task_queue = f"task-queue-{uuid.uuid4()}"
        async with Worker(
            client_with_overrides,
            task_queue=task_queue,
            workflows=[HelloWorkflow],
        ):
            assert "Hello, World!" == await client_with_overrides.execute_workflow(
                HelloWorkflow.run,
                "World",
                id=f"workflow-{uuid.uuid4()}",
                task_queue=task_queue,
            )

        async def check_metrics() -> None:
            with lock:
                snapshot = dict(captured)
            for key, buckets in histogram_overrides.items():
                assert key in snapshot, (
                    f"Missing {key} in captured metrics: {list(snapshot)}"
                )
                assert snapshot[key] == pytest.approx(buckets), (
                    f"Bucket mismatch for {key}: got {snapshot[key]} expected {buckets}"
                )

        await assert_eventually(check_metrics)
    finally:
        server.shutdown()
        server.server_close()


def test_runtime_options_invalid_heartbeat() -> None:
    with pytest.raises(ValueError):
        Runtime(
            telemetry=TelemetryConfig(), worker_heartbeat_interval=timedelta(seconds=-5)
        )


def test_runtime_environment_info_option(monkeypatch: pytest.MonkeyPatch) -> None:
    captured_options = []

    class MockRuntime:
        def __init__(self, *, options: Any) -> None:
            captured_options.append(options)

    monkeypatch.setattr(temporalio.bridge.runtime, "Runtime", MockRuntime)
    monkeypatch.setattr(
        temporalio.bridge.metric.MetricMeter, "create", staticmethod(lambda _: None)
    )

    Runtime(telemetry=TelemetryConfig())
    Runtime(telemetry=TelemetryConfig(), disable_environment_info=True)

    assert [option.disable_environment_info for option in captured_options] == [
        False,
        True,
    ]


def test_runtime_environment_info_can_be_enabled() -> None:
    Runtime(telemetry=TelemetryConfig(), disable_environment_info=False)


def test_runtime_ref_creates_default():
    ref = _RuntimeRef()
    assert not ref._default_runtime
    ref.default()
    assert ref._default_runtime


def test_runtime_ref_prevents_default():
    ref = _RuntimeRef()
    ref.prevent_default()
    with pytest.raises(RuntimeError) as exc_info:
        ref.default()
    assert exc_info.match(
        "Cannot create default Runtime after Runtime.prevent_default has been called"
    )

    # explicitly setting a default runtime will allow future calls to `default()``
    explicit_runtime = Runtime(telemetry=TelemetryConfig())
    ref.set_default(explicit_runtime)

    assert ref.default() is explicit_runtime


def test_runtime_ref_prevent_default_errors_after_default():
    ref = _RuntimeRef()
    ref.default()
    with pytest.raises(RuntimeError) as exc_info:
        ref.prevent_default()

    assert exc_info.match(
        "Runtime.prevent_default called after default runtime has been created"
    )


def test_runtime_ref_set_default():
    ref = _RuntimeRef()
    explicit_runtime = Runtime(telemetry=TelemetryConfig())
    ref.set_default(explicit_runtime)
    assert ref.default() is explicit_runtime

    new_runtime = Runtime(telemetry=TelemetryConfig())

    with pytest.raises(RuntimeError) as exc_info:
        ref.set_default(new_runtime)
    assert exc_info.match("Runtime default already set")

    ref.set_default(new_runtime, error_if_already_set=False)
    assert ref.default() is new_runtime
