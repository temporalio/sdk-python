use futures::channel::mpsc::Receiver;
use parking_lot::{MappedRwLockReadGuard, Mutex, RwLock, RwLockReadGuard};
use pyo3::exceptions::{PyAssertionError, PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use pythonize::pythonize;
use std::collections::HashMap;
use std::future::Future;
use std::net::SocketAddr;
use std::pin::Pin;
use std::str::FromStr;
use std::sync::{Arc, Weak};
use std::time::{Duration, UNIX_EPOCH};
use temporalio_common::telemetry::metrics::core::MetricCallBufferer;
use temporalio_common::telemetry::metrics::CoreMeter;
use temporalio_common::telemetry::{
    build_otlp_metric_exporter, start_prometheus_metric_exporter, CoreLog, CoreLogStreamConsumer,
    Logger, LoggerFormat, MetricTemporality, OtelCollectorOptions, OtlpProtocol,
    PrometheusExporterOptions, TelemetryOptions,
};
use temporalio_sdk_core::telemetry::MetricsCallBuffer;
use temporalio_sdk_core::{CoreRuntime, TokioRuntimeBuilder};
use tokio::{runtime::Handle, task::JoinHandle};
use tokio_stream::StreamExt;
use tracing::Level;
use url::Url;

use crate::metric::{convert_metric_events, BufferedMetricRef, BufferedMetricUpdate};

#[pyclass]
pub struct RuntimeRef {
    pub(crate) runtime: Runtime,
}

#[derive(Clone)]
pub(crate) struct Runtime {
    pub(crate) core: Arc<CoreRuntimeHandle>,
    metrics_call_buffer: Option<Arc<MetricsCallBuffer<BufferedMetricRef>>>,
    log_forwarder_handle: Option<Arc<JoinHandle<()>>>,
}

// Python can finish an awaited RPC before the blocking Rust task which delivered
// its result has returned. Join native threads before interpreter finalization,
// while those tasks can still attach to Python and release their thread states.
static RUNTIMES: RuntimeRegistry = RuntimeRegistry::new();

struct RuntimeRegistry {
    state: Mutex<RuntimeRegistryState>,
}

struct RuntimeRegistryState {
    shutting_down: bool,
    runtimes: Vec<Weak<CoreRuntimeHandle>>,
}

impl RuntimeRegistry {
    const fn new() -> Self {
        Self {
            state: Mutex::new(RuntimeRegistryState {
                shutting_down: false,
                runtimes: Vec::new(),
            }),
        }
    }

    fn check_running(&self) -> PyResult<()> {
        self.state.lock().check_running()
    }

    fn register(&self, runtime: &Arc<CoreRuntimeHandle>) -> PyResult<()> {
        let mut state = self.state.lock();
        state.check_running()?;
        state.runtimes.retain(|runtime| runtime.strong_count() > 0);
        state.runtimes.push(Arc::downgrade(runtime));
        Ok(())
    }

    fn begin_shutdown(&self) -> Vec<Weak<CoreRuntimeHandle>> {
        let mut state = self.state.lock();
        state.shutting_down = true;
        std::mem::take(&mut state.runtimes)
    }
}

impl RuntimeRegistryState {
    fn check_running(&self) -> PyResult<()> {
        if self.shutting_down {
            return Err(PyRuntimeError::new_err(
                "Temporal runtimes are shutting down",
            ));
        }
        Ok(())
    }
}

pub(crate) struct CoreRuntimeHandle {
    pid: u32,
    core: RwLock<Option<CoreRuntime>>,
}

impl CoreRuntimeHandle {
    pub(crate) fn read(&self) -> PyResult<MappedRwLockReadGuard<'_, CoreRuntime>> {
        RwLockReadGuard::try_map(self.core.read(), Option::as_ref)
            .map_err(|_| PyRuntimeError::new_err("Temporal runtime has shut down"))
    }

    fn shutdown(&self) {
        // Do not hold the lock while joining threads: their remaining callbacks
        // may try to use this runtime and must be able to observe its shutdown.
        let core = self.core.write().take();
        drop(core);
    }
}

