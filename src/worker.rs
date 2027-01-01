//! One bounded FIFO and inference thread shared by independent Silero streams.
use crate::{
    BatchReason, Batching, Error, MAX_BATCH, SubmitError,
    adaptive::Adaptive,
    metrics::{BatchTiming, Telemetry, TelemetryMode},
    native::Native,
    silero::{Rate, Silero, State},
};
use std::{
    fmt,
    path::PathBuf,
    sync::{
        Arc, Mutex, Weak,
        atomic::{AtomicUsize, Ordering::Relaxed},
        mpsc::{self, Receiver, SyncSender, TrySendError},
    },
    thread::{self, JoinHandle},
    time::{Duration, Instant},
};

/// A longer wait would meet the next window of the same streams.
const MAX_BUDGET: Duration = Duration::from_millis(32);

/// What computes the scores. Both read the same model file.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
#[non_exhaustive]
pub enum Backend {
    /// The ONNX Runtime library in [`WorkerConfig::runtime`].
    #[default]
    OnnxRuntime,
    /// Koetaba's own code, without a library. Experimental.
    Native,
}

/// Settings for a [`Worker`]. Change the defaults through the public fields.
///
/// ```
/// # use koetaba::WorkerConfig;
/// let mut config = WorkerConfig::new("libonnxruntime.so", "silero_vad.onnx");
/// config.max_wait = std::time::Duration::from_millis(1);
/// ```
#[derive(Clone, Debug)]
#[non_exhaustive]
pub struct WorkerConfig {
    /// What computes the scores. Defaults to ONNX Runtime.
    pub backend: Backend,
    /// Trusted native ONNX Runtime library. It runs inside this process.
    /// The native backend ignores it.
    pub runtime: PathBuf,
    /// Trusted Silero ONNX model.
    pub model: PathBuf,
    /// Sample rate of every stream, 16000 (the default) or 8000. A worker
    /// has one rate, so open another worker for calls at the other one.
    pub sample_rate: u32,
    /// Most streams in one inference, from 1 to [`MAX_BATCH`] (the default).
    pub max_batch_size: usize,
    /// How long the oldest queued window may wait for other streams.
    /// Zero, the default, batches only windows that are already queued.
    pub max_wait: Duration,
    /// Let the worker choose how long to wait. `None`, the default, keeps
    /// `max_batch_size` and `max_wait` as they are.
    ///
    /// With a budget, the oldest window waits only while the recent load makes
    /// another window likely, and only as long as its wait and the usual
    /// inference time together stay within the budget. The budget covers the
    /// time from [`Stream::submit`] to the end of the inference. It is not a
    /// deadline: a backlog or a slow inference can still take longer. Use up
    /// to 32 ms, the length of one window, and leave `max_wait` at zero.
    pub latency_budget: Option<Duration>,
    /// Enable aggregate per-window timing and native metrics. Defaults to off.
    pub telemetry: TelemetryMode,
}

impl WorkerConfig {
    /// Use the default batching settings with this runtime and model.
    pub fn new(runtime: impl Into<PathBuf>, model: impl Into<PathBuf>) -> Self {
        Self {
            backend: Backend::OnnxRuntime,
            runtime: runtime.into(),
            model: model.into(),
            sample_rate: 16000,
            max_batch_size: MAX_BATCH,
            max_wait: Duration::ZERO,
            latency_budget: None,
            telemetry: TelemetryMode::Off,
        }
    }

    /// Like [`new`](Self::new), but without ONNX Runtime. Experimental.
    /// Scores differ slightly from those of ONNX Runtime.
    pub fn native(model: impl Into<PathBuf>) -> Self {
        Self {
            backend: Backend::Native,
            ..Self::new("", model)
        }
    }
}

/// A nonblocking snapshot of one worker. Counters are per window.
/// The fields can change independently during concurrent submissions.
#[derive(Clone, Copy, Debug)]
#[non_exhaustive]
pub struct WorkerStats {
    /// Windows waiting to enter inference, including batch assembly.
    /// A concurrent submission may be counted until it is rejected.
    pub queued: usize,
    /// Submissions rejected because the channel was full, since startup.
    pub queue_full: usize,
    /// Windows in failed inference batches, since startup.
    pub inference_errors: usize,
    /// Whether the worker thread is still alive.
    pub running: bool,
    /// How long the current inference has been running, or zero between
    /// batches. A batch normally takes milliseconds. Several seconds mean
    /// that the model or the runtime is stuck.
    pub inference_elapsed: Duration,
    /// Size and wait of the latest batch, or the settings before the first one.
    pub batching: Batching,
}

#[derive(Debug, Default)]
struct Progress {
    inference_started: Option<Instant>,
    batching: Batching,
}

#[derive(Debug, Default)]
pub(crate) struct Counters {
    pub(crate) queued: AtomicUsize,
    pub(crate) queue_full: AtomicUsize,
    pub(crate) inference_errors: AtomicUsize,
    pub(crate) streams: AtomicUsize,
    progress: Mutex<Progress>,
}

impl Counters {
    pub(crate) fn batching(&self) -> Batching {
        self.progress.lock().unwrap().batching
    }
}

#[derive(Debug)]
struct Queue {
    tx: SyncSender<Job>,
    window_bytes: usize,
    counters: Arc<Counters>,
    telemetry: Option<Telemetry>,
}

