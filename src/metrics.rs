//! Opt-in per-worker aggregates. No threads, exporter dependencies or I/O by default.
//! Keep a clone of [Telemetry] for the metrics endpoint. Rendering works on a
//! snapshot and never holds the lock while formatting or sending data.
use crate::{Error, worker::Counters};
use std::{
    fmt::Write,
    sync::{
        Arc, Mutex,
        atomic::{AtomicBool, AtomicUsize, Ordering::Relaxed},
    },
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

/// How the worker tracks per-window latency.
#[derive(Debug, Copy, Clone, Default, PartialEq, Eq)]
pub enum TelemetryMode {
    /// No timing capture or aggregation.
    #[default]
    Off,
    /// Count delivery when the completion callback returns.
    Callback,
    /// The adapter calls [Telemetry::delivered] on receipt instead.
    Deferred,
}

/// Per-window queue times in token order, plus the shared inference interval.
#[derive(Debug)]
pub struct BatchTiming {
    /// One wait per window, including batch assembly.
    pub queue: Vec<Duration>,
    /// Model call duration shared by all windows in this batch.
    pub inference: Duration,
    /// Monotonic start of delivery, immediately after inference.
    pub finished: Instant,
}

/// Inclusive upper bounds in microseconds. The overflow bucket is implicit.
pub const BOUNDS_US: [u64; 15] = [
    10, 25, 50, 100, 250, 500, 1_000, 2_000, 5_000, 10_000, 20_000, 32_000, 50_000, 100_000,
    1_000_000,
];

/// Non-cumulative bucket counts and sum, suitable for OTLP.
#[derive(Debug, Default, Clone, Copy)]
pub struct Histogram {
    /// One per bound plus an overflow bucket.
    pub counts: [u64; BOUNDS_US.len() + 1],
    /// Sum in seconds.
    pub sum: f64,
}

impl Histogram {
    fn count(&self) -> u64 {
        self.counts.iter().sum()
    }
}

/// Native histogram and exact extrema captured under the same lock.
#[derive(Default, Debug, Clone, Copy)]
pub struct Distribution {
    /// Bucket counts and sum.
    pub histogram: Histogram,
    /// Minimum and maximum in seconds, absent until the first observation.
    pub range: Option<(f64, f64)>,
}

impl Distribution {
    fn observe(&mut self, duration: Duration, weight: usize) {
        if weight == 0 {
            return;
        }
        let index = BOUNDS_US.partition_point(|&b| Duration::from_micros(b) < duration);
        let seconds = duration.as_secs_f64();
        self.histogram.counts[index] += weight as u64;
        self.histogram.sum += seconds * weight as f64;
        self.range = Some(match self.range {
            Some((min, max)) => (min.min(seconds), max.max(seconds)),
            None => (seconds, seconds),
        });
    }
}

#[derive(Default, Debug, Clone, Copy)]
struct Totals {
    latency: [Distribution; 3],
    batches: u64,
    last_progress: u64,
}

#[derive(Debug)]
struct Inner {
    counters: Arc<Counters>,
    accepted: AtomicUsize,
    resets: AtomicUsize,
    running: AtomicBool,
    #[cfg(feature = "otlp")]
    started: u64,
    totals: Mutex<Totals>,
}

/// A cloneable, read-only exporter handle except for explicit adapter accounting.
/// This does not keep the worker or any audio alive.
#[derive(Debug, Clone)]
pub struct Telemetry(Arc<Inner>);

fn unix_nanos() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_nanos() as u64
}

const PHASES: [&str; 3] = ["queue", "inference", "delivery"];

impl Telemetry {
    pub(crate) fn new(counters: Arc<Counters>) -> Self {
        Self(Arc::new(Inner {
            counters,
            accepted: AtomicUsize::default(),
            resets: AtomicUsize::default(),
            running: AtomicBool::new(true),
            #[cfg(feature = "otlp")]
            started: unix_nanos(),
            totals: Mutex::default(),
        }))
    }

    pub(crate) fn stop(&self) {
        self.0.running.store(false, Relaxed);
    }

    pub(crate) fn accept(&self) {
        self.0.accepted.fetch_add(1, Relaxed);
    }

    /// Account for a stream replacement at the adapter boundary.
    pub fn reset(&self) {
        self.0.resets.fetch_add(1, Relaxed);
    }

    /// Count a capacity rejection before native submission (e.g. a full Go result buffer).
    pub fn reject(&self) {
        self.0.counters.queue_full.fetch_add(1, Relaxed);
    }

