"""Tests for temporalio.contrib.aws.lambda_worker."""

from __future__ import annotations

import asyncio
import dataclasses
import itertools
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from temporalio.common import WorkerDeploymentVersion
from temporalio.contrib.aws.lambda_worker._configure import (
    LambdaWorkerConfig,
    _run_shutdown_hooks,
)
from temporalio.contrib.aws.lambda_worker._defaults import (
    DEFAULT_MAX_CACHED_WORKFLOWS,
    DEFAULT_MAX_CONCURRENT_ACTIVITIES,
    DEFAULT_MAX_CONCURRENT_LOCAL_ACTIVITIES,
    DEFAULT_MAX_CONCURRENT_NEXUS_TASKS,
    DEFAULT_MAX_CONCURRENT_WORKFLOW_TASKS,
    apply_lambda_worker_defaults,
    build_lambda_identity,
    lambda_default_config_file_path,
)
from temporalio.contrib.aws.lambda_worker._run_worker import (
    _default_load_config,
    _run_worker_internal,
    _WorkerDeps,
)
from temporalio.worker import WorkerConfig

TEST_VERSION = WorkerDeploymentVersion(
    deployment_name="test-deployment",
    build_id="test-build",
)


# ---- LambdaWorkerConfig tests ----


class TestLambdaWorkerConfig:
    def test_worker_config_task_queue(self) -> None:
        config = LambdaWorkerConfig()
        assert config.worker_config.get("task_queue") is None
        config.worker_config["task_queue"] = "my-queue"
        assert config.worker_config["task_queue"] == "my-queue"

    def test_worker_config_workflows(self) -> None:
        config = LambdaWorkerConfig()

        class FakeWorkflow:
            pass

        config.worker_config["workflows"] = [FakeWorkflow]
        assert FakeWorkflow in config.worker_config["workflows"]

    def test_worker_config_activities(self) -> None:
        config = LambdaWorkerConfig()

        def fake_activity() -> None:
            pass

        config.worker_config["activities"] = [fake_activity]
        assert fake_activity in config.worker_config["activities"]

    def test_client_connect_config_directly_modifiable(self) -> None:
        config = LambdaWorkerConfig()
        config.client_connect_config["namespace"] = "custom-ns"
        assert config.client_connect_config["namespace"] == "custom-ns"

    def test_worker_config_directly_modifiable(self) -> None:
        config = LambdaWorkerConfig()
        config.worker_config["max_concurrent_activities"] = 42
        assert config.worker_config["max_concurrent_activities"] == 42

    def test_shutdown_deadline_buffer(self) -> None:
        config = LambdaWorkerConfig()
        config.shutdown_deadline_buffer = timedelta(seconds=5)
        assert config.shutdown_deadline_buffer == timedelta(seconds=5)

    def test_shutdown_hooks_list(self) -> None:
        config = LambdaWorkerConfig()
        fn = MagicMock()
        config.shutdown_hooks.append(fn)
        assert fn in config.shutdown_hooks

    @pytest.mark.asyncio
    async def test_run_shutdown_hooks_in_order(self) -> None:
        config = LambdaWorkerConfig()
        order: list[str] = []
        config.shutdown_hooks.append(lambda: order.append("first"))
        config.shutdown_hooks.append(lambda: order.append("second"))
        await _run_shutdown_hooks(config)
        assert order == ["first", "second"]

    @pytest.mark.asyncio
    async def test_run_shutdown_hooks_async(self) -> None:
        config = LambdaWorkerConfig()
        called = False

        async def async_hook() -> None:
            nonlocal called
            called = True

        config.shutdown_hooks.append(async_hook)
        await _run_shutdown_hooks(config)
        assert called

    @pytest.mark.asyncio
    async def test_run_shutdown_hooks_non_coroutine_awaitable(self) -> None:
        config = LambdaWorkerConfig()
        order: list[str] = []

        async def flush(name: str) -> None:
            await asyncio.sleep(0)
            order.append(name)

        async def flush_all() -> None:
            await asyncio.gather(flush("traces"), flush("metrics"))

        # Returns a Task, which is awaitable but not a coroutine
        config.shutdown_hooks.append(lambda: asyncio.ensure_future(flush_all()))
        config.shutdown_hooks.append(lambda: order.append("last"))
        await _run_shutdown_hooks(config)
        assert order == ["traces", "metrics", "last"]

    @pytest.mark.asyncio
    async def test_run_shutdown_hooks_error_continues(self) -> None:
        config = LambdaWorkerConfig()
        second_called = False

        def failing_hook() -> None:
            raise RuntimeError("flush failed")

        def second_hook() -> None:
            nonlocal second_called
            second_called = True

        config.shutdown_hooks.append(failing_hook)
        config.shutdown_hooks.append(second_hook)
        await _run_shutdown_hooks(config)
        assert second_called

    def test_is_dataclass(self) -> None:
        assert dataclasses.is_dataclass(LambdaWorkerConfig)

    def test_default_field_independence(self) -> None:
        """Each instance gets its own mutable containers."""
        a = LambdaWorkerConfig()
        b = LambdaWorkerConfig()
        a.worker_config["max_concurrent_activities"] = 99
        assert "max_concurrent_activities" not in b.worker_config