impl Drop for CoreRuntimeHandle {
    fn drop(&mut self) {
        let mut core = self.core.get_mut().take();
        if core.is_some() && self.pid == std::process::id() {
            let _ = Python::try_attach(|py| py.detach(|| drop(core.take())));
        }
        // A forked child or an interpreter which bypassed atexit cannot
        // safely join threads that might still need the interpreter.
        std::mem::forget(core);
    }
}

#[pyfunction]
pub(crate) fn shutdown_runtimes(py: Python) {
    let runtimes = RUNTIMES
        .begin_shutdown()
        .into_iter()
        .filter_map(|runtime| runtime.upgrade())
        .filter(|runtime| runtime.pid == std::process::id())
        .collect::<Vec<_>>();
    // Tokio joins blocking tasks even after their Python futures completed or
    // were cancelled. They must be able to acquire the GIL until the join ends.
    py.detach(|| {
        for runtime in runtimes {
            runtime.shutdown();
        }
    });
}

#[derive(FromPyObject)]
pub struct TelemetryConfig {
    logging: Option<LoggingConfig>,
    metrics: Option<MetricsConfig>,
}

#[derive(FromPyObject)]
pub struct LoggingConfig {
    filter: String,
    forward_to: Option<Py<PyAny>>,
    format: Option<String>,
}

#[pyclass]
pub struct BufferedLogEntry {
    core_log: CoreLog,
}

#[derive(FromPyObject)]
pub struct MetricsConfig {
    // These fields are mutually exclusive
    opentelemetry: Option<OpenTelemetryConfig>,
    prometheus: Option<PrometheusConfig>,
    buffered_with_size: usize,

    attach_service_name: bool,
    global_tags: Option<HashMap<String, String>>,
    metric_prefix: Option<String>,
}

#[derive(FromPyObject)]
pub struct OpenTelemetryConfig {
    url: String,
    headers: HashMap<String, String>,
    metric_periodicity_millis: Option<u64>,
    metric_temporality_delta: bool,
    durations_as_seconds: bool,
    http: bool,
    histogram_bucket_overrides: Option<HashMap<String, Vec<f64>>>,
}

#[derive(FromPyObject)]
pub struct PrometheusConfig {
    bind_address: String,
    counters_total_suffix: bool,
    unit_suffix: bool,
    durations_as_seconds: bool,
    histogram_bucket_overrides: Option<HashMap<String, Vec<f64>>>,
}

#[derive(FromPyObject)]
pub struct RuntimeOptions {
    telemetry: TelemetryConfig,
    worker_heartbeat_interval_millis: Option<u64>,
    disable_environment_info: bool,
}

const FORWARD_LOG_BUFFER_SIZE: usize = 2048;
const FORWARD_LOG_MAX_FREQ_MS: u64 = 10;