    pub(crate) fn inferred(&self, timing: &BatchTiming) {
        let mut totals = self.0.totals.lock().unwrap();
        for &wait in &timing.queue {
            totals.latency[0].observe(wait, 1);
        }
        totals.latency[1].observe(timing.inference, timing.queue.len());
        totals.batches += 1;
    }

    /// Record delivery of one or more windows in deferred mode.
    pub fn delivered(&self, elapsed: Duration, windows: usize) {
        let now = unix_nanos();
        let mut totals = self.0.totals.lock().unwrap();
        totals.latency[2].observe(elapsed, windows);
        totals.last_progress = now;
    }

    /// Queue, inference and delivery histograms in that order.
    pub fn histograms(&self) -> [Histogram; 3] {
        self.distributions().map(|d| d.histogram)
    }

    /// Queue, inference and delivery distributions, including exact extrema.
    pub fn distributions(&self) -> [Distribution; 3] {
        self.0.totals.lock().unwrap().latency
    }

    fn snapshot(&self, pool: &str) -> Result<Snapshot, Error> {
        if !(1..=64).contains(&pool.len())
            || !pool
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"._-".contains(&b))
        {
            return Err(Error::new("invalid metrics pool name"));
        }
        let t = *self.0.totals.lock().unwrap();
        let c = &self.0.counters;
        let running = self.0.running.load(Relaxed);
        let accepted = self.0.accepted.load(Relaxed) as u64;
        let delivered = t.latency[2].histogram.count();
        let outstanding = accepted.saturating_sub(delivered);
        let batching = c.batching();
        let gauges = [
            ("worker_running", u64::from(running), "1"),
            (
                "active_streams",
                if running {
                    c.streams.load(Relaxed) as u64
                } else {
                    0
                },
                "{stream}",
            ),
            (
                "queued_windows",
                if running {
                    c.queued.load(Relaxed) as u64
                } else {
                    0
                },
                "{window}",
            ),
            (
                "inflight_windows",
                if running { outstanding } else { 0 },
                "{window}",
            ),
            (
                "last_progress_timestamp_seconds",
                t.last_progress / 1_000_000_000,
                "s",
            ),
            ("batch_target_windows", batching.target as u64, "{window}"),
            ("batch_reason", batching.reason as u64, "1"),
        ];
        let counters = [
            ("accepted_windows", accepted, "{window}"),
            (
                "queue_full_windows",
                c.queue_full.load(Relaxed) as u64,
                "{window}",
            ),
            (
                "inference_error_windows",
                c.inference_errors.load(Relaxed) as u64,
                "{window}",
            ),
            ("batches", t.batches, "{batch}"),
            ("windows", delivered, "{window}"),
            (
                "aborted_windows",
                if running { 0 } else { outstanding },
                "{window}",
            ),
            ("resets", self.0.resets.load(Relaxed) as u64, "{reset}"),
        ];
        Ok(Snapshot {
            wait: batching.wait.as_secs_f64(),
            gauges,
            counters,
            latency: t.latency.map(|d| d.histogram),
        })
    }

    /// Render one pool as Prometheus text exposition (0.0.4).
    /// Use a stable logical name of 1–64 ASCII letters, digits, '.', '_' or '-'.
    pub fn prometheus(&self, pool: &str) -> Result<String, Error> {
        let s = self.snapshot(pool)?;
        let mut out = String::new();
        for (items, suffix, kind) in [
            (&s.gauges[..], "", "gauge"),
            (&s.counters[..], "_total", "counter"),
        ] {
            for (field, value, _) in items {
                let name = format!("koetaba_pool_{field}{suffix}");
                writeln!(
                    out,
                    "# TYPE {name} {kind}\n{name}{{pool=\"{pool}\"}} {value}"
                )
                .unwrap();
            }
        }
        let name = "koetaba_pool_batch_wait_seconds";
        writeln!(
            out,
            "# TYPE {name} gauge\n{name}{{pool=\"{pool}\"}} {}",
            s.wait
        )
        .unwrap();
        for (phase, h) in PHASES.iter().zip(s.latency) {
            let name = format!("koetaba_pool_{phase}_seconds");
            writeln!(out, "# TYPE {name} histogram").unwrap();
            let mut cumulative = 0;
            for (i, count) in h.counts.iter().enumerate() {
                cumulative += count;
                let le = BOUNDS_US
                    .get(i)
                    .map_or_else(|| "+Inf".into(), |us| (*us as f64 / 1e6).to_string());
                writeln!(
                    out,
                    "{name}_bucket{{pool=\"{pool}\",le=\"{le}\"}} {cumulative}"
                )
                .unwrap();
            }
            writeln!(
                out,
                "{name}_sum{{pool=\"{pool}\"}} {}\n{name}_count{{pool=\"{pool}\"}} {cumulative}",
                h.sum
            )
            .unwrap();
        }
        Ok(out)
    }

    /// Render an OTLP/HTTP JSON ExportMetricsServiceRequest with cumulative
    /// sums and histograms. The application owns transport, retries and TLS.
    #[cfg(feature = "otlp")]
    pub fn otlp_json(&self, pool: &str) -> Result<String, Error> {
        use serde_json::json;
        let s = self.snapshot(pool)?;
        let now = unix_nanos().to_string();
        let start = self.0.started.to_string();
        let attr = json!([{"key":"koetaba.pool","value":{"stringValue":pool}}]);
        let mut metrics = Vec::new();
        for (field, value, unit) in s.gauges {
            metrics.push(json!({"name":format!("koetaba.pool.{}",field.trim_end_matches("_seconds")), "unit":unit,
                "gauge":{"dataPoints":[{"attributes":attr,"timeUnixNano":now,"asInt":value.to_string()}]}}));
        }
        metrics.push(json!({"name":"koetaba.pool.batch_wait","unit":"s",
            "gauge":{"dataPoints":[{"attributes":attr,"timeUnixNano":now,"asDouble":s.wait}]}}));
        for (field, value, unit) in s.counters {
            metrics.push(json!({"name":format!("koetaba.pool.{field}"),"unit":unit,
                "sum":{"aggregationTemporality":2,"isMonotonic":true,"dataPoints":[
                    {"attributes":attr,"startTimeUnixNano":start,"timeUnixNano":now,"asInt":value.to_string()}]}}));
        }
        for (phase, h) in PHASES.iter().zip(s.latency) {
            metrics.push(json!({"name":format!("koetaba.pool.{phase}"),"unit":"s",
                "histogram":{"aggregationTemporality":2,"dataPoints":[{
                    "attributes":attr,"startTimeUnixNano":start,"timeUnixNano":now,
                    "count":h.count().to_string(),"sum":h.sum,
                    "explicitBounds":BOUNDS_US.map(|us| us as f64 / 1e6),
                    "bucketCounts":h.counts.map(|c| c.to_string())}]}}));
        }
        Ok(json!({"resourceMetrics":[{"scopeMetrics":[{"scope":{"name":"koetaba"},"metrics":metrics}]}]}).to_string())
    }
}

