//! Choose how long a batch collects windows. This module only does arithmetic
//! on times that the worker passes in. It has no clock, queue or model.
use std::time::{Duration, Instant};

/// Why the worker currently uses its batch size and wait.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
#[non_exhaustive]
pub enum BatchReason {
    /// `max_batch_size` and `max_wait` apply. There is no latency budget.
    #[default]
    Fixed = 0,
    /// The worker has not measured enough batches yet, and does not wait.
    Learning = 1,
    /// Too few windows arrive to expect another one in time. No wait.
    Sparse = 2,
    /// More windows are expected within the budget. The batch waits for them.
    Collecting = 3,
    /// Queueing and inference already need the whole budget. No wait.
    Late = 4,
}

/// Batch settings that apply until the next batch. Windows that are already
/// queued always join, up to the largest batch.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
#[non_exhaustive]
pub struct Batching {
    /// Start inference without further waiting once a batch has this size.
    pub target: usize,
    /// How long the oldest window may wait for others after its submission.
    pub wait: Duration,
    /// Why these values were chosen.
    pub reason: BatchReason,
}

/// Seconds over which the arrival rate forgets old windows.
const MEMORY: f64 = 0.25;
/// Batches to measure before the first wait.
const LEARN: u32 = 16;
/// How far the expected batch must leave the current target to change it.
const MARGIN: f64 = 0.25;

/// Follows the arrival rate and the inference time of one worker.
#[derive(Debug)]
pub(crate) struct Adaptive {
    budget: Duration,
    rate: f64,
    last: Option<Instant>,
    cost: f64,
    spread: f64,
    measured: u32,
    target: usize,
}

impl Adaptive {
    pub(crate) fn new(budget: Duration) -> Self {
        Self {
            budget,
            rate: 0.0,
            last: None,
            cost: 0.0,
            spread: 0.0,
            measured: 0,
            target: 1,
        }
    }

    /// Windows per second at this time. Without arrivals it falls to zero.
    fn rate(&self, now: Instant) -> f64 {
        self.last.map_or(0.0, |last| {
            let idle = now.saturating_duration_since(last).as_secs_f64();
            self.rate * (-idle / MEMORY).exp()
        })
    }

    /// Count a window at the time of its submission.
    pub(crate) fn arrived(&mut self, at: Instant) {
        self.rate = self.rate(at) + 1.0 / MEMORY;
        // Two callers can submit in another order than they read the clock.
        self.last = self.last.max(Some(at));
    }

    /// Follow the mean inference time and its mean deviation.
    pub(crate) fn inferred(&mut self, took: Duration) {
        let took = took.as_secs_f64();
        if self.measured == 0 {
            self.cost = took;
        }
        self.spread += ((took - self.cost).abs() - self.spread) / 4.0;
        self.cost += (took - self.cost) / 8.0;
        self.measured = self.measured.saturating_add(1);
    }

    /// Choose for a batch whose oldest window was submitted at `oldest`.
    /// `limit` is the largest batch that the open streams could fill.
    pub(crate) fn plan(&mut self, oldest: Instant, now: Instant, limit: usize) -> Batching {
        let stop = |reason| Batching {
            target: 1,
            wait: Duration::ZERO,
            reason,
        };
        if self.measured < LEARN {
            return stop(BatchReason::Learning);
        }
        // Leave time for an inference that is slower than usual.
        let reserve = Duration::from_secs_f64(self.cost + 4.0 * self.spread);
        let wait = self.budget.saturating_sub(reserve);
        let left = wait.saturating_sub(now.saturating_duration_since(oldest));
        if left.is_zero() {
            return stop(BatchReason::Late);
        }
        // This window and those expected before the wait ends.
        let expected = 1.0 + self.rate(now) * wait.as_secs_f64();
        let target = self.target as f64;
        if expected >= target + 1.0 + MARGIN || expected < target - MARGIN {
            self.target = expected as usize;
        }
        let target = self.target.min(limit);
        if target < 2 {
            return stop(BatchReason::Sparse);
        }
        Batching {
            target,
            wait,
            reason: BatchReason::Collecting,
        }
    }
}