/// Completion tokens and scores use the same row order.
#[derive(Debug)]
#[non_exhaustive]
pub struct BatchResult {
    /// Submission tokens in FIFO order. The same token can appear more than
    /// once if the caller reuses it while a window is still in flight.
    pub tokens: Vec<u64>,
    /// One voice probability per token, or an inference error for the entire batch.
    pub scores: Result<Vec<f32>, Error>,
    /// Timings for deferred instrumentation only. No PCM or state is retained.
    pub timing: Option<Box<BatchTiming>>,
}

pub(crate) struct Job {
    pub state: Arc<Mutex<State>>,
    pub pcm: Box<[u8]>,
    token: u64,
    arrival: Instant,
}

/// A stream owns a unique history. Dropping it cannot reassign pending work
/// to another call, even when the application reuses its external call ID.
pub struct Stream {
    sender: Weak<Queue>,
    state: Arc<Mutex<State>>,
    native: Option<Arc<Native>>,
}

// Keep call audio and model state out of application logs.
impl fmt::Debug for Stream {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("Stream").finish_non_exhaustive()
    }
}

impl Drop for Stream {
    fn drop(&mut self) {
        if let Some(sender) = self.sender.upgrade() {
            sender.counters.streams.fetch_sub(1, Relaxed);
        }
    }
}

impl Stream {
    /// Queue 32 ms of mono PCM16LE at the worker's rate without blocking the caller.
    ///
    /// # Errors
    ///
    /// A closed worker, a window other than 1024 bytes (512 at 8 kHz) or a
    /// full queue rejects the submission. A rejected token produces no completion.
    /// Retry a full queue in order, before submitting the next window.
    pub fn submit(&self, token: u64, pcm: &[u8]) -> Result<(), SubmitError> {
        let sender = self.sender.upgrade().ok_or(SubmitError::Closed)?;
        if pcm.len() != sender.window_bytes {
            return Err(SubmitError::WindowSize);
        }
        let job = Job {
            state: self.state.clone(),
            pcm: pcm.into(),
            token,
            arrival: Instant::now(),
        };
        // The worker can pick up a job before try_send returns.
        let counters = &sender.counters;
        counters.queued.fetch_add(1, Relaxed);
        sender
            .tx
            .try_send(job)
            .inspect(|_| {
                if let Some(t) = &sender.telemetry {
                    t.accept();
                }
            })
            .map_err(|e| {
                counters.queued.fetch_sub(1, Relaxed);
                match e {
                    TrySendError::Full(_) => {
                        counters.queue_full.fetch_add(1, Relaxed);
                        SubmitError::QueueFull
                    }
                    TrySendError::Disconnected(_) => SubmitError::Closed,
                }
            })
    }

    /// Score 32 ms on the calling thread, without the queue.
    ///
    /// The native backend needs less time for a window than it takes to hand it
    /// to the worker thread and back. Any number of threads can score different
    /// streams at the same time. This does not wait for windows of this stream
    /// that are still in the queue.
    ///
    /// # Errors
    ///
    /// Like [`submit`](Self::submit), and [`SubmitError::Unsupported`] with ONNX
    /// Runtime, which has one session on the worker thread.
    pub fn score(&self, pcm: &[u8]) -> Result<f32, SubmitError> {
        let sender = self.sender.upgrade().ok_or(SubmitError::Closed)?;
        let native = self.native.as_ref().ok_or(SubmitError::Unsupported)?;
        if pcm.len() != sender.window_bytes {
            return Err(SubmitError::WindowSize);
        }
        let mut state = self.state.lock().unwrap();
        let Some(telemetry) = &sender.telemetry else {
            return Ok(native.score(&mut state, pcm));
        };
        telemetry.accept();
        let start = Instant::now();
        let score = native.score(&mut state, pcm);
        let finished = Instant::now();
        telemetry.inferred(&BatchTiming {
            queue: vec![Duration::ZERO],
            inference: finished.duration_since(start),
            finished,
        });
        telemetry.delivered(Duration::ZERO, 1);
        Ok(score)
    }
}

type Infer = dyn FnMut(&[Job]) -> Result<Vec<f32>, Error> + Send;

/// Runs a single CPU session. Completion callbacks run on the worker thread.
pub struct Worker {
    sender: Arc<Queue>,
    thread: JoinHandle<()>,
    native: Option<Arc<Native>>,
}

impl fmt::Debug for Worker {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("Worker")
            .field("sender", &self.sender)
            .field("thread", &self.thread)
            .finish_non_exhaustive()
    }
}

impl Worker {
    /// Load the Silero model using the process-wide ONNX Runtime library.
    /// All workers must use the same runtime path, even after the first closes.
    /// `complete` runs on the worker thread and must return promptly.
    ///
    /// # Errors
    ///
    /// Fails for a batch size outside `1..=MAX_BATCH`, a latency budget that is
    /// zero, longer than 32 ms or combined with `max_wait`, a runtime or model
    /// that does not load, a model without the sample rate, or a runtime that
    /// differs from the first one.
    pub fn new(
        config: WorkerConfig,
        complete: impl FnMut(BatchResult) + Send + 'static,
    ) -> Result<Self, Error> {
        if !(1..=MAX_BATCH).contains(&config.max_batch_size) {
            return Err(Error::new(format!("batch size must be 1..={MAX_BATCH}")));
        }
        if let Some(budget) = config.latency_budget {
            if budget.is_zero() || budget > MAX_BUDGET {
                return Err(Error::new("latency budget must be up to 32 ms"));
            }
            if !config.max_wait.is_zero() {
                return Err(Error::new("set either a latency budget or a maximum wait"));
            }
        }
        let rate = Rate::new(config.sample_rate)
            .ok_or_else(|| Error::new("sample rate must be 8000 or 16000"))?;
        let window_bytes = rate.window * 2;
        let mut native = None;
        let infer: Box<Infer> = match config.backend {
            Backend::OnnxRuntime => {
                let silero = Silero::load(&config.runtime, &config.model, rate);
                let mut silero = silero.map_err(Error::new)?;
                Box::new(move |batch| silero.predict(batch).map_err(Error::new))
            }
            Backend::Native => {
                let engine = Arc::new(Native::load(&config.model, rate).map_err(Error::new)?);
                native = Some(engine.clone());
                Box::new(move |batch| Ok(engine.predict(batch)))
            }
        };
        let worker = Self::start_with_metrics(
            window_bytes,
            config.telemetry,
            config.max_batch_size,
            config.max_wait,
            config.latency_budget,
            infer,
            complete,
        )?;
        Ok(Self { native, ..worker })
    }

