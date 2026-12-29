//! Replay synchronized 32 ms bursts with zero batch wait. Set ORT_LIBRARY and
//! SILERO_MODEL, then run `cargo run --release --example core_replay -- 128 100 8`.
//! Includes the first inference. Latency runs from each scheduled burst to
//! callback entry, including driver delay, queueing and inference.
//! max_submit_lag_ms measures the longest time from a burst's due time to its
//! last submit. It overlaps inference and cannot be subtracted from the p99.

use koetaba::{SubmitError, Worker, WorkerConfig};
use std::{
    env,
    error::Error,
    path::PathBuf,
    process::{self, Command, Stdio},
    sync::{Arc, Mutex},
    thread,
    time::{Duration, Instant},
};

const PERIOD: Duration = Duration::from_millis(32);
const MAX_WINDOWS: usize = 4_000_000; // At most 32 MB for exact percentiles.

struct Run {
    start: Instant,
    ns: Vec<u64>,
    batches: usize,
    error: Option<String>,
}

impl Run {
    fn new(start: Instant, expected: usize) -> Self {
        Self {
            start,
            ns: Vec::with_capacity(expected),
            batches: 0,
            error: None,
        }
    }

    fn record(
        &mut self,
        end: Instant,
        calls: usize,
        tokens: &[u64],
        scores: &[f32],
    ) -> Result<(), String> {
        if scores.len() != tokens.len() || scores.iter().any(|s| !(0.0..=1.0).contains(s)) {
            return Err("invalid batch scores".into());
        }
        self.batches += 1;
        for &token in tokens {
            // The public worker delivers accepted tokens in FIFO order.
            if token != self.ns.len() as u64 {
                return Err(format!("expected token {}, got {token}", self.ns.len()));
            }
            let due = self.start + PERIOD * (self.ns.len() / calls) as u32;
            self.ns.push((end - due).as_nanos() as u64);
        }
        Ok(())
    }
}

// The inference thread inherits the initial CPU set. Move only the driver.
fn pin_driver() -> Result<(), Box<dyn Error>> {
    if let Some(cpu) = env::var_os("KOETABA_DRIVER_CPU") {
        let cpu = cpu
            .to_str()
            .ok_or("invalid KOETABA_DRIVER_CPU")?
            .parse::<u32>()?;
        let status = Command::new("taskset")
            .args(["-pc", &cpu.to_string(), &process::id().to_string()])
            .stdout(Stdio::null())
            .status()?;
        if !status.success() {
            return Err(format!("taskset failed: {status}").into());
        }
    }
    Ok(())
}

fn main() -> Result<(), Box<dyn Error>> {
    let args: Vec<_> = env::args().skip(1).collect();
    let [calls, ticks, limit] = args.as_slice() else {
        return Err("usage: core_replay <calls> <ticks> <batch_limit>".into());
    };
    let (calls, ticks, limit): (usize, usize, usize) =
        (calls.parse()?, ticks.parse()?, limit.parse()?);
    if !(1..=256).contains(&calls) || ticks == 0 || ticks > MAX_WINDOWS / calls {
        return Err("expected 1..=256 calls and 1..=4000000 total windows".into());
    }
    let expected = calls * ticks;
    let runtime = PathBuf::from(env::var_os("ORT_LIBRARY").ok_or("set ORT_LIBRARY")?);
    let model = PathBuf::from(env::var_os("SILERO_MODEL").ok_or("set SILERO_MODEL")?);
    let run = Arc::new(Mutex::new(Run::new(Instant::now(), expected)));
    let results = Arc::clone(&run);
    let mut config = WorkerConfig::new(runtime, model);
    config.max_batch_size = limit;
    let worker = Worker::new(config, move |batch| {
        let end = Instant::now();
        let mut run = results.lock().unwrap();
        if run.error.is_none() {
            run.error = match batch.scores {
                Ok(scores) => run.record(end, calls, &batch.tokens, &scores).err(),
                Err(error) => Some(error.to_string()),
            };
        }
    })?;
    pin_driver()?;
    let streams: Vec<_> = (0..calls).map(|_| worker.open()).collect();
    // 24 windows of a sawtooth and eight of silence, offset per stream.
    let pcm: Vec<u8> = (0..32 * 512)
        .flat_map(|i| {
            if i < 24 * 512 {
                (i * 741) as i16 / 4
            } else {
                0
            }
            .to_le_bytes()
        })
        .collect();
    let frames = pcm.as_chunks::<1024>().0;
    let mut accepted = 0;
    let mut failure = None;
    let mut max_submit = Duration::ZERO;
    let start = Instant::now();
    run.lock().unwrap().start = start;
    'bursts: for tick in 0..ticks {
        let due = start + PERIOD * tick as u32;
        if let Some(wait) = due.checked_duration_since(Instant::now()) {
            thread::sleep(wait);
        }
        for (id, stream) in streams.iter().enumerate() {
            let window = &frames[(tick + id) % frames.len()];
            if let Err(error) = stream.submit(accepted as u64, window) {
                failure = Some(error);
                break 'bursts;
            }
            accepted += 1;
        }
        max_submit = max_submit.max(due.elapsed());
        if run.lock().unwrap().error.is_some() {
            break;
        }
    }
    worker.close()?;
    let mut run = run.lock().unwrap();
    let completed = run.ns.len();
    let batches = run.batches;
    let params = format!(r#""calls":{calls},"ticks":{ticks},"batch_limit":{limit}"#);
    let counts = format!(
        r#""expected":{expected},"accepted":{accepted},"completed":{completed},"batches":{batches}"#
    );
    let submission = failure.map(|e| e.to_string()).unwrap_or_default();
    let problem = match (failure, run.error.as_deref()) {
        (_, Some(error)) => Some(("callback", error)),
        _ if completed != accepted => Some(("missing_tokens", "missing accepted tokens")),
        (Some(error), _) => Some((
            match error {
                SubmitError::QueueFull => "queue_full",
                _ => "submission",
            },
            submission.as_str(),
        )),
        _ if completed != expected => Some(("missing_tokens", "missing tokens")),
        _ => None,
    };
    if let Some((reason, error)) = problem {
        println!(r#"{{"status":"incomplete","reason":"{reason}",{params},{counts}}}"#);
        return Err(error.to_owned().into());
    }
    run.ns.sort_unstable();
    let p99 = run.ns[(completed * 99).div_ceil(100) - 1] as f64 / 1e6;
    let max = run.ns[completed - 1] as f64 / 1e6;
    let late = run.ns.iter().filter(|&&ns| ns > 32_000_000).count();
    let driver = max_submit.as_secs_f64() * 1000.0;
    println!(
        r#"{{"status":"complete",{params},{counts},"p99_ms":{p99:.6},"max_ms":{max:.6},"over_32ms":{late},"max_submit_lag_ms":{driver:.6}}}"#
    );
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn late_bursts_keep_their_original_deadline_and_tokens_are_unique() {
        let start = Instant::now();
        let mut run = Run::new(start, 4);
        let scores = [0.25, 0.75];
        run.record(start + PERIOD, 2, &[0, 1], &scores).unwrap();
        let late = start + Duration::from_millis(70);
        run.record(late, 2, &[2, 3], &scores).unwrap();
        assert_eq!(run.ns, [32_000_000, 32_000_000, 38_000_000, 38_000_000]);
        assert!(run.record(late, 2, &[2, 3], &scores).is_err());
    }
}