type Measurement = (&'static str, u64, &'static str);
struct Snapshot {
    gauges: [Measurement; 7],
    wait: f64,
    counters: [Measurement; 7],
    latency: [Histogram; 3],
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn inclusive_bounds_and_overflow() {
        let mut d = Distribution::default();
        d.observe(Duration::ZERO, 0);
        assert_eq!(d.range, None);
        d.observe(Duration::from_nanos(10001), 1);
        d.observe(Duration::from_micros(10), 2);
        d.observe(Duration::from_secs(2), 1);
        assert_eq!(d.range, Some((0.00001, 2.)));
        let h = d.histogram;
        assert_eq!(
            (h.counts[0], h.counts[1], h.counts[15], h.count()),
            (2, 1, 1, 4)
        );
    }

    #[test]
    fn static_labels_and_cumulative_histograms() {
        let m = Telemetry::new(Arc::default());
        for invalid in ["", "a\nb", "bad\"", &"a".repeat(65)] {
            assert!(m.prometheus(invalid).is_err());
        }
        m.delivered(Duration::from_micros(50), 2);
        let p = m.prometheus("vad").unwrap();
        assert!(p.contains("delivery_seconds_bucket{pool=\"vad\",le=\"0.00005\"} 2\n"));
        assert!(p.contains("delivery_seconds_bucket{pool=\"vad\",le=\"+Inf\"} 2\n"));
        #[cfg(feature = "otlp")]
        {
            let payload: serde_json::Value =
                serde_json::from_str(&m.otlp_json("vad").unwrap()).unwrap();
            let metrics = &payload["resourceMetrics"][0]["scopeMetrics"][0]["metrics"];
            let mut metrics = metrics.as_array().unwrap().iter();
            let delivery = metrics.find(|m| m["name"] == "koetaba.pool.delivery");
            let point = &delivery.unwrap()["histogram"]["dataPoints"][0];
            assert_eq!(point["count"], "2");
            assert_eq!(point["bucketCounts"][2], "2");
            assert_eq!(point["bucketCounts"][3], "0");
        }
    }
}
