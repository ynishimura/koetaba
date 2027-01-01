//! Deliver completions via a Unix reader or a portable Python callback.
#[cfg(unix)]
mod inbox;
#[cfg(unix)]
use inbox::Inbox;
mod volume;
use koetaba::metrics::{BOUNDS_US, BatchTiming, Telemetry, TelemetryMode};
use koetaba::{Batching, Stream, SubmitError, Worker, WorkerConfig};
use pyo3::{
    create_exception,
    exceptions::{PyRuntimeError, PyValueError},
    prelude::*,
};
use std::{
    path::PathBuf,
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering::Relaxed},
    },
    time::Duration,
};

create_exception!(
    koetaba,
    QueueFull,
    PyRuntimeError,
    "Too many windows are waiting. The rejected window was not processed."
);
create_exception!(
    koetaba,
    PoolClosed,
    PyRuntimeError,
    "The pool closed before the window was scored."
);

#[pyclass]
struct NativeStream(Stream);

#[pymethods]
impl NativeStream {
    fn submit(&self, token: u64, pcm: &[u8]) -> PyResult<()> {
        self.0.submit(token, pcm).map_err(rejected)
    }

    /// Keeps the GIL. Releasing it costs more than it gives for some 10 us.
    fn score(&self, pcm: &[u8]) -> PyResult<f32> {
        self.0.score(pcm).map_err(rejected)
    }
}

fn rejected(error: SubmitError) -> PyErr {
    match error {
        SubmitError::QueueFull => QueueFull::new_err(error.to_string()),
        // Python checks for a closed pool before it submits.
        SubmitError::Closed => PoolClosed::new_err("the inference worker stopped"),
        _ => PyValueError::new_err(error.to_string()),
    }
}

/// Pipecat's volume of the latest 400 ms of one call.
#[pyclass]
struct Volume(volume::Volume);

#[pymethods]
impl Volume {
    #[new]
    fn new(sample_rate: u32) -> Self {
        Self(volume::Volume::new(sample_rate))
    }

    fn update(&mut self, pcm: &[u8]) -> f64 {
        self.0.update(pcm)
    }
}

#[pyclass]
struct Timing(Box<BatchTiming>);

type Samples = (Vec<f64>, f64, f64);
type Buckets = (Vec<f64>, Vec<(Vec<u64>, f64, Option<(f64, f64)>)>);

#[cfg(unix)]
type Completion = (Vec<u64>, Vec<f32>, Option<String>, Option<Timing>);

#[pyclass]
struct NativePool {
    worker: Option<Worker>,
    notification_failed: Arc<AtomicBool>,
    final_queue_full: usize,
    batching: Batching,
    telemetry: Option<Telemetry>,
    #[cfg(unix)]
    inbox: Option<Arc<Inbox>>,
}

#[pymethods]
impl NativePool {
    #[new]
    fn new(
        py: Python<'_>,
        config: (Option<PathBuf>, PathBuf, u32, usize, u64, Option<u64>),
        callback: Option<Py<PyAny>>,
        telemetry: bool,
    ) -> PyResult<Self> {
        #[cfg(unix)]
        let inbox = if callback.is_none() {
            Some(Arc::new(Inbox::new()?))
        } else {
            None
        };
        #[cfg(unix)]
        let sender = inbox.clone();
        #[cfg(not(unix))]
        if callback.is_none() {
            return Err(PyValueError::new_err(
                "a callback is required on this platform",
            ));
        }
        let (runtime, model, sample_rate, limit, wait_us, budget_us) = config;
        let mut config = match runtime {
            Some(runtime) => WorkerConfig::new(runtime, model),
            None => WorkerConfig::native(model),
        };
        if telemetry {
            config.telemetry = TelemetryMode::Deferred;
        }
        config.sample_rate = sample_rate;
        config.max_batch_size = limit;
        config.max_wait = Duration::from_micros(wait_us);
        config.latency_budget = budget_us.map(Duration::from_micros);
        let notification_failed = Arc::new(AtomicBool::new(false));
        let failed = Arc::clone(&notification_failed);
        let worker = py
            .detach(move || {
                Worker::new(config, move |batch| {
                    let (scores, err) = match batch.scores {
                        Ok(s) => (s, None),
                        Err(e) => (Vec::new(), Some(e.to_string())),
                    };
                    let completion = (batch.tokens, scores, err, batch.timing.map(Timing));
                    if let Some(callback) = &callback {
                        // A lost notification cannot be retried safely. Let the loop's
                        // watchdog interrupt waiters even if inference is still healthy.
                        if failed.load(Relaxed) {
                            return;
                        }
                        let attached = Python::try_attach(|py| {
                            if let Err(error) = callback.call1(py, completion) {
                                failed.store(true, Relaxed);
                                error.write_unraisable(py, None);
                            }
                        });
                        if attached.is_none() {
                            failed.store(true, Relaxed);
                        }
                    } else {
                        #[cfg(unix)]
                        sender.as_ref().unwrap().push(completion);
                    }
                })
            })
            .map_err(|e| PyValueError::new_err(e.to_string()))?;
        Ok(Self {
            telemetry: worker.telemetry(),
            batching: worker.stats().batching,
            worker: Some(worker),
            notification_failed,
            final_queue_full: 0,
            #[cfg(unix)]
            inbox,
        })
    }

