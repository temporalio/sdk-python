use futures::future::BoxFuture;
use prost::Message;
use pyo3::exceptions::asyncio::CancelledError;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::sync::PyOnceLock;
use pyo3::types::{PyBytes, PyType};
use std::{
    collections::HashMap,
    future::Future,
    sync::{Arc, Mutex, MutexGuard, OnceLock, PoisonError},
    time::Duration,
};
use temporalio_sdk_core::{StreamRuntimes, StreamRuntimesError, StreamSettings};
use temporalio_streams::proto::{
    AppendRecordsRequest, AppendRecordsResponse, CreateStreamRequest, CreateStreamResponse,
    DescribeStreamRequest, DescribeStreamResponse, ReadRecordsRequest, ReadRecordsResponse,
};
use temporalio_streams::record::StoreLimits;
use temporalio_streams::{
    AppendError, CreateError, DescribeError, ReadError, StreamError, StreamRuntime, StreamStore,
    WireReason,
};

struct PythonStore {
    caller: Py<PyAny>,
    event_loop_task_locals: Arc<OnceLock<pyo3_async_runtimes::TaskLocals>>,
}

enum CallState {
    Pending,
    Running(Py<PyAny>),
    Dropped,
    Done,
}

// Release this lock before taking the GIL. `OnTask` takes the lock while it holds the GIL, so
// the other order can deadlock.
fn lock(state: &Mutex<CallState>) -> MutexGuard<'_, CallState> {
    state.lock().unwrap_or_else(PoisonError::into_inner)
}

#[pyclass]
struct OnTask {
    state: Arc<Mutex<CallState>>,
}

#[pymethods]
impl OnTask {
    fn __call__(&self, task: Py<PyAny>) -> PyResult<()> {
        let mut state = lock(&self.state);
        if matches!(*state, CallState::Dropped) {
            drop(state);
            return Err(CancelledError::new_err(()));
        }
        *state = CallState::Running(task);
        Ok(())
    }
}

// Core drops the future of a call when it stops waiting for it. The guard then cancels the
// Python Store task too, so the Store doesn't go on with a call that nobody waits for.
struct CallGuard<'a> {
    state: Arc<Mutex<CallState>>,
    task_locals: &'a pyo3_async_runtimes::TaskLocals,
}

impl Drop for CallGuard<'_> {
    fn drop(&mut self) {
        let state = std::mem::replace(&mut *lock(&self.state), CallState::Dropped);
        if let CallState::Running(task) = state {
            // `asyncio` needs a cancel from another thread to run on its event loop.
            let _ = Python::try_attach(|py| {
                let cancel = task.getattr(py, "cancel")?;
                let event_loop = self.task_locals.event_loop(py);
                event_loop.call_method1("call_soon_threadsafe", (cancel,))?;
                PyResult::Ok(())
            });
        }
    }
}

impl PythonStore {
    // The Store contract fixes the order at the call, not at the first poll, so schedule it now.
    fn call<'a, Request, Response, R>(
        &'a self,
        method: &'static str,
        operation: &'static str,
        request: &Request,
        request_id: Option<&str>,
    ) -> impl Future<Output = Result<Response, StreamError<R>>> + Send + 'a
    where
        Request: Message,
        Response: Message + Default,
        R: WireReason,
    {
        let task_locals = self.event_loop_task_locals.get();
        let state = Arc::new(Mutex::new(CallState::Pending));
        let guard = task_locals.map(|task_locals| CallGuard {
            state: state.clone(),
            task_locals,
        });
        let called = task_locals.and_then(|task_locals| {
            Python::try_attach(|py| {
                let on_task = OnTask {
                    state: state.clone(),
                };
                let request = PyBytes::new(py, &request.encode_to_vec());
                let caller = self.caller.bind(py);
                let coroutine = match request_id {
                    Some(request_id) => {
                        caller.call_method1(method, (request, request_id, on_task))?
                    }
                    None => caller.call_method1(method, (request, on_task))?,
                };
                pyo3_async_runtimes::into_future_with_locals(task_locals, coroutine)
            })
        });
        async move {
            let Some(_guard) = guard else {
                return Err(StreamError::store_unavailable(
                    "The Worker hasn't set the event loop of its Stream Stores yet",
                ));
            };
            let answer = match called {
                Some(Ok(answer)) => answer.await,
                Some(Err(err)) => Err(err),
                None => return Err(interpreter_gone(operation)),
            };
            let done = Python::try_attach(|py| {
                let _task = std::mem::replace(&mut *lock(&state), CallState::Done);
                match answer {
                    Ok(response) => (response.bind(py).cast::<PyBytes>().ok())
                        .and_then(|bytes| Response::decode(bytes.as_bytes()).ok())
                        .ok_or_else(|| {
                            StreamError::store_corrupt(format!(
                                "The Store didn't answer the {operation} call with its encoded \
                                 response message"
                            ))
                        }),
                    Err(err) => Err(store_error(py, err)),
                }
            });
            done.unwrap_or_else(|| Err(interpreter_gone(operation)))
        }
    }
}

