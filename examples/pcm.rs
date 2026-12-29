//! Two independent Silero streams. Pass the native ONNX Runtime library and
//! Silero model as paths. This example has no Python or framework dependency.

use koetaba::{Worker, WorkerConfig};
use std::{env, error::Error, path::PathBuf, sync::mpsc, time::Duration};

fn main() -> Result<(), Box<dyn Error>> {
    let paths: Vec<_> = env::args_os().skip(1).map(PathBuf::from).collect();
    let [runtime, model] = paths.as_slice() else {
        return Err("usage: pcm <onnxruntime-library> <silero-model>".into());
    };
    let (tx, rx) = mpsc::channel();
    let mut config = WorkerConfig::new(runtime, model);
    config.max_wait = Duration::from_millis(1);
    let worker = Worker::new(config, move |batch| {
        // The callback runs on the inference thread. Forward work immediately.
        let _ = tx.send(batch);
    })?;
    let a = worker.open();
    let b = worker.open();
    let silence = [0; 1024]; // 512 little-endian i16 samples at 16 kHz
    a.submit(0, &silence)?;
    b.submit(1, &i16::MAX.to_le_bytes().repeat(512))?;
    a.submit(2, &silence)?;
    worker.close()?; // drain accepted windows

    for batch in rx {
        for (token, probability) in batch.tokens.iter().zip(batch.scores?) {
            println!("{token} {probability}");
        }
    }
    Ok(())
}