    #[cfg(unix)]
    fn fileno(&self) -> PyResult<i32> {
        Ok(self
            .inbox
            .as_ref()
            .ok_or_else(|| PyRuntimeError::new_err("no reader"))?
            .fileno())
    }

    #[cfg(unix)]
    fn drain(&self) -> PyResult<Vec<Completion>> {
        Ok(self
            .inbox
            .as_ref()
            .ok_or_else(|| PyRuntimeError::new_err("no reader"))?
            .drain()?)
    }

    fn open(&self) -> PyResult<NativeStream> {
        Ok(NativeStream(
            self.worker
                .as_ref()
                .ok_or_else(|| PoolClosed::new_err("pool closed"))?
                .open(),
        ))
    }

    fn active_streams(&self) -> usize {
        self.worker.as_ref().map_or(0, Worker::active_streams)
    }

    fn histograms(&self) -> Option<Buckets> {
        self.telemetry.as_ref().map(|metrics| {
            (
                BOUNDS_US.iter().map(|&us| us as f64 / 1e6).collect(),
                metrics
                    .distributions()
                    .iter()
                    .map(|d| (d.histogram.counts.to_vec(), d.histogram.sum, d.range))
                    .collect(),
            )
        })
    }

    fn delivered(&self, timing: &Timing, samples: bool) -> Option<Samples> {
        let t = &timing.0;
        let delivery = t.finished.elapsed();
        self.telemetry.as_ref()?.delivered(delivery, t.queue.len());
        samples.then(|| {
            (
                t.queue.iter().map(Duration::as_secs_f64).collect(),
                t.inference.as_secs_f64(),
                delivery.as_secs_f64(),
            )
        })
    }

    fn notification_failed(&self) -> bool {
        self.notification_failed.load(Relaxed)
    }

    fn stats(&self) -> (usize, usize, bool, f64) {
        if let Some(worker) = &self.worker {
            let stats = worker.stats();
            (
                stats.queued,
                stats.queue_full,
                stats.running,
                stats.inference_elapsed.as_secs_f64(),
            )
        } else {
            (0, self.final_queue_full, false, 0.)
        }
    }

    /// Target size, wait in microseconds and reason of the latest batch.
    fn batching(&self) -> (usize, u64, u8) {
        let worker = self.worker.as_ref();
        let b = worker.map_or(self.batching, |worker| worker.stats().batching);
        (b.target, b.wait.as_micros() as u64, b.reason as u8)
    }

    fn close(&mut self, py: Python<'_>, limit_s: u64) -> PyResult<()> {
        if let Some(worker) = self.worker.take() {
            let stats = worker.stats();
            self.final_queue_full = stats.queue_full;
            self.batching = stats.batching;
            #[cfg(unix)]
            self.inbox.take();
            py.detach(move || worker.close_timeout(Duration::from_secs(limit_s)))
                .map_err(|e| PyRuntimeError::new_err(e.to_string()))?;
        }
        Ok(())
    }
}

#[pymodule]
fn _native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("__version__", env!("CARGO_PKG_VERSION"))?;
    m.add("QueueFull", m.py().get_type::<QueueFull>())?;
    m.add("PoolClosed", m.py().get_type::<PoolClosed>())?;
    m.add_class::<NativePool>()?;
    m.add_class::<NativeStream>()?;
    m.add_class::<Volume>()
}
