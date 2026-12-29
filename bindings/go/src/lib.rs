//! Experimental, private C ABI for native.go. Calls on a handle are serialized
//! by Go. No Go pointers are retained, and no worker thread calls into Go.
use koetaba::metrics::{Telemetry, TelemetryMode};
use koetaba::{Stream, Worker, WorkerConfig};
use std::{
    ffi::{CStr, CString, c_char},
    panic::{AssertUnwindSafe, catch_unwind},
    ptr,
    sync::mpsc,
    time::{Duration, Instant},
};

struct Monitor {
    telemetry: Telemetry,
    pool: String,
}

struct Completion {
    token: u64,
    score: Result<f32, String>,
    finished: Option<Instant>,
}

struct Handle {
    worker: Worker,
    streams: Vec<Stream>,
    results: mpsc::Receiver<Completion>,
}

// Bump this before changing a signature or the ownership contract in loader.h.
#[unsafe(no_mangle)]
extern "C" fn kt_abi_version() -> u32 {
    1
}

// A null return means success. Go copies each error then calls kt_free_error.
fn status(f: impl FnOnce() -> Result<(), String>) -> *mut c_char {
    let message = match catch_unwind(AssertUnwindSafe(f)) {
        Ok(Ok(())) => return ptr::null_mut(),
        Ok(Err(message)) => message,
        Err(_) => "native worker panicked".into(),
    };
    CString::new(message.replace('\0', "?")).unwrap().into_raw()
}

/// Safety: message is an unfreed error returned by this library.
#[unsafe(no_mangle)]
unsafe extern "C" fn kt_free_error(message: *mut c_char) {
    drop(unsafe { CString::from_raw(message) });
}

/// Safety: out is writable and both paths are valid C strings for this call.
#[unsafe(no_mangle)]
unsafe extern "C" fn kt_open(
    out: &mut *mut Handle,
    runtime: *const c_char,
    model: *const c_char,
    streams: usize,
) -> *mut c_char {
    unsafe { open_worker(out, runtime, model, streams, None) }
}

/// Safety: as for kt_open. monitor is disjoint and writable. pool is a valid C string.
#[unsafe(no_mangle)]
unsafe extern "C" fn kt_open_observed(
    out: &mut *mut Handle,
    runtime: *const c_char,
    model: *const c_char,
    streams: usize,
    monitor: &mut *mut Monitor,
    pool: *const c_char,
) -> *mut c_char {
    unsafe { open_worker(out, runtime, model, streams, Some((monitor, pool))) }
}

unsafe fn open_worker(
    out: &mut *mut Handle,
    runtime: *const c_char,
    model: *const c_char,
    streams: usize,
    monitor: Option<(&mut *mut Monitor, *const c_char)>,
) -> *mut c_char {
    status(|| {
        let runtime = unsafe { CStr::from_ptr(runtime) }
            .to_str()
            .map_err(|e| e.to_string())?;
        let model = unsafe { CStr::from_ptr(model) }
            .to_str()
            .map_err(|e| e.to_string())?;
        let (tx, results) = mpsc::channel();
        let mut config = WorkerConfig::new(runtime, model);
        config.max_wait = Duration::from_millis(1);
        if monitor.is_some() {
            config.telemetry = TelemetryMode::Deferred;
        }
        let worker = Worker::new(config, move |batch| {
            let finished = batch.timing.map(|timing| timing.finished);
            for (i, token) in batch.tokens.into_iter().enumerate() {
                let score = batch
                    .scores
                    .as_ref()
                    .map(|scores| scores[i])
                    .map_err(|e| e.to_string());
                let _ = tx.send(Completion {
                    token,
                    score,
                    finished,
                });
            }
        })
        .map_err(|e| e.to_string())?;
        if let Some((slot, name)) = monitor {
            let pool = unsafe { CStr::from_ptr(name) }
                .to_str()
                .map_err(|e| e.to_string())?
                .to_owned();
            let telemetry = worker.telemetry().expect("deferred worker");
            telemetry.prometheus(&pool).map_err(|e| e.to_string())?;
            *slot = Box::into_raw(Box::new(Monitor { telemetry, pool }));
        }
        *out = Box::into_raw(Box::new(Handle {
            streams: (0..streams).map(|_| worker.open()).collect(),
            worker,
            results,
        }));
        Ok(())
    })
}

/// Safety: handle is live and exclusive.
#[unsafe(no_mangle)]
unsafe extern "C" fn kt_replace_stream(handle: &mut Handle, stream: usize) -> *mut c_char {
    status(|| {
        let slot = handle.streams.get_mut(stream).ok_or("unknown stream")?;
        // Accepted jobs own the previous state and retain their original tokens.
        *slot = handle.worker.open();
        if let Some(t) = handle.worker.telemetry() {
            t.reset();
        }
        Ok(())
    })
}

/// Safety: handle is live and exclusive. pcm points to len readable bytes
/// during this call. Stream::submit copies the window before returning.
#[unsafe(no_mangle)]
unsafe extern "C" fn kt_submit(
    handle: &mut Handle,
    stream: usize,
    token: u64,
    pcm: *const u8,
    len: usize,
) -> *mut c_char {
    status(|| {
        let call = handle.streams.get(stream).ok_or("unknown stream")?;
        let pcm = unsafe { std::slice::from_raw_parts(pcm, len) };
        call.submit(token, pcm).map_err(|e| e.to_string())
    })
}

/// Safety: handle is live and exclusive. Outputs are disjoint writable slots.
#[unsafe(no_mangle)]
unsafe extern "C" fn kt_next(
    handle: &mut Handle,
    received: &mut u8,
    token: &mut u64,
    score: &mut f32,
) -> *mut c_char {
    *received = 0;
    status(|| {
        let result = handle.results.recv().map_err(|_| "worker stopped")?;
        if let Some(finished) = result.finished {
            handle
                .worker
                .telemetry()
                .unwrap()
                .delivered(finished.elapsed(), 1);
        }
        *token = result.token;
        // Model errors carry a token, including the valid token zero.
        *received = 1;
        *score = result.score?;
        Ok(())
    })
}

/// Safety: consume a live kt_open handle once, after its final use.
#[unsafe(no_mangle)]
unsafe extern "C" fn kt_close(handle: *mut Handle) -> *mut c_char {
    status(|| {
        let handle = unsafe { Box::from_raw(handle) };
        handle.worker.close().map_err(|e| e.to_string())
    })
}

/// Safety: monitor lives independently of Handle. Free the result with kt_free_error.
#[unsafe(no_mangle)]
unsafe extern "C" fn kt_export(monitor: &Monitor, otlp: u8, data: &mut *mut c_char) -> *mut c_char {
    status(|| {
        let text = if otlp == 0 {
            monitor.telemetry.prometheus(&monitor.pool)
        } else {
            monitor.telemetry.otlp_json(&monitor.pool)
        }
        .map_err(|e| e.to_string())?;
        *data = CString::new(text).map_err(|e| e.to_string())?.into_raw();
        Ok(())
    })
}

/// Safety: monitor is live during this call.
#[unsafe(no_mangle)]
unsafe extern "C" fn kt_reject(monitor: &Monitor) {
    monitor.telemetry.reject();
}

/// Safety: release exactly once, after the final read.
#[unsafe(no_mangle)]
unsafe extern "C" fn kt_free_monitor(monitor: *mut Monitor) {
    drop(unsafe { Box::from_raw(monitor) });
}
