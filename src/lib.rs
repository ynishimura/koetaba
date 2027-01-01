//! Shared inference and FIFO scheduling for stateful Silero voice activity detection.
//!
//! Open one [`Stream`] per call on a shared [`Worker`]. Submit mono 16 kHz
//! PCM16LE as 512-sample windows, or 8 kHz as 256-sample windows after
//! setting [`WorkerConfig::sample_rate`]. For arbitrary chunk sizes, keep one
//! [`PcmFramer`] per call. Each accepted token identifies one window in a
//! [`BatchResult`], including completions that arrive after hangup.
//!
//! ```no_run
//! use koetaba::{Worker, WorkerConfig};
//! use std::{path::Path, sync::mpsc};
//!
//! # fn run(runtime: &Path, model: &Path) -> Result<(), Box<dyn std::error::Error>> {
//! let (tx, rx) = mpsc::channel();
//! let worker = Worker::new(WorkerConfig::new(runtime, model), move |batch| {
//!     // Keep the inference thread free to serve the next batch.
//!     let _ = tx.send(batch);
//! })?;
//! let call = worker.open();
//! call.submit(42, &[0; 1024])?;
//! worker.close()?; // drain accepted work before exiting
//! for batch in rx {
//!     for (token, score) in batch.tokens.into_iter().zip(batch.scores?) {
//!         println!("window {token}: {score}");
//!     }
//! }
//! # Ok(())
//! # }
//! ```

#![deny(unsafe_code)]
#![warn(missing_docs)]

/// Maximum number of distinct streams to process in one inference call.
pub const MAX_BATCH: usize = 8;

mod adaptive;
mod error;
mod framing;
pub mod metrics;
mod native;
mod onnx;
mod silero;
mod worker;
pub use adaptive::{BatchReason, Batching};
pub use error::{Error, SubmitError};
pub use framing::PcmFramer;
pub use worker::{Backend, BatchResult, Stream, Worker, WorkerConfig, WorkerStats};

// A repeatable xorshift generator. Each call returns a number below its bound.
#[cfg(test)]
fn random(seed: u64) -> impl FnMut(usize) -> usize {
    let mut x = seed.wrapping_mul(0x9E37_79B9_7F4A_7C15) | 1;
    move |bound| {
        x ^= x << 13;
        x ^= x >> 7;
        x ^= x << 17;
        (x >> 32) as usize % bound
    }
}

#[test]
fn debug_output_contains_no_call_audio() {
    let mut framer = PcmFramer::new();
    framer
        .push(&mut &[77; 100][..], |_| Ok::<_, ()>(()))
        .unwrap();
    assert_eq!(format!("{framer:?}"), "PcmFramer { buffered: 100, .. }");
}

// Compile the Rust example in the readme.
#[cfg(doctest)]
#[doc = include_str!("../README.md")]
struct Readme;