pub fn init_runtime(options: RuntimeOptions) -> PyResult<RuntimeRef> {
    RUNTIMES.check_running()?;
    let RuntimeOptions {
        telemetry: TelemetryConfig { logging, metrics },
        worker_heartbeat_interval_millis,
        disable_environment_info,
    } = options;

    // Have to build/start telemetry config pieces
    let telemetry_build = TelemetryOptions::builder();

    // Build logging config, capturing forwarding info to start later
    let mut log_forwarding: Option<(Receiver<CoreLog>, Py<PyAny>)> = None;
    let maybe_logging = if let Some(logging_conf) = logging {
        Some(if let Some(forward_to) = logging_conf.forward_to {
            // Note, actual log forwarding is started later
            let (consumer, stream) = CoreLogStreamConsumer::new(FORWARD_LOG_BUFFER_SIZE);
            log_forwarding = Some((stream, forward_to));
            Logger::Push {
                filter: logging_conf.filter.to_string(),
                consumer: Arc::new(consumer),
            }
        } else {
            Logger::Console {
                filter: logging_conf.filter.to_string(),
                format: logging_conf
                    .format
                    .map(|format| match format.as_str() {
                        "compact" => Ok(LoggerFormat::Compact),
                        "pretty" => Ok(LoggerFormat::Pretty),
                        "json" => Ok(LoggerFormat::Json),
                        _ => Err(PyValueError::new_err("Unrecognized logging format")),
                    })
                    .transpose()?,
            }
        })
    } else {
        None
    };

    let runtime_options = temporalio_sdk_core::RuntimeOptions::builder()
        .telemetry_options(
            telemetry_build
                .maybe_logging(maybe_logging)
                .maybe_attach_service_name(metrics.as_ref().map(|c| c.attach_service_name))
                .maybe_metric_prefix(metrics.as_ref().and_then(|c| c.metric_prefix.clone()))
                .build(),
        )
        .heartbeat_interval(worker_heartbeat_interval_millis.map(Duration::from_millis))
        .disable_environment_info(disable_environment_info)
        .build()
        .map_err(|err| PyValueError::new_err(format!("Invalid runtime options: {err}")))?;

    // Create core runtime which starts tokio multi-thread runtime
    let mut core = CoreRuntime::new(runtime_options, TokioRuntimeBuilder::default())
        .map_err(|err| PyRuntimeError::new_err(format!("Failed initializing runtime: {err}")))?;

    // We late-bind the metrics after core runtime is created since it needs
    // the Tokio handle
    let mut metrics_call_buffer: Option<Arc<MetricsCallBuffer<BufferedMetricRef>>> = None;
    if let Some(metrics_conf) = metrics {
        let _guard = core.tokio_handle().enter();
        // If they want buffered, cannot have Prom/OTel and we make buffered
        if metrics_conf.buffered_with_size > 0 {
            if metrics_conf.opentelemetry.is_some() || metrics_conf.prometheus.is_some() {
                return Err(PyValueError::new_err(
                    "Cannot have buffer size with OpenTelemetry or Prometheus metric config",
                ));
            }
            let buffer = Arc::new(MetricsCallBuffer::new(metrics_conf.buffered_with_size));
            core.telemetry_mut()
                .attach_late_init_metrics(buffer.clone());
            metrics_call_buffer = Some(buffer);
        } else {
            core.telemetry_mut()
                .attach_late_init_metrics(metrics_conf.try_into()?);
        }
    }

    // Start log forwarding if needed
    let log_forwarder_handle = log_forwarding.map(|(stream, callback)| {
        Arc::new(core.tokio_handle().spawn(async move {
            let mut stream = std::pin::pin!(stream.chunks_timeout(
                FORWARD_LOG_BUFFER_SIZE,
                Duration::from_millis(FORWARD_LOG_MAX_FREQ_MS)
            ));
            while let Some(core_logs) = stream.next().await {
                // Create vec of buffered logs
                let entries = core_logs
                    .into_iter()
                    .map(|core_log| BufferedLogEntry { core_log })
                    .collect::<Vec<_>>();
                // We silently swallow errors here because logging them could
                // cause a bad loop and we don't want to assume console presence
                let _ = Python::attach(|py| callback.call1(py, (entries,)));
            }
        }))
    });

    let core = Arc::new(CoreRuntimeHandle {
        pid: std::process::id(),
        core: RwLock::new(Some(core)),
    });
    RUNTIMES.register(&core)?;
    Ok(RuntimeRef {
        runtime: Runtime {
            core,
            metrics_call_buffer,
            log_forwarder_handle,
        },
    })
}

pub fn raise_in_thread(
    _py: Python,
    thread_id: std::os::raw::c_long,
    exc: &Bound<'_, PyAny>,
) -> bool {
    unsafe { pyo3::ffi::PyThreadState_SetAsyncExc(thread_id, exc.as_ptr()) == 1 }
}

/// Runs `fut` on the Tokio runtime of `handle`, and returns a Python awaitable for its result.
pub(crate) fn future_into_py<'a, F, T>(
    handle: &Handle,
    py: Python<'a>,
    fut: F,
) -> PyResult<Bound<'a, PyAny>>
where
    F: Future<Output = PyResult<T>> + Send + 'static,
    T: for<'py> IntoPyObject<'py> + Send + 'static,
{
    let _guard = handle.enter();
    pyo3_async_runtimes::generic::future_into_py::<TokioRuntime, _, T>(py, fut)
}