# ---- Defaults tests ----


class TestDefaults:
    def test_apply_lambda_worker_defaults(self) -> None:
        config: WorkerConfig = {}
        apply_lambda_worker_defaults(config)
        assert (
            config.get("max_concurrent_activities") == DEFAULT_MAX_CONCURRENT_ACTIVITIES
        )
        assert (
            config.get("max_concurrent_workflow_tasks")
            == DEFAULT_MAX_CONCURRENT_WORKFLOW_TASKS
        )
        assert (
            config.get("max_concurrent_local_activities")
            == DEFAULT_MAX_CONCURRENT_LOCAL_ACTIVITIES
        )
        assert (
            config.get("max_concurrent_nexus_tasks")
            == DEFAULT_MAX_CONCURRENT_NEXUS_TASKS
        )
        assert config.get("max_cached_workflows") == DEFAULT_MAX_CACHED_WORKFLOWS
        assert config.get("disable_eager_activity_execution") is True

    def test_apply_lambda_worker_defaults_preserves_existing(self) -> None:
        config: WorkerConfig = {
            "max_concurrent_activities": 50,
            "graceful_shutdown_timeout": timedelta(seconds=10),
        }
        apply_lambda_worker_defaults(config)
        assert config.get("max_concurrent_activities") == 50
        assert config.get("graceful_shutdown_timeout") == timedelta(seconds=10)
        assert config.get("disable_eager_activity_execution") is True

    def test_build_lambda_identity(self) -> None:
        assert (
            build_lambda_identity("req-123", "arn:aws:lambda:us-east-1:123:function:f")
            == "req-123@arn:aws:lambda:us-east-1:123:function:f"
        )

    def test_build_lambda_identity_empty(self) -> None:
        assert build_lambda_identity("", "") == "unknown@unknown"

    def test_lambda_default_config_file_path_env_var(self) -> None:
        env = {"TEMPORAL_CONFIG_FILE": "/custom/path.toml"}
        assert (
            lambda_default_config_file_path(env.get)  # type: ignore[arg-type]
            == Path("/custom/path.toml")
        )

    def test_lambda_default_config_file_path_lambda_root(self) -> None:
        env = {"LAMBDA_TASK_ROOT": "/var/task"}
        assert (
            lambda_default_config_file_path(env.get)  # type: ignore[arg-type]
            == Path("/var/task/temporal.toml")
        )

    def test_lambda_default_config_file_path_cwd(self) -> None:
        env: dict[str, str] = {}
        assert (
            lambda_default_config_file_path(env.get)  # type: ignore[arg-type]
            == Path("temporal.toml")
        )