    #[cfg(test)]
    fn start(
        limit: usize,
        wait: Duration,
        infer: impl FnMut(&[Job]) -> Result<Vec<f32>, Error> + Send + 'static,
        complete: impl FnMut(BatchResult) + Send + 'static,
    ) -> Result<Self, Error> {
        Self::start_with_metrics(1024, TelemetryMode::Off, limit, wait, None, infer, complete)
    }

    fn start_with_metrics(
        window_bytes: usize,
        mode: TelemetryMode,
        limit: usize,
        wait: Duration,
        budget: Option<Duration>,
        mut infer: impl FnMut(&[Job]) -> Result<Vec<f32>, Error> + Send + 'static,
        mut complete: impl FnMut(BatchResult) + Send + 'static,
    ) -> Result<Self, Error> {
        let (tx, rx) = mpsc::sync_channel(256);
        let fixed = Batching {
            target: limit,
            wait,
            reason: BatchReason::Fixed,
        };
        let counters = Arc::new(Counters::default());
        counters.progress.lock().unwrap().batching = fixed;
        let telemetry = (mode != TelemetryMode::Off).then(|| Telemetry::new(counters.clone()));
        let sender = Arc::new(Queue {
            telemetry: telemetry.clone(),
            tx,
            window_bytes,
            counters: counters.clone(),
        });
        let thread = thread::Builder::new()
            .name("koetaba-vad".into())
            .spawn(move || {
                // Keep a final, readable snapshot on both shutdown and unwind.
                struct Running(Option<Telemetry>);
                impl Drop for Running {
                    fn drop(&mut self) {
                        if let Some(t) = &self.0 {
                            t.stop();
                        }
                    }
                }
                let running = Running(telemetry);
                let mut adaptive = budget.map(Adaptive::new);
                let mut pending = None;
                let mut batch = Vec::with_capacity(limit);
                while let Some(first) = pending.take().or_else(|| rx.recv().ok()) {
                    let batching = adaptive.as_mut().map_or(fixed, |adaptive| {
                        let streams = counters.streams.load(Relaxed);
                        adaptive.plan(first.arrival, Instant::now(), limit.min(streams))
                    });
                    batch.push(first);
                    pending = fill_batch(&rx, &mut batch, limit, batching);
                    counters.queued.fetch_sub(batch.len(), Relaxed);
                    let start = Instant::now();
                    *counters.progress.lock().unwrap() = Progress {
                        inference_started: Some(start),
                        batching,
                    };
                    let scores = infer(&batch);
                    let finished = (running.0.is_some() || adaptive.is_some()).then(Instant::now);
                    counters.progress.lock().unwrap().inference_started = None;
                    if let (Some(adaptive), Some(finished)) = (&mut adaptive, finished) {
                        for job in &batch {
                            adaptive.arrived(job.arrival);
                        }
                        adaptive.inferred(finished.duration_since(start));
                    }
                    let finished = finished.filter(|_| running.0.is_some());
                    let timing = finished.map(|finished| {
                        let timing = BatchTiming {
                            queue: batch
                                .iter()
                                .map(|job| start.duration_since(job.arrival))
                                .collect(),
                            inference: finished.duration_since(start),
                            finished,
                        };
                        running.0.as_ref().unwrap().inferred(&timing);
                        timing
                    });
                    if scores.is_err() {
                        counters.inference_errors.fetch_add(batch.len(), Relaxed);
                    }
                    let tokens: Vec<_> = batch.drain(..).map(|job| job.token).collect();
                    let count = tokens.len();
                    let finish = timing.as_ref().map(|t| t.finished);
                    complete(BatchResult {
                        tokens,
                        scores,
                        timing: if mode == TelemetryMode::Deferred {
                            timing.map(Box::new)
                        } else {
                            None
                        },
                    });
                    if mode == TelemetryMode::Callback {
                        running
                            .0
                            .as_ref()
                            .unwrap()
                            .delivered(finish.unwrap().elapsed(), count);
                    }
                }
            })
            .map_err(Error::new)?;
        Ok(Self {
            sender,
            thread,
            native: None,
        })
    }

    /// Inspect this worker without waiting for a completion.
    pub fn stats(&self) -> WorkerStats {
        let counters = &self.sender.counters;
        let running = !self.thread.is_finished();
        let (started, batching) = {
            let progress = counters.progress.lock().unwrap();
            (progress.inference_started, progress.batching)
        };
        WorkerStats {
            // A panic drops the receiver and its queued jobs without inference.
            queued: if running {
                counters.queued.load(Relaxed)
            } else {
                0
            },
            queue_full: counters.queue_full.load(Relaxed),
            inference_errors: counters.inference_errors.load(Relaxed),
            running,
            inference_elapsed: match started {
                Some(started) if running => started.elapsed(),
                _ => Duration::ZERO,
            },
            batching,
        }
    }