impl Runtime {
    pub fn future_into_py<'a, F, T>(&self, py: Python<'a>, fut: F) -> PyResult<Bound<'a, PyAny>>
    where
        F: Future<Output = PyResult<T>> + Send + 'static,
        T: for<'py> IntoPyObject<'py> + Send + 'static,
    {
        future_into_py(&self.core.read()?.tokio_handle(), py, fut)
    }

    pub(crate) fn assert_same_process(&self, action: &'static str) -> PyResult<()> {
        let current_pid = std::process::id();
        let runtime_pid = self.core.pid;
        if runtime_pid != current_pid {
            Err(PyAssertionError::new_err(format!(
                "Cannot {action} across forks (original runtime PID is {runtime_pid}, current is {current_pid})",
            )))
        } else {
            Ok(())
        }
    }
}

impl Drop for Runtime {
    fn drop(&mut self) {
        // Clients and workers each hold a clone of the runtime, so only stop the
        // log forwarder when the last clone is dropped
        if let Some(handle) = self.log_forwarder_handle.take().and_then(Arc::into_inner) {
            handle.abort();
        }
    }
}

#[pymethods]
impl RuntimeRef {
    fn retrieve_buffered_metrics(
        &self,
        py: Python,
        durations_as_seconds: bool,
    ) -> Vec<BufferedMetricUpdate> {
        convert_metric_events(
            py,
            self.runtime
                .metrics_call_buffer
                .as_ref()
                .expect("Attempting to retrieve buffered metrics without buffer")
                .retrieve(),
            durations_as_seconds,
        )
    }

    fn write_test_info_log(&self, message: &str, extra_data: &str) -> PyResult<()> {
        let _g = tracing::subscriber::set_default(
            self.runtime
                .core
                .read()?
                .telemetry()
                .trace_subscriber()
                .unwrap()
                .clone(),
        );
        tracing::info!(message, extra_data = extra_data);
        Ok(())
    }

    fn write_test_debug_log(&self, message: &str, extra_data: &str) -> PyResult<()> {
        let _g = tracing::subscriber::set_default(
            self.runtime
                .core
                .read()?
                .telemetry()
                .trace_subscriber()
                .unwrap()
                .clone(),
        );
        tracing::debug!(message, extra_data = extra_data);
        Ok(())
    }
}

// WARNING: This must match temporalio.bridge.runtime.BufferedLogEntry protocol
#[pymethods]
impl BufferedLogEntry {
    #[getter]
    fn target(&self) -> &str {
        &self.core_log.target
    }

    #[getter]
    fn message(&self) -> &str {
        &self.core_log.message
    }

    #[getter]
    fn time(&self) -> f64 {
        self.core_log
            .timestamp
            .duration_since(UNIX_EPOCH)
            .unwrap_or(Duration::ZERO)
            .as_secs_f64()
    }

    #[getter]
    fn level(&self) -> u8 {
        // Convert to Python log levels, with trace as 9
        match self.core_log.level {
            Level::TRACE => 9,
            Level::DEBUG => 10,
            Level::INFO => 20,
            Level::WARN => 30,
            Level::ERROR => 40,
        }
    }

    #[getter]
    fn fields(&self, py: Python<'_>) -> PyResult<HashMap<&str, Py<PyAny>>> {
        self.core_log
            .fields
            .iter()
            .map(|(key, value)| match pythonize(py, value) {
                Ok(value) => Ok((key.as_str(), value.unbind())),
                Err(err) => Err(err.into()),
            })
            .collect()
    }
}

impl TryFrom<MetricsConfig> for Arc<dyn CoreMeter> {
    type Error = PyErr;