def test_default_load_config_secrets_manager_extension(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TEMPORAL_CONFIG_FILE", str(tmp_path / "temporal.toml"))
    monkeypatch.delenv("TEMPORAL_API_KEY", raising=False)
    monkeypatch.delenv("PARAMETERS_SECRETS_EXTENSION_HTTP_PORT", raising=False)
    monkeypatch.delenv("AWS_LAMBDA_FUNCTION_NAME", raising=False)
    monkeypatch.setenv("TEMPORAL_EXT_AWS_SECRETS_MANAGER_API_KEY_ID", "")

    config = _default_load_config(lambda _: None)
    assert "plugins" not in config

    # Secrets aren't fetched until a client connects, so loading needs no AWS access
    monkeypatch.setenv(
        "TEMPORAL_EXT_AWS_SECRETS_MANAGER_API_KEY_ID", "my-api-key-secret"
    )
    config = _default_load_config(lambda _: None)
    plugins = config.get("plugins")
    assert plugins and len(plugins) == 1
    assert plugins[0].name() == "temporalio.contrib.aws.secrets_manager"

    monkeypatch.setenv("TEMPORAL_API_KEY", "my-api-key")
    with pytest.raises(
        RuntimeError, match="API key secret ID cannot be set with an API key"
    ):
        _default_load_config(lambda _: None)


# ---- RunWorker tests ----


def _make_lambda_context(
    *,
    remaining_ms: int = 3_600_000,
    request_id: str = "req-123",
    function_arn: str = "arn:aws:lambda:us-east-1:123:function:my-func",
) -> Any:
    """Create a mock Lambda context object."""
    ctx = MagicMock()
    ctx.get_remaining_time_in_millis.return_value = remaining_ms
    ctx.aws_request_id = request_id
    ctx.invoked_function_arn = function_arn
    return ctx


def _make_test_deps(
    *,
    connect_kwargs_capture: list[dict[str, Any]] | None = None,
    worker_kwargs_capture: list[dict[str, Any]] | None = None,
) -> _WorkerDeps:
    """Create test deps with mocked connect and worker."""
    mock_client = MagicMock()
    mock_worker = MagicMock()
    mock_worker.run = AsyncMock()

    async def fake_connect(**kwargs: Any) -> Any:
        if connect_kwargs_capture is not None:
            connect_kwargs_capture.append(kwargs)
        return mock_client

    def fake_create_worker(_client: Any, **kwargs: Any) -> Any:
        if worker_kwargs_capture is not None:
            worker_kwargs_capture.append(kwargs)
        return mock_worker

    return _WorkerDeps(
        connect=fake_connect,
        create_worker=fake_create_worker,
        load_config=lambda: {},
        getenv={"TEMPORAL_TASK_QUEUE": "test-queue"}.get,  # type: ignore[arg-type]
        extract_lambda_ctx=lambda ctx: (
            (
                ctx.aws_request_id,
                ctx.invoked_function_arn,
            )
            if hasattr(ctx, "aws_request_id")
            else None
        ),
    )


async def _connect_fails(**_kwargs: Any) -> Any:
    raise RuntimeError("cannot connect")


def _create_worker_fails(_client: Any, **_kwargs: Any) -> Any:
    raise ValueError("bad worker config")


async def _run_fails() -> None:
    raise RuntimeError("worker boom")


async def _run_cancelled() -> None:
    raise asyncio.CancelledError()


def _create_worker_running(run: Callable[[], Awaitable[None]]) -> Callable[..., Any]:
    """A create_worker whose worker runs *run* instead of returning right away."""
    worker = MagicMock()
    worker.run = run
    return lambda _client, **_kwargs: worker


def _invoke(
    handler: Callable[[Any, Any], None], error: type[BaseException] | None
) -> None:
    """Invoke *handler* once, expecting it to raise *error* if one is given."""
    if error is None:
        handler({}, _make_lambda_context())
    else:
        with pytest.raises(error):
            handler({}, _make_lambda_context())


# (deps overrides, expected exception) for each way an invocation can end.
_INVOCATION_ENDINGS = [
    pytest.param({}, None, id="success"),
    pytest.param({"getenv": lambda _: None}, ValueError, id="task-queue-error"),
    pytest.param({"connect": _connect_fails}, RuntimeError, id="connect-error"),
    pytest.param(
        {"create_worker": _create_worker_fails}, ValueError, id="create-worker-error"
    ),
    pytest.param(
        {"create_worker": _create_worker_running(_run_fails)},
        RuntimeError,
        id="worker-error",
    ),
    pytest.param(
        {"create_worker": _create_worker_running(_run_cancelled)},
        asyncio.CancelledError,
        id="cancelled",
    ),
]


class TestRunWorkerInternal:
    def test_returns_handler(self) -> None:
        deps = _make_test_deps()
        handler = _run_worker_internal(TEST_VERSION, lambda config: None, deps)
        assert callable(handler)

    def test_success(self) -> None:
        deps = _make_test_deps()

        def configure(config: LambdaWorkerConfig) -> None:
            config.worker_config["workflows"] = [type("FakeWf", (), {})]

        handler = _run_worker_internal(TEST_VERSION, configure, deps)
        handler({}, _make_lambda_context())

    def test_configure_callback_error(self) -> None:
        deps = _make_test_deps()

        def bad_configure(_config: LambdaWorkerConfig) -> None:
            raise RuntimeError("bad config")

        # configure runs per invocation, so the error surfaces when the handler is invoked.
        handler = _run_worker_internal(TEST_VERSION, bad_configure, deps)
        with pytest.raises(RuntimeError, match="bad config"):
            handler({}, _make_lambda_context())

    def test_missing_task_queue(self) -> None:
        deps = _make_test_deps()
        deps.getenv = lambda _: None  # type: ignore[assignment]
        handler = _run_worker_internal(TEST_VERSION, lambda config: None, deps)
        with pytest.raises(ValueError, match="task queue not configured"):
            handler({}, _make_lambda_context())

    def test_missing_version(self) -> None:
        deps = _make_test_deps()
        with pytest.raises(ValueError, match="version is required"):
            _run_worker_internal(
                WorkerDeploymentVersion(deployment_name="", build_id=""),
                lambda config: None,
                deps,
            )

    def test_user_overrides_applied(self) -> None:
        connect_capture: list[dict[str, Any]] = []
        worker_capture: list[dict[str, Any]] = []
        deps = _make_test_deps(
            connect_kwargs_capture=connect_capture,
            worker_kwargs_capture=worker_capture,
        )

        def configure(config: LambdaWorkerConfig) -> None:
            config.worker_config["task_queue"] = "user-queue"
            config.client_connect_config["namespace"] = "custom-ns"
            config.worker_config["max_concurrent_activities"] = 99

        handler = _run_worker_internal(TEST_VERSION, configure, deps)
        handler({}, _make_lambda_context())

        assert connect_capture[0]["namespace"] == "custom-ns"
        assert worker_capture[0]["max_concurrent_activities"] == 99

    def test_client_plugins_copied_per_invocation(self) -> None:
        connect_capture: list[dict[str, Any]] = []
        deps = _make_test_deps(connect_kwargs_capture=connect_capture)
        base_plugin = MagicMock()
        deps.load_config = lambda: {"plugins": [base_plugin]}
        user_plugin = MagicMock()

        def configure(config: LambdaWorkerConfig) -> None:
            # Appending in place mustn't affect later invocations
            plugins = config.client_connect_config.get("plugins")
            assert isinstance(plugins, list)
            plugins.append(user_plugin)

        handler = _run_worker_internal(TEST_VERSION, configure, deps)
        handler({}, _make_lambda_context())
        handler({}, _make_lambda_context())

        assert [c["plugins"] for c in connect_capture] == [
            [base_plugin, user_plugin],
            [base_plugin, user_plugin],
        ]

    def test_lambda_defaults_applied(self) -> None:
        worker_capture: list[dict[str, Any]] = []
        deps = _make_test_deps(worker_kwargs_capture=worker_capture)
        handler = _run_worker_internal(TEST_VERSION, lambda config: None, deps)
        handler({}, _make_lambda_context())

        kwargs = worker_capture[0]
        assert kwargs["max_concurrent_activities"] == DEFAULT_MAX_CONCURRENT_ACTIVITIES
        assert (
            kwargs["max_concurrent_workflow_tasks"]
            == DEFAULT_MAX_CONCURRENT_WORKFLOW_TASKS
        )
        assert kwargs["disable_eager_activity_execution"] is True
        dc = kwargs["deployment_config"]
        assert dc.use_worker_versioning is True
        assert dc.version == TEST_VERSION

    def test_identity_from_lambda_context(self) -> None:
        connect_capture: list[dict[str, Any]] = []
        deps = _make_test_deps(connect_kwargs_capture=connect_capture)
        handler = _run_worker_internal(TEST_VERSION, lambda config: None, deps)
        handler(
            {},
            _make_lambda_context(
                request_id="req-abc-123",
                function_arn="arn:aws:lambda:us-east-1:123456:function:my-func",
            ),
        )

        assert (
            connect_capture[0]["identity"]
            == "req-abc-123@arn:aws:lambda:us-east-1:123456:function:my-func"
        )

    def test_identity_user_override_wins(self) -> None:
        connect_capture: list[dict[str, Any]] = []
        deps = _make_test_deps(connect_kwargs_capture=connect_capture)

        def configure(config: LambdaWorkerConfig) -> None:
            config.client_connect_config["identity"] = "my-custom-identity"

        handler = _run_worker_internal(TEST_VERSION, configure, deps)
        handler({}, _make_lambda_context())
        assert connect_capture[0]["identity"] == "my-custom-identity"

    def test_identity_no_lambda_context(self) -> None:
        connect_capture: list[dict[str, Any]] = []
        deps = _make_test_deps(connect_kwargs_capture=connect_capture)
        deps.extract_lambda_ctx = lambda ctx: None
        handler = _run_worker_internal(TEST_VERSION, lambda config: None, deps)
        handler({}, MagicMock(spec=[]))
        assert "identity" not in connect_capture[0]

    def test_shutdown_hooks_called(self) -> None:
        deps = _make_test_deps()
        shutdown_called = False

        def configure(config: LambdaWorkerConfig) -> None:
            def hook() -> None:
                nonlocal shutdown_called
                shutdown_called = True

            config.shutdown_hooks.append(hook)

        handler = _run_worker_internal(TEST_VERSION, configure, deps)
        handler({}, _make_lambda_context())
        assert shutdown_called

    def test_shutdown_hooks_called_per_invocation(self) -> None:
        deps = _make_test_deps()
        shutdown_count = 0

        def configure(config: LambdaWorkerConfig) -> None:
            def hook() -> None:
                nonlocal shutdown_count
                shutdown_count += 1

            config.shutdown_hooks.append(hook)

        handler = _run_worker_internal(TEST_VERSION, configure, deps)
        handler({}, _make_lambda_context())
        handler({}, _make_lambda_context())
        handler({}, _make_lambda_context())
        assert shutdown_count == 3

    def test_shutdown_hooks_multiple_funcs_order(self) -> None:
        deps = _make_test_deps()
        order: list[str] = []

        def configure(config: LambdaWorkerConfig) -> None:
            config.shutdown_hooks.append(lambda: order.append("first"))
            config.shutdown_hooks.append(lambda: order.append("second"))

        handler = _run_worker_internal(TEST_VERSION, configure, deps)
        handler({}, _make_lambda_context())
        assert order == ["first", "second"]

    def test_shutdown_hooks_error_continues(self) -> None:
        deps = _make_test_deps()
        second_called = False

        def configure(config: LambdaWorkerConfig) -> None:
            def failing() -> None:
                raise RuntimeError("flush failed")

            def second() -> None:
                nonlocal second_called
                second_called = True

            config.shutdown_hooks.append(failing)
            config.shutdown_hooks.append(second)

        handler = _run_worker_internal(TEST_VERSION, configure, deps)
        handler({}, _make_lambda_context())
        assert second_called

    @pytest.mark.parametrize(("overrides", "error"), _INVOCATION_ENDINGS)
    def test_shutdown_hooks_run_however_invocation_ends(
        self, overrides: dict[str, Any], error: type[BaseException] | None
    ) -> None:
        deps = dataclasses.replace(_make_test_deps(), **overrides)
        hook_calls = 0

        def configure(config: LambdaWorkerConfig) -> None:
            def hook() -> None:
                nonlocal hook_calls
                hook_calls += 1

            config.shutdown_hooks.append(hook)

        handler = _run_worker_internal(TEST_VERSION, configure, deps)
        _invoke(handler, error)
        assert hook_calls == 1

    def test_shutdown_hook_error_keeps_invocation_failure(self) -> None:
        deps = dataclasses.replace(
            _make_test_deps(), create_worker=_create_worker_running(_run_fails)
        )
        order: list[str] = []

        def configure(config: LambdaWorkerConfig) -> None:
            def failing() -> None:
                raise RuntimeError("flush failed")

            config.shutdown_hooks.append(failing)
            config.shutdown_hooks.append(lambda: order.append("second"))

        handler = _run_worker_internal(TEST_VERSION, configure, deps)
        with pytest.raises(RuntimeError, match="worker boom"):
            handler({}, _make_lambda_context())
        assert order == ["second"]

    def test_shutdown_hooks_run_when_deadline_is_too_short(self) -> None:
        deps = _make_test_deps()
        order: list[str] = []

        def configure(config: LambdaWorkerConfig) -> None:
            config.shutdown_deadline_buffer = timedelta(milliseconds=1500)
            config.shutdown_hooks.append(lambda: order.append("hook"))

        handler = _run_worker_internal(TEST_VERSION, configure, deps)
        with pytest.raises(RuntimeError, match="Lambda timeout is too short"):
            handler({}, _make_lambda_context(remaining_ms=2000))
        assert order == ["hook"]

    def test_shutdown_hooks_run_when_deadline_stops_worker(self) -> None:
        """The usual end of an invocation: the worker is cancelled at the deadline."""

        async def run_until_cancelled() -> None:
            await asyncio.Event().wait()

        deps = dataclasses.replace(
            _make_test_deps(), create_worker=_create_worker_running(run_until_cancelled)
        )
        order: list[str] = []

        def configure(config: LambdaWorkerConfig) -> None:
            config.shutdown_deadline_buffer = timedelta(milliseconds=500)
            config.shutdown_hooks.append(lambda: order.append("hook"))

        # The first reading passes the deadline check, the second leaves 50ms for work.
        context = _make_lambda_context()
        context.get_remaining_time_in_millis.side_effect = [2000, 550]
        handler = _run_worker_internal(TEST_VERSION, configure, deps)
        handler({}, context)
        assert order == ["hook"]

    def test_tight_deadline_raises_error(self) -> None:
        deps = _make_test_deps()

        def configure(config: LambdaWorkerConfig) -> None:
            config.shutdown_deadline_buffer = timedelta(milliseconds=1500)

        handler = _run_worker_internal(TEST_VERSION, configure, deps)
        with pytest.raises(RuntimeError, match="Lambda timeout is too short"):
            handler({}, _make_lambda_context(remaining_ms=2000))

    def test_tight_deadline_logs_warning(self) -> None:
        deps = _make_test_deps()

        def configure(config: LambdaWorkerConfig) -> None:
            config.shutdown_deadline_buffer = timedelta(milliseconds=500)

        handler = _run_worker_internal(TEST_VERSION, configure, deps)
        with patch(
            "temporalio.contrib.aws.lambda_worker._run_worker.logger"
        ) as mock_logger:
            handler({}, _make_lambda_context(remaining_ms=2000))
            mock_logger.warning.assert_called_once()
            assert "less than 5s" in mock_logger.warning.call_args[0][0]

    def test_per_invocation_lifecycle(self) -> None:
        """Each invocation creates its own client and worker."""
        connect_count = 0
        deps = _make_test_deps()
        original_connect = deps.connect

        async def counting_connect(**kwargs: Any) -> Any:
            nonlocal connect_count
            connect_count += 1
            return await original_connect(**kwargs)

        deps.connect = counting_connect

        handler = _run_worker_internal(TEST_VERSION, lambda config: None, deps)
        handler({}, _make_lambda_context())
        handler({}, _make_lambda_context())
        handler({}, _make_lambda_context())
        assert connect_count == 3

    def test_task_queue_from_config(self) -> None:
        worker_capture: list[dict[str, Any]] = []
        deps = _make_test_deps(worker_kwargs_capture=worker_capture)
        deps.getenv = lambda _: None  # type: ignore[assignment]

        def configure(config: LambdaWorkerConfig) -> None:
            config.worker_config["task_queue"] = "explicit-queue"

        handler = _run_worker_internal(TEST_VERSION, configure, deps)
        handler({}, _make_lambda_context())
        assert worker_capture[0]["task_queue"] == "explicit-queue"

    def test_task_queue_pre_populated_from_env(self) -> None:
        """Task queue is pre-populated from TEMPORAL_TASK_QUEUE env var."""
        deps = _make_test_deps()
        task_queues: list[str | None] = []

        def configure(config: LambdaWorkerConfig) -> None:
            task_queues.append(config.worker_config.get("task_queue"))

        handler = _run_worker_internal(TEST_VERSION, configure, deps)
        handler({}, _make_lambda_context())
        assert task_queues[0] == "test-queue"

    def test_config_pre_populated_with_defaults(self) -> None:
        """Configure callback receives pre-populated LambdaWorkerConfig."""
        deps = _make_test_deps()
        captured: list[LambdaWorkerConfig] = []

        def configure(config: LambdaWorkerConfig) -> None:
            captured.append(config)

        handler = _run_worker_internal(TEST_VERSION, configure, deps)
        handler({}, _make_lambda_context())
        wc = captured[0].worker_config
        assert wc.get("max_concurrent_activities") == DEFAULT_MAX_CONCURRENT_ACTIVITIES
        assert wc.get("disable_eager_activity_execution") is True
        dc = wc.get("deployment_config")
        assert dc is not None
        assert dc.use_worker_versioning is True
        assert dc.version == TEST_VERSION

    def test_no_deadline_runs_until_complete(self) -> None:
        """When no deadline is available, worker runs until it completes."""
        deps = _make_test_deps()
        handler = _run_worker_internal(TEST_VERSION, lambda config: None, deps)
        ctx = MagicMock(spec=["aws_request_id", "invoked_function_arn"])
        ctx.aws_request_id = "req-123"
        ctx.invoked_function_arn = "arn:aws:lambda:us-east-1:123:function:f"
        handler({}, ctx)


class TestAsyncConfigure:
    """configure may be sync, an async coroutine, or an async generator; all run once per
    invocation inside that invocation's event loop."""

    def test_async_configure_called_per_invocation(self) -> None:
        deps = _make_test_deps()
        calls = 0

        async def configure(config: LambdaWorkerConfig) -> None:
            nonlocal calls
            calls += 1
            config.worker_config["task_queue"] = "async-queue"

        handler = _run_worker_internal(TEST_VERSION, configure, deps)
        handler({}, _make_lambda_context())
        handler({}, _make_lambda_context())
        assert calls == 2

    def test_async_configure_can_set_data_converter(self) -> None:
        connect_capture: list[dict[str, Any]] = []
        deps = _make_test_deps(connect_kwargs_capture=connect_capture)
        sentinel = object()

        async def configure(config: LambdaWorkerConfig) -> None:
            config.client_connect_config["data_converter"] = sentinel  # type: ignore[typeddict-item]

        handler = _run_worker_internal(TEST_VERSION, configure, deps)
        handler({}, _make_lambda_context())
        assert connect_capture[0]["data_converter"] is sentinel

    def test_async_generator_setup_runs_before_connect_teardown_after(self) -> None:
        order: list[str] = []
        deps = _make_test_deps()

        original_connect = deps.connect

        async def tracking_connect(**kwargs: Any) -> Any:
            order.append("connect")
            return await original_connect(**kwargs)

        deps.connect = tracking_connect

        async def configure(config: LambdaWorkerConfig):
            order.append("setup")
            config.worker_config["task_queue"] = "gen-queue"
            yield
            order.append("teardown")

        handler = _run_worker_internal(TEST_VERSION, configure, deps)
        handler({}, _make_lambda_context())
        assert order == ["setup", "connect", "teardown"]

    def test_async_generator_teardown_runs_on_error(self) -> None:
        """Teardown after the yield runs even when the worker run raises."""
        torn_down = False
        deps = _make_test_deps()

        async def failing_run() -> None:
            raise RuntimeError("worker boom")

        def fake_create_worker(_client: Any, **_kwargs: Any) -> Any:
            w = MagicMock()
            w.run = failing_run
            return w

        deps.create_worker = fake_create_worker

        async def configure(config: LambdaWorkerConfig):
            nonlocal torn_down
            config.worker_config["task_queue"] = "gen-queue"
            try:
                yield
            finally:
                torn_down = True

        handler = _run_worker_internal(TEST_VERSION, configure, deps)
        with pytest.raises(RuntimeError, match="worker boom"):
            handler({}, _make_lambda_context())
        assert torn_down

    @pytest.mark.parametrize(("overrides", "error"), _INVOCATION_ENDINGS)
    def test_async_generator_shutdown_hooks_run_before_teardown(
        self, overrides: dict[str, Any], error: type[BaseException] | None
    ) -> None:
        """Shutdown hooks run before the post-yield teardown however the invocation ends,
        so a hook can still use the resource the teardown closes."""
        deps = dataclasses.replace(_make_test_deps(), **overrides)
        events: list[str] = []

        async def configure(config: LambdaWorkerConfig):
            config.shutdown_hooks.append(lambda: events.append("hook"))
            try:
                yield
            finally:
                events.append("teardown")

        handler = _run_worker_internal(TEST_VERSION, configure, deps)
        _invoke(handler, error)
        assert events == ["hook", "teardown"]

    def test_async_generator_resource_per_invocation(self) -> None:
        """Each invocation builds and tears down its own resource instance. Tagging each
        resource with a construction sequence number proves the instances are distinct
        (open-1/close-1, then open-2/close-2) rather than one resource reopened."""
        events: list[str] = []
        counter = itertools.count(1)
        deps = _make_test_deps()

        class FakeResource:
            def __init__(self) -> None:
                self.n = next(counter)

            async def __aenter__(self) -> FakeResource:
                events.append(f"open-{self.n}")
                return self

            async def __aexit__(self, *exc: Any) -> None:
                events.append(f"close-{self.n}")

        async def configure(config: LambdaWorkerConfig):
            config.worker_config["task_queue"] = "gen-queue"
            async with FakeResource():
                yield

        handler = _run_worker_internal(TEST_VERSION, configure, deps)
        handler({}, _make_lambda_context())
        handler({}, _make_lambda_context())
        assert events == ["open-1", "close-1", "open-2", "close-2"]

    def test_async_configure_validates_task_queue_per_invocation(self) -> None:
        deps = _make_test_deps()
        deps.getenv = lambda _: None  # type: ignore[assignment]

        async def configure(_config: LambdaWorkerConfig) -> None:
            pass

        handler = _run_worker_internal(TEST_VERSION, configure, deps)
        with pytest.raises(ValueError, match="task queue not configured"):
            handler({}, _make_lambda_context())

    def test_asynccontextmanager_decorated_configure_supported(self) -> None:
        """A @asynccontextmanager-decorated configure is entered and exited per invocation,
        the same as a bare async generator."""
        events: list[str] = []
        deps = _make_test_deps()

        @asynccontextmanager
        async def configure(config: LambdaWorkerConfig):
            events.append("setup")
            config.worker_config["task_queue"] = "gen-queue"
            yield
            events.append("teardown")

        handler = _run_worker_internal(TEST_VERSION, configure, deps)
        handler({}, _make_lambda_context())
        assert events == ["setup", "teardown"]