    /// Get a metrics handle without extending the worker's lifetime.
    pub fn telemetry(&self) -> Option<Telemetry> {
        self.sender.telemetry.clone()
    }

    /// Number of live stream handles. Queued jobs do not keep handles alive.
    pub fn active_streams(&self) -> usize {
        self.sender.counters.streams.load(Relaxed)
    }

    /// Start with zero context and recurrent state.
    pub fn open(&self) -> Stream {
        self.sender.counters.streams.fetch_add(1, Relaxed);
        Stream {
            sender: Arc::downgrade(&self.sender),
            state: Arc::new(Mutex::new(State::default())),
            native: self.native.clone(),
        }
    }

    /// Drain accepted work and join the worker. Existing streams stop accepting work.
    pub fn close(self) -> Result<(), Error> {
        drop(self.sender);
        join(self.thread)
    }

    /// Like [`close`](Self::close), but return an error if the worker has not
    /// finished within `limit`. A thread cannot be stopped from outside, so a
    /// stuck one stays in the process and keeps its model loaded.
    pub fn close_timeout(self, limit: Duration) -> Result<(), Error> {
        let start = Instant::now();
        drop(self.sender);
        while !self.thread.is_finished() {
            if start.elapsed() >= limit {
                return Err(Error::new("inference worker did not stop in time"));
            }
            thread::sleep(Duration::from_millis(1));
        }
        join(self.thread)
    }
}

fn join(thread: JoinHandle<()>) -> Result<(), Error> {
    thread
        .join()
        .map_err(|_| Error::new("inference worker panicked"))
}

/// The queue and its clock. Tests replace both.
trait Inbox {
    fn ready(&self) -> Option<Job>;
    /// Wait for a job until `wait` has passed since `start`.
    fn within(&self, start: Instant, wait: Duration) -> Option<Job>;
}

impl Inbox for Receiver<Job> {
    fn ready(&self) -> Option<Job> {
        self.try_recv().ok()
    }

    fn within(&self, start: Instant, wait: Duration) -> Option<Job> {
        self.recv_timeout(wait.checked_sub(start.elapsed())?).ok()
    }
}