    fn try_from(conf: MetricsConfig) -> PyResult<Self> {
        if let Some(otel_conf) = conf.opentelemetry {
            if conf.prometheus.is_some() {
                return Err(PyValueError::new_err(
                    "Cannot have OpenTelemetry and Prometheus metrics",
                ));
            }

            // Build OTel exporter
            let otel_options = OtelCollectorOptions::builder()
                .url(
                    Url::parse(&otel_conf.url)
                        .map_err(|err| PyValueError::new_err(format!("Invalid OTel URL: {err}")))?,
                )
                .headers(otel_conf.headers)
                .use_seconds_for_durations(otel_conf.durations_as_seconds)
                .maybe_metric_periodicity(
                    otel_conf
                        .metric_periodicity_millis
                        .map(Duration::from_millis),
                )
                .maybe_metric_temporality(if otel_conf.metric_temporality_delta {
                    Some(MetricTemporality::Delta)
                } else {
                    None
                })
                .maybe_global_tags(conf.global_tags)
                .maybe_protocol(if otel_conf.http {
                    Some(OtlpProtocol::Http)
                } else {
                    None
                })
                .maybe_histogram_bucket_overrides(otel_conf.histogram_bucket_overrides.map(
                    |overrides| temporalio_common::telemetry::HistogramBucketOverrides {
                        overrides,
                    },
                ))
                .build();
            Ok(Arc::new(build_otlp_metric_exporter(otel_options).map_err(
                |err| PyValueError::new_err(format!("Failed building OTel exporter: {err}")),
            )?))
        } else if let Some(prom_conf) = conf.prometheus {
            // Start prom exporter
            let prom_options = PrometheusExporterOptions::builder()
                .socket_addr(
                    SocketAddr::from_str(&prom_conf.bind_address).map_err(|err| {
                        PyValueError::new_err(format!("Invalid Prometheus address: {err}"))
                    })?,
                )
                .counters_total_suffix(prom_conf.counters_total_suffix)
                .unit_suffix(prom_conf.unit_suffix)
                .use_seconds_for_durations(prom_conf.durations_as_seconds)
                .maybe_global_tags(conf.global_tags)
                .maybe_histogram_bucket_overrides(prom_conf.histogram_bucket_overrides.map(
                    |overrides| temporalio_common::telemetry::HistogramBucketOverrides {
                        overrides,
                    },
                ))
                .build();
            Ok(start_prometheus_metric_exporter(prom_options)
                .map_err(|err| {
                    PyValueError::new_err(format!("Failed starting Prometheus exporter: {err}"))
                })?
                .meter)
        } else {
            Err(PyValueError::new_err(
                "Either OpenTelemetry or Prometheus config must be provided",
            ))
        }
    }
}

// Code below through the rest of the file is similar to
// https://github.com/awestlake87/pyo3-asyncio/blob/v0.16.0/src/tokio.rs but
// altered to support spawning based on current Tokio runtime instead of a
// single static one

pub(crate) struct TokioRuntime;

tokio::task_local! {
    static TASK_LOCALS: std::cell::OnceCell<pyo3_async_runtimes::TaskLocals>;
}

impl pyo3_async_runtimes::generic::Runtime for TokioRuntime {
    type JoinError = tokio::task::JoinError;
    type JoinHandle = tokio::task::JoinHandle<()>;

    fn spawn<F>(fut: F) -> Self::JoinHandle
    where
        F: Future<Output = ()> + Send + 'static,
    {
        tokio::runtime::Handle::current().spawn(fut)
    }

    fn spawn_blocking<F>(f: F) -> Self::JoinHandle
    where
        F: FnOnce() + Send + 'static,
    {
        tokio::runtime::Handle::current().spawn_blocking(f)
    }
}

impl pyo3_async_runtimes::generic::ContextExt for TokioRuntime {
    fn scope<F, R>(
        locals: pyo3_async_runtimes::TaskLocals,
        fut: F,
    ) -> Pin<Box<dyn Future<Output = R> + Send>>
    where
        F: Future<Output = R> + Send + 'static,
    {
        let cell = std::cell::OnceCell::new();
        cell.set(locals).unwrap();

        Box::pin(TASK_LOCALS.scope(cell, fut))
    }

    fn get_task_locals() -> Option<pyo3_async_runtimes::TaskLocals> {
        TASK_LOCALS
            .try_with(|c| c.get().cloned())
            .unwrap_or_default()
    }
}
