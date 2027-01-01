//! Set ORT_LIBRARY and SILERO_MODEL, then run
//! `cargo test --locked -p koetaba --test stream_parity -- --ignored`.

use koetaba::{
    Backend, BatchResult, MAX_BATCH, PcmFramer, Stream, SubmitError, Worker, WorkerConfig,
};
use std::{
    env,
    path::PathBuf,
    sync::{Barrier, mpsc},
    thread,
    time::Duration,
};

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

#[test]
#[ignore = "requires ORT_LIBRARY and SILERO_MODEL"]
fn a_worker_accepts_only_windows_of_its_own_rate() {
    for backend in [Backend::OnnxRuntime, Backend::Native] {
        check_window_size(backend);
    }

    let mut config = WorkerConfig::new("unused", "unused");
    config.sample_rate = 44100;
    let error = Worker::new(config, |_| {}).unwrap_err();
    assert!(error.to_string().contains("8000 or 16000"), "{error}");
}

fn check_window_size(backend: Backend) {
    let telephone = run(backend, 8000, 1, |worker| {
        let wide = open(backend, 16000, 1, |_| {});
        let (call, neighbor) = (worker.open(), wide.open());
        assert_eq!(call.submit(0, &[0; 1024]), Err(SubmitError::WindowSize));
        assert_eq!(neighbor.submit(0, &[0; 512]), Err(SubmitError::WindowSize));
        call.submit(1, &[0; 512]).unwrap();
        neighbor.submit(1, &[0; 1024]).unwrap();
        wide.close().unwrap();
    });
    // The rejected window left no history behind.
    let fresh = run(backend, 8000, 1, |worker| {
        worker.open().submit(1, &[0; 512]).unwrap();
    });
    assert_eq!(telephone, fresh);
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

fn open(
    backend: Backend,
    rate: u32,
    limit: usize,
    complete: impl FnMut(BatchResult) + Send + 'static,
) -> Worker {
    let model = PathBuf::from(env::var_os("SILERO_MODEL").expect("set SILERO_MODEL"));
    let mut config = match backend {
        Backend::Native => WorkerConfig::native(model),
        _ => WorkerConfig::new(env::var_os("ORT_LIBRARY").expect("set ORT_LIBRARY"), model),
    };
    config.sample_rate = rate;
    config.max_batch_size = limit;
    config.max_wait = Duration::from_secs(1);
    Worker::new(config, complete).unwrap()
}

fn run(backend: Backend, rate: u32, limit: usize, submit: impl FnOnce(&Worker)) -> Vec<(u64, f32)> {
    let (tx, rx) = mpsc::channel();
    let worker = open(backend, rate, limit, move |batch| tx.send(batch).unwrap());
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

fn send<const N: usize>(
    stream: &Stream,
    frames: &mut PcmFramer<N>,
    next: &mut u64,
    mut pcm: &[u8],
) {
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
    for backend in [Backend::OnnxRuntime, Backend::Native] {
        check_streams(backend, 16000, PcmFramer::new);
        check_streams(backend, 8000, PcmFramer::new_8khz);
    }
}

fn check_streams<const WINDOW: usize>(
    backend: Backend,
    rate: u32,
    framer: fn() -> PcmFramer<WINDOW>,
) {
    let calls = [audio(593, 24), audio(821, 10), audio(1073, 14)];
    let reference = run(Backend::OnnxRuntime, rate, 1, |worker| {
        for (id, pcm) in calls.iter().enumerate() {
            let stream = worker.open();
            for (index, window) in pcm.as_chunks::<WINDOW>().0.iter().enumerate() {
                let token = ((id as u64) << 32) | index as u64;
                stream.submit(token, window).unwrap();
            }
        }
    });

    let shared = run(backend, rate, MAX_BATCH, |worker| {
        let ongoing = worker.open();
        let mut frames = framer();
        let mut next = 0;
        // Replace the other call while the ongoing call has half a sample buffered.
        let (first, second) = calls[0].split_at(10 * WINDOW + 317);
        for (id, part) in [(1, first), (2, second)] {
            let start = Barrier::new(2);
            thread::scope(|scope| {
                scope.spawn(|| {
                    let stream = worker.open();
                    let mut frames = framer();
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

    assert_eq!(reference.len(), 48 * 1024 / WINDOW);
    assert_eq!(shared.len(), reference.len());
    let tolerance = match backend {
        Backend::Native => 1e-5,
        _ => 1e-6,
    };
    for ((token, score), (expected_token, expected)) in shared.into_iter().zip(reference) {
        assert_eq!(token, expected_token);
        assert!(
            (score - expected).abs() <= tolerance,
            "{backend:?} token {token}: {score} vs {expected}"
        );
    }
}

#[test]
#[ignore = "requires ORT_LIBRARY and SILERO_MODEL"]
fn the_calling_thread_gets_the_score_of_a_batch() {
    check_calling_thread::<1024>(16000);
    check_calling_thread::<512>(8000);

    let worker = open(Backend::OnnxRuntime, 16000, 1, |_| {});
    let refused = worker.open().score(&[0; 1024]);
    assert_eq!(refused, Err(SubmitError::Unsupported));
    worker.close().unwrap();
}

fn check_calling_thread<const WINDOW: usize>(rate: u32) {
    let calls = [audio(593, 24), audio(821, 10), audio(1073, 14)];
    let batched = run(Backend::Native, rate, MAX_BATCH, |worker| {
        let streams = calls.each_ref().map(|_| worker.open());
        for index in 0..24 * 1024 / WINDOW {
            for (id, pcm) in calls.iter().enumerate() {
                if let Some(window) = pcm.as_chunks::<WINDOW>().0.get(index) {
                    let token = ((id as u64) << 32) | index as u64;
                    streams[id].submit(token, window).unwrap();
                }
            }
        }
    });

    let worker = open(Backend::Native, rate, 1, |_| {
        panic!("used the worker thread")
    });
    let score = |pcm: &[u8]| {
        let stream = worker.open();
        assert_eq!(stream.score(&pcm[1..]), Err(SubmitError::WindowSize));
        let windows = pcm.as_chunks::<WINDOW>().0.iter();
        windows
            .map(|window| stream.score(window).unwrap())
            .collect::<Vec<_>>()
    };
    let direct: Vec<_> = thread::scope(|scope| {
        let calls = calls.each_ref().map(|pcm| scope.spawn(|| score(pcm)));
        let scores = calls.into_iter().flat_map(|call| call.join().unwrap());
        scores.collect()
    });
    assert_eq!(
        direct,
        batched.iter().map(|(_, score)| *score).collect::<Vec<_>>()
    );

    let stream = worker.open();
    worker.close().unwrap();
    assert_eq!(stream.score(&[0; WINDOW]), Err(SubmitError::Closed));
}
