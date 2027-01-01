use futures::{
    future::{ready, BoxFuture},
    stream::{self, BoxStream},
    StreamExt, TryFutureExt,
};
use prost::Message;
use pyo3::exceptions::asyncio::CancelledError;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::sync::PyOnceLock;
use pyo3::types::{PyBytes, PyType};
use std::{
    collections::HashMap,
    future::Future,
    iter,
    sync::{Arc, Mutex, MutexGuard, OnceLock, PoisonError},
    time::Duration,
};
use temporalio_sdk_core::{StreamRuntimes, StreamRuntimesError, StreamSettings};
use temporalio_streams::proto::{
    AppendRecordsRequest, AppendRecordsResponse, CreateStreamRequest, CreateStreamResponse,
    DescribeStreamRequest, DescribeStreamResponse, DueWatch, DueWatchesRequest, ReadRecordsRequest,
    ReadRecordsResponse, RemoveWatchesRequest, RemoveWatchesResponse,
};
use temporalio_streams::record::StoreLimits;
use temporalio_streams::{
    AnyError, AppendError, CreateError, DescribeError, DescribeReason, ReadError, StreamError,
    StreamRuntime, StreamStore, WatchError, WireReason,
};
use tokio::{runtime::Handle, sync::mpsc};

use crate::runtime;

/// Number of watches the channel can buffer. With 99 buffered and one waiting in `send`,
/// the bridge is at most 100 watches ahead of Core for each `due_watches` iterator.
const WATCHES_AHEAD: usize = 99;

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

// Guard that cancels the Python task of a Store call when Core drops the Rust future or stream of
// the call. Otherwise the Store could keep working after Core stops waiting.
struct CallGuard {
    state: Arc<Mutex<CallState>>,
    task_locals: pyo3_async_runtimes::TaskLocals,
}

impl CallGuard {
    // Takes the GIL token, because this drops the Python task.
    fn done(&self, _py: Python<'_>) {
        let _task = std::mem::replace(&mut *lock(&self.state), CallState::Done);
    }
}

impl Drop for CallGuard {
    fn drop(&mut self) {
        let state = std::mem::replace(&mut *lock(&self.state), CallState::Dropped);
        if let CallState::Running(task) = state {
            // Schedule cancellation on the event loop because this thread may not own the task.
            let _ = Python::try_attach(|py| {
                let cancel = task.getattr(py, "cancel")?;
                let event_loop = self.task_locals.event_loop(py);
                event_loop.call_method1("call_soon_threadsafe", (cancel,))?;
                PyResult::Ok(())
            });
        }
    }
}

struct StartedCall {
    guard: CallGuard,
    answer: BoxFuture<'static, PyResult<Py<PyAny>>>,
}

impl PythonStore {
    // Schedules the coroutine that `call` returns on the event loop of the Worker.
    fn start(
        &self,
        operation: &str,
        call: impl for<'py> FnOnce(&Bound<'py, PyAny>, OnTask) -> PyResult<Bound<'py, PyAny>>,
    ) -> Result<StartedCall, AnyError> {
        let Some(task_locals) = self.event_loop_task_locals.get() else {
            return Err(AnyError::store_unavailable(
                "The Worker hasn't set the event loop of its Stream Stores yet",
            ));
        };
        let state = Arc::new(Mutex::new(CallState::Pending));
        let on_task = OnTask {
            state: state.clone(),
        };
        let guard = CallGuard {
            state,
            task_locals: task_locals.clone(),
        };
        let called = Python::try_attach(|py| {
            let coroutine = call(self.caller.bind(py), on_task)?;
            pyo3_async_runtimes::into_future_with_locals(task_locals, coroutine)
        });
        let answer: BoxFuture<'static, _> = match called {
            Some(Ok(answer)) => Box::pin(answer),
            Some(Err(err)) => Box::pin(ready(Err(err))),
            None => return Err(interpreter_gone(operation)),
        };
        Ok(StartedCall { guard, answer })
    }

    // Schedule before the first poll to preserve the call order required by the Store.
    fn call<Request, Response, R>(
        &self,
        method: &'static str,
        operation: &'static str,
        request: &Request,
        request_id: Option<&str>,
    ) -> impl Future<Output = Result<Response, StreamError<R>>> + Send + 'static
    where
        Request: Message,
        Response: Message + Default,
        R: WireReason,
    {
        let started = self.start(operation, |caller, on_task| {
            let request = PyBytes::new(caller.py(), &request.encode_to_vec());
            match request_id {
                Some(request_id) => caller.call_method1(method, (request, request_id, on_task)),
                None => caller.call_method1(method, (request, on_task)),
            }
        });
        async move {
            let StartedCall { guard, answer } = started?;
            let answer = answer.await;
            let done = Python::try_attach(|py| {
                guard.done(py);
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
            done.unwrap_or_else(|| Err(interpreter_gone(operation).into()))
        }
    }
}

/// Python callback that forwards a due watch to Core. The returned awaitable waits
/// for space in the channel.
#[pyclass]
struct WatchSender {
    watches: mpsc::Sender<DueWatch>,
    runtime: Handle,
}

#[pymethods]
impl WatchSender {
    fn __call__<'py>(&self, watch: &Bound<'py, PyBytes>) -> PyResult<Bound<'py, PyAny>> {
        let py = watch.py();
        let watch = DueWatch::decode(watch.as_bytes())
            .map_err(|err| PyValueError::new_err(format!("Invalid proto: {err}")))?;
        let watches = self.watches.clone();
        runtime::future_into_py(&self.runtime, py, async move {
            let sent = watches.send(watch).await;
            sent.map_err(|_| CancelledError::new_err(()))
        })
    }
}

