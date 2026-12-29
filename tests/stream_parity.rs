//! Set ORT_LIBRARY and SILERO_MODEL, then run
//! `cargo test --locked -p koetaba --test stream_parity -- --ignored`.

use koetaba::{MAX_BATCH, PcmFramer, Stream, SubmitError, Worker, WorkerConfig};
use std::{
    env,
    path::PathBuf,
    sync::{Barrier, mpsc},
    thread,
    time::Duration,
};

const WINDOW: usize = 1024;

#[test]
#[ignore = "requires ORT_LIBRARY and SILERO_MODEL"]
fn a_later_worker_cannot_silently_switch_runtime_libraries() {
    let runtime = PathBuf::from(env::var_os("ORT_LIBRARY").expect("set ORT_LIBRARY"));
    let model = PathBuf::from(env::var_os("SILERO_MODEL").expect("set SILERO_MODEL"));
    let open = |path: &std::path::Path| Worker::new(WorkerConfig::new(path, &model), |_| {});
    open(&runtime).unwrap().close().unwrap();

    // A model passed in the library slot must fail even after the first pool closed.
    let error = open(&model).expect_err("conflicting runtime accepted");
    assert!(error.to_string().contains("ONNX Runtime"), "{error}");
    assert!(error.to_string().contains("separate process"), "{error}");
    open(&runtime.canonicalize().unwrap())
        .unwrap()
        .close()
        .unwrap();
}

// Distinct sawtooth periods, intermittent silence and a partial final window.
fn audio(step: usize, windows: usize) -> Vec<u8> {
    (0..windows * 512 + 13)
        .flat_map(|i| {
            let sample = if (i / 512).is_multiple_of(5) {
                0
            } else {
                (i * step) as i16 / 4
            };
            sample.to_le_bytes()
        })
        .collect()
}

fn run(limit: usize, submit: impl FnOnce(&Worker)) -> Vec<(u64, f32)> {
    let runtime = PathBuf::from(env::var_os("ORT_LIBRARY").expect("set ORT_LIBRARY"));
    let model = PathBuf::from(env::var_os("SILERO_MODEL").expect("set SILERO_MODEL"));
    let (tx, rx) = mpsc::channel();
    let mut config = WorkerConfig::new(runtime, model);
    config.max_batch_size = limit;
    config.max_wait = Duration::from_secs(1);
    let worker = Worker::new(config, move |batch| {
        tx.send(batch).unwrap();
    })
    .unwrap();
    submit(&worker);
    worker.close().unwrap();

    let mut rows = Vec::new();
    let mut batched = false;
    for batch in rx {
        let scores = batch.scores.unwrap();
        assert_eq!(batch.tokens.len(), scores.len());
        batched |= scores.len() > 1;
        rows.extend(batch.tokens.into_iter().zip(scores));
    }
    assert_eq!(batched, limit > 1);
    // Group by call (upper 32 bits), preserving completion order within each call.
    rows.sort_by_key(|(token, _)| token >> 32);
    rows
}

fn send(stream: &Stream, frames: &mut PcmFramer, next: &mut u64, mut pcm: &[u8]) {
    for size in [1, 320, 639, 1920, 317, 640, 2500].into_iter().cycle() {
        if pcm.is_empty() {
            break;
        }
        let (mut chunk, rest) = pcm.split_at(size.min(pcm.len()));
        frames
            .push(&mut chunk, |window| {
                stream.submit(*next, window)?;
                *next += 1;
                Ok::<_, SubmitError>(())
            })
            .unwrap();
        assert!(chunk.is_empty());
        pcm = rest;
    }
}

#[test]
#[ignore = "requires ORT_LIBRARY and SILERO_MODEL"]
fn interleaved_streams_match_single_window_inference() {
    let calls = [audio(593, 24), audio(821, 10), audio(1073, 14)];
    let reference = run(1, |worker| {
        for (id, pcm) in calls.iter().enumerate() {
            let stream = worker.open();
            for (index, window) in pcm.as_chunks::<WINDOW>().0.iter().enumerate() {
                let token = ((id as u64) << 32) | index as u64;
                stream.submit(token, window).unwrap();
            }
        }
    });

    let shared = run(MAX_BATCH, |worker| {
        let ongoing = worker.open();
        let mut frames = PcmFramer::new();
        let mut next = 0;
        // Replace the other call while the ongoing call has half a sample buffered.
        let (first, second) = calls[0].split_at(10 * WINDOW + 317);
        for (id, part) in [(1, first), (2, second)] {
            let start = Barrier::new(2);
            thread::scope(|scope| {
                scope.spawn(|| {
                    let stream = worker.open();
                    let mut frames = PcmFramer::new();
                    let mut token = (id as u64) << 32;
                    start.wait();
                    send(&stream, &mut frames, &mut token, &calls[id]);
                    assert_eq!(frames.finish(), calls[id].as_chunks::<WINDOW>().1);
                });
                start.wait();
                send(&ongoing, &mut frames, &mut next, part);
            });
        }
        assert_eq!(frames.finish(), calls[0].as_chunks::<WINDOW>().1);
    });

    assert_eq!(reference.len(), 48);
    assert_eq!(shared.len(), reference.len());
    for ((token, score), (expected_token, expected)) in shared.into_iter().zip(reference) {
        assert_eq!(token, expected_token);
        assert!(
            (score - expected).abs() <= 1e-6,
            "token {token}: {score} vs {expected}"
        );
    }
}