// Once a stream repeats, hold that window for the next batch. Later
// windows must observe the model state written by the current inference.
fn fill_batch(
    inbox: &impl Inbox,
    batch: &mut Vec<Job>,
    limit: usize,
    batching: Batching,
) -> Option<Job> {
    while batch.len() < limit {
        let next = inbox.ready().or_else(|| {
            (batch.len() < batching.target)
                .then(|| inbox.within(batch[0].arrival, batching.wait))?
        })?;
        if batch.iter().any(|job| Arc::ptr_eq(&job.state, &next.state)) {
            return Some(next);
        }
        batch.push(next);
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::mpsc::channel;

    #[test]
    fn observed_worker_tracks_streams_errors_and_final_delivery() {
        let worker = Worker::start_with_metrics(
            1024,
            TelemetryMode::Callback,
            2,
            Duration::from_secs(1),
            None,
            |_| Err(Error::new("model failure")),
            |batch| assert!(batch.timing.is_none()),
        )
        .unwrap();
        let m = worker.telemetry().unwrap();
        let a = worker.open();
        let b = worker.open();
        assert_eq!(worker.active_streams(), 2);
        a.submit(1, &[0; 1024]).unwrap();
        b.submit(2, &[0; 1024]).unwrap();
        drop(b);
        assert_eq!(worker.active_streams(), 1);
        worker.close().unwrap();
        assert_eq!(a.submit(3, &[0; 1024]), Err(SubmitError::Closed));
        let p = m.prometheus("test").unwrap();
        for field in [
            "accepted_windows_total",
            "windows_total",
            "inference_error_windows_total",
            "queue_seconds_count",
            "inference_seconds_count",
            "delivery_seconds_count",
        ] {
            assert!(
                p.contains(&format!("{field}{{pool=\"test\"}} 2\n")),
                "{field}"
            );
        }
        assert!(p.contains("active_streams{pool=\"test\"} 0\n"));
        assert!(p.contains("aborted_windows_total{pool=\"test\"} 0\n"));
    }

    #[test]
    fn state_follows_each_stream_across_batch_changes() {
        let (tx, rx) = channel();
        let pool = Worker::start(
            8,
            Duration::from_secs(5),
            |batch| {
                Ok(batch
                    .iter()
                    .map(|job| {
                        let mut state = job.state.lock().unwrap();
                        state.tail[0] += 1.0;
                        state.tail[0]
                    })
                    .collect())
            },
            move |result| tx.send(result).unwrap(),
        )
        .unwrap();
        let a = pool.open();
        let b = pool.open();
        let pcm = [0; 1024];
        a.submit(1, &pcm).unwrap();
        b.submit(2, &pcm).unwrap();
        b.submit(3, &pcm).unwrap();
        pool.open().submit(4, &pcm).unwrap();
        a.submit(5, &pcm).unwrap();
        pool.close().unwrap();
        let batches: Vec<_> = rx.into_iter().collect();
        assert_eq!(batches[0].tokens, [1, 2]);
        assert_eq!(batches[0].scores.as_ref().unwrap(), &[1.0, 1.0]);
        assert_eq!(batches[1].tokens, [3, 4, 5]);
        assert_eq!(batches[1].scores.as_ref().unwrap(), &[2.0, 1.0, 2.0]);
        assert_eq!(a.submit(6, &pcm), Err(SubmitError::Closed));
    }

    #[test]
    fn a_budget_is_short_and_excludes_a_fixed_wait() {
        for (budget, wait, expected) in [
            (0, 0, "latency budget must be up to 32 ms"),
            (33, 0, "latency budget must be up to 32 ms"),
            (10, 1, "set either a latency budget or a maximum wait"),
        ] {
            let mut config = WorkerConfig::new("no-such-runtime", "no-such-model");
            config.latency_budget = Some(Duration::from_millis(budget));
            config.max_wait = Duration::from_millis(wait);
            let error = Worker::new(config, |_| {}).err();
            assert_eq!(error, Some(Error::new(expected)));
        }
    }

    // The scheduler on a simulated clock. Each batch records when it started
    // and ended, and the arrival of its windows, all since the epoch.
    struct Simulation {
        epoch: Instant,
        now: std::cell::Cell<Instant>,
        coming: std::cell::RefCell<std::collections::VecDeque<Job>>,
    }

    struct Ran {
        arrivals: Vec<Duration>,
        start: Duration,
        end: Duration,
        batching: Batching,
    }

    impl Inbox for Simulation {
        fn ready(&self) -> Option<Job> {
            let mut coming = self.coming.borrow_mut();
            let arrived = coming.front()?.arrival <= self.now.get();
            arrived.then(|| coming.pop_front())?
        }

        fn within(&self, start: Instant, wait: Duration) -> Option<Job> {
            let next = self.coming.borrow().front().map(|job| job.arrival);
            let wake = next.map_or(start + wait, |next| next.min(start + wait));
            self.now.set(wake.max(self.now.get()));
            self.ready()
        }
    }

    const MS: Duration = Duration::from_millis(1);
    const BUDGET: Duration = Duration::from_millis(10);

    // Windows of `calls` with their own phase and up to 4 ms of jitter.
    fn calls(calls: usize, from: u64, to: u64) -> Vec<(usize, Duration)> {
        let mut random = crate::random(calls as u64 + from);
        (0..calls)
            .flat_map(|call| {
                let phase = random(32_000) as u64;
                (from * 1000 + phase..to * 1000)
                    .step_by(32_000)
                    .map(|at| (call, Duration::from_micros(at + random(4_000) as u64)))
                    .collect::<Vec<_>>()
            })
            .collect()
    }

    // `windows` holds pairs of stream and arrival. `cost` gets the batch size.
    fn simulate(
        mut windows: Vec<(usize, Duration)>,
        budget: Option<Duration>,
        cost: impl Fn(usize) -> Duration,
    ) -> Vec<Ran> {
        windows.sort_by_key(|window| window.1);
        let epoch = Instant::now();
        let streams = 1 + windows.iter().map(|window| window.0).max().unwrap();
        let states: Vec<_> = (0..streams).map(|_| Arc::default()).collect();
        // A call is open from its first window until 32 ms after its last.
        let mut spans = vec![(epoch + Duration::from_secs(3600), epoch); streams];
        for (stream, at) in &windows {
            let (from, to) = spans[*stream];
            spans[*stream] = (from.min(epoch + *at), to.max(epoch + *at + 32 * MS));
        }
        let open = |now| {
            let open = spans
                .iter()
                .filter(|(from, to)| (*from..=*to).contains(&now));
            open.count().clamp(1, MAX_BATCH)
        };
        let jobs = windows.iter().map(|(stream, at)| Job {
            state: Arc::clone(&states[*stream]),
            pcm: Box::default(),
            token: 0,
            arrival: epoch + *at,
        });
        let inbox = Simulation {
            epoch,
            now: epoch.into(),
            coming: std::cell::RefCell::new(jobs.collect()),
        };
        let mut adaptive = budget.map(Adaptive::new);
        let mut ran = Vec::new();
        let mut pending = None;
        let forever = Duration::from_secs(3600);
        while let Some(first) = pending.take().or_else(|| inbox.within(epoch, forever)) {
            let batching = adaptive.as_mut().map_or(
                Batching {
                    target: MAX_BATCH,
                    ..Batching::default()
                },
                |a| a.plan(first.arrival, inbox.now.get(), open(inbox.now.get())),
            );
            let mut batch = vec![first];
            pending = fill_batch(&inbox, &mut batch, MAX_BATCH, batching);
            let start = inbox.now.get();
            let took = cost(batch.len());
            inbox.now.set(start + took);
            if let Some(adaptive) = &mut adaptive {
                batch.iter().for_each(|job| adaptive.arrived(job.arrival));
                adaptive.inferred(took);
            }
            ran.push(Ran {
                arrivals: batch.iter().map(|job| job.arrival - inbox.epoch).collect(),
                start: start - inbox.epoch,
                end: start + took - inbox.epoch,
                batching,
            });
        }
        assert_eq!(
            ran.iter().map(|b| b.arrivals.len()).sum::<usize>(),
            windows.len(),
            "every window runs once"
        );
        ran
    }

    fn model(size: usize) -> Duration {
        Duration::from_micros(200 + 40 * size as u64)
    }

    // The longest time from submission to score, after the first second.
    fn slowest(ran: &[Ran]) -> Duration {
        ran.iter()
            .filter(|batch| batch.start > 1000 * MS)
            .map(|batch| batch.end - batch.arrivals[0])
            .max()
            .unwrap()
    }

    #[test]
    fn a_budget_shares_more_work_without_delaying_a_few_calls() {
        for load in [1, 2, 8, 16, 32, 64] {
            let ready = simulate(calls(load, 0, 8000), None, model);
            let ran = simulate(calls(load, 0, 8000), Some(BUDGET), model);
            let share = ran.len() as f64 / ready.len() as f64;
            assert!(slowest(&ran) <= BUDGET, "{load}: {:?}", slowest(&ran));
            if load <= 2 {
                assert!(ran.iter().all(|batch| batch.batching.wait.is_zero()));
                assert_eq!(slowest(&ran), slowest(&ready));
            } else {
                assert!(share < 0.6, "{load} calls: {share}");
            }
        }
    }

    #[test]
    fn the_wait_follows_rising_and_falling_load() {
        let mut windows = calls(1, 0, 9000);
        windows.extend(calls(40, 3000, 6000).iter().map(|w| (w.0 + 1, w.1)));
        let ran = simulate(windows, Some(BUDGET), model);
        let waits = |from: u32, to: u32| {
            ran.iter()
                .filter(move |batch| batch.start >= from * MS && batch.start < to * MS)
                .map(|batch| batch.batching.reason)
        };
        assert!(waits(1000, 3000).all(|reason| reason == BatchReason::Sparse));
        assert!(waits(3500, 6000).all(|reason| reason == BatchReason::Collecting));
        assert!(waits(7000, 9000).all(|reason| reason == BatchReason::Sparse));
        assert!(slowest(&ran) <= BUDGET);
    }

    #[test]
    fn calls_that_hang_up_or_rejoin_change_the_wait_at_once() {
        // One call stays. Sixteen hang up at 3 s, and as many others join at 6 s.
        let mut windows = calls(1, 0, 9000);
        for (first, from) in [(1, 0), (17, 6000)] {
            let others = calls(16, from, from + 3000);
            windows.extend(others.iter().map(|w| (w.0 + first, w.1)));
        }
        let ran = simulate(windows, Some(BUDGET), model);
        let between = |from: u32, to: u32| {
            ran.iter()
                .filter(move |batch| batch.start >= from * MS && batch.start < to * MS)
        };
        // The arrival rate still remembers the calls that left. Nobody waits
        // for them, because they are not open any more.
        assert!(between(3040, 6000).count() > 80);
        assert!(between(3040, 6000).all(|batch| batch.batching.wait.is_zero()));
        for (from, to) in [(1000, 2990), (6500, 8990)] {
            assert!(between(from, to).all(|batch| batch.batching.target > 1));
        }
        assert!(slowest(&ran) <= BUDGET);
    }

    #[test]
    fn a_burst_fills_batches_at_once() {
        // Thirty calls that all send in the same instant.
        let windows = (0..200)
            .flat_map(|tick| (0..30).map(move |call| (call, tick * 32 * MS)))
            .collect();
        let ran = simulate(windows, Some(BUDGET), model);
        for tick in ran.chunks(4) {
            let sizes: Vec<_> = tick.iter().map(|batch| batch.arrivals.len()).collect();
            assert_eq!(sizes, [8, 8, 8, 6]);
            assert_eq!(tick[2].end - tick[0].arrivals[0], 3 * model(8));
        }
        // The rest cannot know that nobody else follows. It costs the budget.
        assert_eq!(ran.last().unwrap().batching.reason, BatchReason::Collecting);
        assert!(slowest(&ran) <= BUDGET);
    }

    #[test]
    fn a_slow_model_is_never_delayed_further() {
        for cost in [12 * MS, 40 * MS] {
            let ran = simulate(calls(4, 0, 4000), Some(BUDGET), |_| cost);
            for pair in ran.windows(2).skip(16) {
                assert_eq!(pair[1].batching.reason, BatchReason::Late);
                let ready = pair[0].end.max(pair[1].arrivals[0]);
                assert_eq!(pair[1].start, ready);
            }
        }
    }

    #[test]
    fn no_window_waits_longer_than_the_collection_limit() {
        for seed in 0..200 {
            let mut random = crate::random(seed);
            let mut windows = Vec::new();
            for call in 0..1 + random(40) {
                // A call joins, stalls, catches up and leaves at random.
                let mut at = random(2_000_000) as u64;
                for _ in 0..random(100) {
                    at += [32_000, 32_000, 31_000, 0, 200_000][random(5)];
                    windows.push((call, Duration::from_micros(at)));
                }
            }
            if windows.is_empty() {
                continue;
            }
            let slow = random(4) == 0;
            let cost = |size| if slow { 20 * MS } else { model(size) };
            let ran = simulate(windows, Some(BUDGET), cost);
            let mut free = Duration::ZERO;
            for batch in &ran {
                // The worker is idle by choice only until this moment.
                let limit = batch.arrivals[0] + batch.batching.wait;
                assert!(batch.start <= limit.max(free), "seed {seed}");
                assert!(batch.batching.wait < BUDGET, "seed {seed}");
                free = batch.end;
            }
        }
    }

    #[test]
    fn one_stream_faster_than_real_time_is_not_held_back() {
        let windows = (0..2000).map(|i| (0, i * MS / 2)).collect();
        let ran = simulate(windows, Some(BUDGET), model);
        assert!(
            ran.iter()
                .all(|batch| batch.end - batch.arrivals[0] == model(1))
        );
    }

    #[test]
    fn full_batch_leaves_the_next_stream_queued() {
        let (tx, rx) = channel();
        let pool = Worker::start(
            MAX_BATCH,
            Duration::from_secs(5),
            |batch| Ok(vec![0.0; batch.len()]),
            move |result| tx.send(result.tokens).unwrap(),
        )
        .unwrap();
        for token in 0..=MAX_BATCH as u64 {
            pool.open().submit(token, &[0; 1024]).unwrap();
        }
        pool.close().unwrap();
        let batches: Vec<_> = rx.into_iter().collect();
        assert_eq!(batches, [vec![0, 1, 2, 3, 4, 5, 6, 7], vec![8]]);
    }

    #[test]
    fn incomplete_window_and_invalid_batch_sizes_are_rejected() {
        for size in [0, 9] {
            let mut config = WorkerConfig::new("no-such-runtime", "no-such-model");
            config.max_batch_size = size;
            assert_eq!(
                Worker::new(config, |_| {}).err(),
                Some(Error::new(format!("batch size must be 1..={MAX_BATCH}")))
            );
        }
        let pool = Worker::start(1, Duration::ZERO, |_| unreachable!(), |_| {}).unwrap();
        assert_eq!(
            pool.open().submit(0, &[0; 1023]),
            Err(SubmitError::WindowSize)
        );
        pool.close().unwrap();
    }

    #[test]
    fn single_limit_and_failure_keep_tokens_aligned() {
        let (tx, rx) = channel();
        let pool = Worker::start(
            1,
            Duration::ZERO,
            |batch| {
                assert_eq!(batch.len(), 1);
                if batch[0].token == 1 {
                    Err(Error::new("model failure"))
                } else {
                    Ok(vec![0.25])
                }
            },
            move |r| tx.send(r).unwrap(),
        )
        .unwrap();
        let a = pool.open();
        a.submit(1, &[0; 1024]).unwrap();
        a.submit(2, &[0; 1024]).unwrap();
        pool.close().unwrap();
        let failed = rx.recv().unwrap();
        assert_eq!(failed.tokens, [1]);
        assert_eq!(failed.scores.unwrap_err().to_string(), "model failure");
        let success = rx.recv().unwrap();
        assert_eq!(success.tokens, [2]);
        assert_eq!(success.scores.unwrap(), [0.25]);
    }

    #[test]
    fn full_queue_applies_backpressure_without_blocking_the_sender() {
        let (started, wait) = channel();
        let (release, resume) = channel();
        let pool = Worker::start(
            1,
            Duration::ZERO,
            move |batch| {
                if batch[0].token == 0 {
                    started.send(()).unwrap();
                    resume.recv().unwrap();
                }
                Ok(vec![0.0])
            },
            |_| {},
        )
        .unwrap();
        let call = pool.open();
        call.submit(0, &[0; 1024]).unwrap();
        wait.recv().unwrap();
        assert!(pool.stats().running);
        assert_eq!(pool.stats().queued, 0, "the running window left the queue");
        for i in 1..=256 {
            call.submit(i, &[0; 1024]).unwrap();
        }
        assert_eq!(call.submit(257, &[0; 1024]), Err(SubmitError::QueueFull));
        assert!(call.submit(258, &[0; 1]).is_err());
        assert_eq!(pool.stats().queued, 256);
        assert_eq!(pool.stats().queue_full, 1);
        release.send(()).unwrap();
        pool.close().unwrap();
    }

    #[test]
    fn stopped_worker_does_not_report_discarded_jobs_as_queued() {
        let (release, wait) = channel();
        let pool = Worker::start(
            1,
            Duration::ZERO,
            |_| Ok(vec![0.0]),
            move |_| {
                wait.recv().unwrap();
                panic!("completion handler failed");
            },
        )
        .unwrap();
        let call = pool.open();
        call.submit(1, &[0; 1024]).unwrap();
        call.submit(2, &[0; 1024]).unwrap();
        release.send(()).unwrap();
        while !pool.thread.is_finished() {
            thread::yield_now();
        }
        let stats = pool.stats();
        assert!(!stats.running);
        assert_eq!(stats.queued, 0);
        assert_eq!(call.submit(3, &[0; 1024]), Err(SubmitError::Closed));
        assert_eq!(format!("{call:?}"), "Stream { .. }");
        assert_eq!(pool.close(), Err(Error::new("inference worker panicked")));
    }

    #[test]
    fn stalled_inference_is_visible_and_close_gives_up() {
        let (release, wait) = channel();
        let (tx, rx) = channel();
        let pool = Worker::start(
            1,
            Duration::ZERO,
            move |_| {
                wait.recv().unwrap();
                Ok(vec![0.5])
            },
            move |result| tx.send(result.tokens).unwrap(),
        )
        .unwrap();
        assert_eq!(pool.stats().inference_elapsed, Duration::ZERO);
        pool.open().submit(7, &[0; 1024]).unwrap();
        while pool.stats().inference_elapsed < Duration::from_millis(20) {
            thread::yield_now();
        }
        assert!(pool.stats().running);
        assert_eq!(
            pool.close_timeout(Duration::from_millis(20)),
            Err(Error::new("inference worker did not stop in time"))
        );
        release.send(()).unwrap();
        assert_eq!(rx.recv().unwrap(), [7], "the thread still finishes");
    }

    #[test]
    fn close_with_a_limit_drains_accepted_work() {
        let (tx, rx) = channel();
        let pool = Worker::start(
            1,
            Duration::ZERO,
            |_| Ok(vec![0.5]),
            move |result| tx.send(result.tokens).unwrap(),
        )
        .unwrap();
        for token in 0..3 {
            pool.open().submit(token, &[0; 1024]).unwrap();
        }
        pool.close_timeout(Duration::from_secs(5)).unwrap();
        assert_eq!(rx.into_iter().flatten().collect::<Vec<_>>(), [0, 1, 2]);
    }

    #[test]
    fn model_errors_count_windows_and_the_queue_drains() {
        let (tx, rx) = channel();
        let pool = Worker::start(
            2,
            Duration::from_secs(2),
            |_| Err(Error::new("model failure")),
            move |r| tx.send(r.tokens).unwrap(),
        )
        .unwrap();
        for token in 0..2 {
            pool.open().submit(token, &[0; 1024]).unwrap();
        }
        assert_eq!(rx.recv().unwrap(), [0, 1]);
        let stats = pool.stats();
        assert_eq!(stats.queued, 0);
        assert_eq!(stats.inference_errors, 2);
        pool.close().unwrap();
    }

    // One step of a model whose score depends on every earlier window.
    fn step(history: f32, pcm: &[u8]) -> f32 {
        (history * 31.0 + f32::from(pcm[0]) + 1.0) % 65_521.0
    }

    // Three hosts submit, hang up, rejoin and overload one worker at random.
    // Every accepted window must complete once, in order, with the score that
    // its stream would get alone. Returns (rejected, failed, shared) windows.
    fn random_calls(seed: u64) -> (usize, usize, usize) {
        let mut random = crate::random(seed);
        let limit = 1 + random(MAX_BATCH);
        let wait = Duration::from_micros([0, 50, 500][random(3)]);
        let budget = (random(3) == 0).then(|| Duration::from_millis(1));
        let (tx, rx) = channel();
        let pool = Worker::start_with_metrics(
            1024,
            TelemetryMode::Off,
            limit,
            wait,
            budget,
            move |batch| {
                assert!(batch.len() <= limit);
                if random(100) == 0 {
                    // Long enough for the hosts to fill the queue.
                    thread::sleep(Duration::from_millis(2));
                }
                if random(8) == 0 {
                    return Err(Error::new("model failure"));
                }
                // Read every history before the first write, as the model does.
                let next: Vec<_> = batch
                    .iter()
                    .map(|job| step(job.state.lock().unwrap().tail[0], &job.pcm[..]))
                    .collect();
                for (job, score) in batch.iter().zip(&next) {
                    job.state.lock().unwrap().tail[0] = *score;
                }
                Ok(next)
            },
            move |result| tx.send(result).unwrap(),
        )
        .unwrap();

        // Each host records (token, stream, first byte) of accepted windows.
        let accepted: Vec<Vec<(u64, usize, u8)>> = thread::scope(|scope| {
            let hosts: Vec<_> = (0..3)
                .map(|host| {
                    let pool = &pool;
                    scope.spawn(move || {
                        let mut random = crate::random(seed * 3 + host + 1_000_000);
                        let mut calls: Vec<_> = (0..4).map(|id| (id, pool.open())).collect();
                        let mut accepted = Vec::new();
                        for token in 0..400 {
                            let slot = random(calls.len());
                            match random(40) {
                                // Drop a stream that can still have queued windows.
                                0 => calls[slot] = (token + 4, pool.open()),
                                1 => thread::sleep(Duration::from_micros(200)),
                                _ => {
                                    let (id, stream) = &calls[slot];
                                    let byte = random(256) as u8;
                                    let token = (host << 32) | token as u64;
                                    match stream.submit(token, &[byte; 1024]) {
                                        Ok(()) => accepted.push((token, *id, byte)),
                                        Err(error) => assert_eq!(error, SubmitError::QueueFull),
                                    }
                                }
                            }
                        }
                        accepted
                    })
                })
                .collect();
            hosts.into_iter().map(|host| host.join().unwrap()).collect()
        });
        let rejected = pool.stats().queue_full;
        pool.close().unwrap();

        let (mut failed, mut shared) = (0, 0);
        let mut completed = vec![Vec::new(); 3];
        for batch in rx {
            shared += usize::from(batch.tokens.len() > 1);
            for (row, token) in batch.tokens.iter().enumerate() {
                let score = batch.scores.as_ref().ok().map(|scores| scores[row]);
                failed += usize::from(score.is_none());
                completed[(token >> 32) as usize].push((*token, score));
            }
        }
        for (accepted, completed) in accepted.iter().zip(completed) {
            assert_eq!(accepted.len(), completed.len());
            let mut histories = std::collections::HashMap::new();
            for (&(token, id, byte), (done, score)) in accepted.iter().zip(completed) {
                assert_eq!(done, token);
                // A failed window leaves its stream where it was.
                if let Some(score) = score {
                    let history = histories.entry(id).or_insert(0.0);
                    *history = step(*history, &[byte]);
                    assert_eq!(score, *history);
                }
            }
        }
        (rejected, failed, shared)
    }

    #[test]
    fn random_calls_complete_once_and_in_order() {
        let mut seen = (0, 0, 0);
        for seed in 0..150 {
            let run = std::panic::catch_unwind(|| random_calls(seed));
            let (rejected, failed, shared) = run.unwrap_or_else(|_| panic!("seed {seed}"));
            seen = (seen.0 + rejected, seen.1 + failed, seen.2 + shared);
        }
        assert!(
            seen.0 > 0 && seen.1 > 0 && seen.2 > 0,
            "not exercised: {seen:?}"
        );
    }
}