struct DueWatches {
    // Fields drop in this order. The guard in `call` comes first, so it schedules the cancel of the
    // Python task before the channel closes and fails a pending `send`.
    call: StartedCall,
    watches: mpsc::Receiver<DueWatch>,
}

impl DueWatches {
    // Returns the next watch. After the Python task has ended, returns the watches that are left in
    // the channel, and then the error of the task if it has one.
    async fn next(mut self) -> (Vec<Result<DueWatch, WatchError>>, Option<Self>) {
        let answer = tokio::select! {
            biased;
            Some(watch) = self.watches.recv() => return (vec![Ok(watch)], Some(self)),
            answer = &mut self.call.answer => answer,
        };
        // The Python task can end between the two polls, after its last `send`. Don't wait for the
        // channel to close, because the traceback of an exception can keep the `WatchSender` alive.
        let watches = iter::from_fn(|| self.watches.try_recv().ok());
        let mut last: Vec<_> = watches.map(Ok).collect();
        let ended = Python::try_attach(|py| {
            self.call.guard.done(py);
            answer.err().map(|err| watch_error(store_error(py, err)))
        });
        let error = ended.unwrap_or_else(|| Some(interpreter_gone("DueWatches")));
        last.extend(error.map(Err));
        (last, None)
    }
}

fn interpreter_gone(operation: &str) -> AnyError {
    AnyError::store_unavailable(format!(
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

// The watch calls have no reasons of their own, and `from_wire` needs the reason type of an
// operation. So their errors are decoded as a `DescribeError`, and only the reasons that any call
// can return are accepted.
fn watch_error(err: DescribeError) -> WatchError {
    match err.reason {
        DescribeReason::Other(reason) => StreamError::new(reason, err.message),
        _ => StreamError::store_corrupt(format!(
            "The Store returned the reason `{}`, which a watch call can't return, with the \
             message `{}`",
            err.token(),
            err.message
        )),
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

    fn due_watches(
        &self,
        request: &DueWatchesRequest,
    ) -> BoxStream<'static, Result<DueWatch, WatchError>> {
        let (sender, watches) = mpsc::channel(WATCHES_AHEAD);
        let send = WatchSender {
            watches: sender,
            // Core calls the Store from its Tokio runtime.
            runtime: Handle::current(),
        };
        let started = self.start("DueWatches", |caller, on_task| {
            let request = PyBytes::new(caller.py(), &request.encode_to_vec());
            caller.call_method1("due_watches", (request, send, on_task))
        });
        let call = match started {
            Ok(call) => call,
            Err(err) => return stream::once(ready(Err(err))).boxed(),
        };
        let due = Some(DueWatches { call, watches });
        let watches = stream::unfold(due, |due| async move {
            let (watches, due) = due?.next().await;
            Some((stream::iter(watches), due))
        });
        watches.flatten().boxed()
    }

    fn remove_watches<'a>(
        &'a self,
        request: &'a RemoveWatchesRequest,
    ) -> BoxFuture<'a, Result<RemoveWatchesResponse, WatchError>> {
        let removed = self.call("remove_watches", "RemoveWatches", request, None);
        Box::pin(removed.map_err(watch_error))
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