fn interpreter_gone<R: WireReason>(operation: &str) -> StreamError<R> {
    StreamError::store_unavailable(format!(
        "The Python interpreter is shutting down, so the Store can't take the {operation} call"
    ))
}

// A `StreamError` from the Store keeps its reason. Any other exception becomes the retryable
// `STORE_UNAVAILABLE`, which Core's runtime turns into `STORE_CORRUPT` for an append.
fn store_error<R: WireReason>(py: Python<'_>, err: PyErr) -> StreamError<R> {
    let refusal = || -> PyResult<Option<(i32, String)>> {
        let value = err.value(py);
        if !value.is_instance(stream_error_type(py)?)? {
            return Ok(None);
        }
        let reason = value.getattr("reason")?.extract()?;
        Ok(Some((reason, value.getattr("message")?.extract()?)))
    };
    match refusal() {
        Ok(Some((reason, message))) => StreamError::from_wire(reason, message),
        _ => StreamError::store_unavailable(err.to_string()),
    }
}

fn stream_error_type(py: Python<'_>) -> PyResult<&Bound<'_, PyType>> {
    static STREAM_ERROR: PyOnceLock<Py<PyType>> = PyOnceLock::new();
    STREAM_ERROR.import(py, "temporalio.streams", "StreamError")
}

impl StreamStore for PythonStore {
    fn create_stream<'a>(
        &'a self,
        request: &'a CreateStreamRequest,
        request_id: &'a str,
    ) -> BoxFuture<'a, Result<CreateStreamResponse, CreateError>> {
        Box::pin(self.call("create_stream", "CreateStream", request, Some(request_id)))
    }

    fn append_records<'a>(
        &'a self,
        request: &'a AppendRecordsRequest,
        request_id: &'a str,
    ) -> BoxFuture<'a, Result<AppendRecordsResponse, AppendError>> {
        Box::pin(self.call("append_records", "AppendRecords", request, Some(request_id)))
    }

    fn read_records<'a>(
        &'a self,
        request: &'a ReadRecordsRequest,
    ) -> BoxFuture<'a, Result<ReadRecordsResponse, ReadError>> {
        Box::pin(self.call("read_records", "ReadRecords", request, None))
    }

    fn describe_stream<'a>(
        &'a self,
        request: &'a DescribeStreamRequest,
    ) -> BoxFuture<'a, Result<DescribeStreamResponse, DescribeError>> {
        Box::pin(self.call("describe_stream", "DescribeStream", request, None))
    }
}

#[derive(FromPyObject)]
struct StreamLimits {
    max_record_bytes: usize,
    max_batch_bytes: usize,
    max_batch_records: usize,
}

#[derive(FromPyObject)]
struct WorkflowStoreConfig {
    outage_deadline_millis: u64,
    max_pending_append_bytes: usize,
}

#[derive(FromPyObject)]
pub(crate) struct WorkerStreams {
    limits: Option<StreamLimits>,
    default_workflow_store_config: Option<WorkflowStoreConfig>,
    workflow_store_configs: HashMap<String, WorkflowStoreConfig>,
    stores: HashMap<String, Py<PyAny>>,
}

fn store_limits(config: StreamLimits) -> PyResult<StoreLimits> {
    StoreLimits::default()
        .with_max_record_bytes(config.max_record_bytes)
        .and_then(|limits| limits.with_max_batch_bytes(config.max_batch_bytes))
        .and_then(|limits| limits.with_max_batch_records(config.max_batch_records))
        .map_err(|err| PyValueError::new_err(err.message))
}

fn stream_settings(config: WorkflowStoreConfig) -> StreamSettings {
    StreamSettings::builder()
        .outage_deadline(Duration::from_millis(config.outage_deadline_millis))
        .max_pending_append_bytes(config.max_pending_append_bytes)
        .build()
}

impl WorkerStreams {
    pub(crate) fn into_runtimes(
        self,
        task_locals: &Arc<OnceLock<pyo3_async_runtimes::TaskLocals>>,
    ) -> PyResult<StreamRuntimes> {
        let limits = (self.limits.map(store_limits).transpose()?).unwrap_or_default();
        let runtimes = self.stores.into_iter().map(|(name, caller)| {
            let store = PythonStore {
                caller,
                event_loop_task_locals: task_locals.clone(),
            };
            let runtime = StreamRuntime::new(Arc::new(store), limits);
            (name, Arc::new(runtime))
        });
        let to_py = |err: StreamRuntimesError| PyValueError::new_err(err.to_string());
        let mut runtimes = StreamRuntimes::new(runtimes).map_err(to_py)?;
        if let Some(config) = self.default_workflow_store_config {
            runtimes = runtimes.with_settings(stream_settings(config));
        }
        for (store, config) in self.workflow_store_configs {
            runtimes = runtimes
                .with_store_settings(&store, stream_settings(config))
                .map_err(to_py)?;
        }
        Ok(runtimes)
    }
}
