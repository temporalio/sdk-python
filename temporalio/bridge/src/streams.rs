use futures::future::BoxFuture;
use prost::Message;
use pyo3::exceptions::asyncio::CancelledError;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::sync::PyOnceLock;
use pyo3::types::{PyBytes, PyType};
use std::sync::{Arc, Mutex, MutexGuard, OnceLock, PoisonError};
use std::time::Duration;
use temporalio_sdk_core::StreamRuntimes;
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

// Release this lock before acquiring the GIL to avoid a deadlock with `OnTask`.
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

// Dropping a Core future must also stop its Python Store task.
struct CallGuard<'a> {
    state: Arc<Mutex<CallState>>,
    task_locals: &'a pyo3_async_runtimes::TaskLocals,
}

impl Drop for CallGuard<'_> {
    fn drop(&mut self) {
        let state = std::mem::replace(&mut *lock(&self.state), CallState::Dropped);
        if let CallState::Running(task) = state {
            // `asyncio` requires cross-thread cancellation to run through its event loop.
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
    async fn call<Request, Response, R>(
        &self,
        operation: &'static str,
        request: Request,
        request_id: Option<String>,
    ) -> Result<Response, StreamError<R>>
    where
        Request: Message,
        Response: Message + Default,
        R: WireReason,
    {
        let Some(task_locals) = self.event_loop_task_locals.get() else {
            return Err(StreamError::store_unavailable(
                "The Worker hasn't set the event loop of its Stream Stores yet",
            ));
        };
        let state = Arc::new(Mutex::new(CallState::Pending));
        let _guard = CallGuard {
            state: state.clone(),
            task_locals,
        };
        let called = Python::try_attach(|py| {
            let on_task = OnTask {
                state: state.clone(),
            };
            let request = PyBytes::new(py, &request.encode_to_vec());
            let arguments = (operation, request, request_id, on_task);
            let coroutine = (self.caller.bind(py)).call_method1("call", arguments)?;
            pyo3_async_runtimes::into_future_with_locals(task_locals, coroutine)
        });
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

fn interpreter_gone<R: WireReason>(operation: &str) -> StreamError<R> {
    StreamError::store_unavailable(format!(
        "The Python interpreter is shutting down, so the Store can't take the {operation} call"
    ))
}

// Only Store refusals retain their reason. Other exceptions can be retried.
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
    STREAM_ERROR.import(py, "temporalio.exceptions", "StreamError")
}

impl StreamStore for PythonStore {
    fn create_stream(
        &self,
        request: CreateStreamRequest,
        request_id: String,
    ) -> BoxFuture<'_, Result<CreateStreamResponse, CreateError>> {
        Box::pin(self.call("CreateStream", request, Some(request_id)))
    }

    fn append_records(
        &self,
        request: AppendRecordsRequest,
        request_id: String,
    ) -> BoxFuture<'_, Result<AppendRecordsResponse, AppendError>> {
        Box::pin(self.call("AppendRecords", request, Some(request_id)))
    }

    fn read_records(
        &self,
        request: ReadRecordsRequest,
    ) -> BoxFuture<'_, Result<ReadRecordsResponse, ReadError>> {
        Box::pin(self.call("ReadRecords", request, None))
    }

    fn describe_stream(
        &self,
        request: DescribeStreamRequest,
    ) -> BoxFuture<'_, Result<DescribeStreamResponse, DescribeError>> {
        Box::pin(self.call("DescribeStream", request, None))
    }
}

fn store_limits(
    (max_record_bytes, max_batch_bytes, max_batch_records): (usize, usize, usize),
) -> PyResult<StoreLimits> {
    StoreLimits::default()
        .with_max_record_bytes(max_record_bytes)
        .and_then(|limits| limits.with_max_batch_bytes(max_batch_bytes))
        .and_then(|limits| limits.with_max_batch_records(max_batch_records))
        .map_err(|err| PyValueError::new_err(err.message))
}

#[derive(FromPyObject)]
pub(crate) struct WorkerStreams {
    limits: Option<(usize, usize, usize)>,
    stores: Vec<(String, Py<PyAny>)>,
    read_time_millis: Option<u64>,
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
        let mut runtimes = StreamRuntimes::new(runtimes);
        if let Some(millis) = self.read_time_millis {
            runtimes.settings.read_time = Some(Duration::from_millis(millis));
        }
        Ok(runtimes)
    }
}
