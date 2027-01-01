//! Gather each call's context and two recurrent layers into a dynamic ONNX
//! batch. The model's state layout is [layer, batch, hidden], not call-major.
use crate::{MAX_BATCH, worker::Job};
use ort::{
    environment::Environment,
    logging::LogLevel,
    session::{RunOptions, Session},
    value::TensorRef,
};
use std::{
    error::Error,
    path::{Path, PathBuf},
    sync::Mutex,
};

pub(crate) const HIDDEN: usize = 128;
pub(crate) const MAX_HISTORY: usize = 64;

/// The input that Silero expects at one sample rate, in samples.
#[derive(Clone, Copy)]
pub(crate) struct Rate {
    pub hz: i64,
    pub history: usize,
    pub window: usize,
}

impl Rate {
    pub fn new(hz: u32) -> Option<Self> {
        let (history, window) = match hz {
            8000 => (32, 256),
            16000 => (MAX_HISTORY, 512),
            _ => return None,
        };
        Some(Self {
            hz: hz.into(),
            history,
            window,
        })
    }
}

pub(crate) struct State {
    // The first half is enough at 8 kHz.
    pub tail: [f32; MAX_HISTORY],
    pub layers: [[f32; HIDDEN]; 2],
}

impl Default for State {
    fn default() -> Self {
        Self {
            tail: [0.; MAX_HISTORY],
            layers: [[0.; HIDDEN]; 2],
        }
    }
}

pub(crate) struct Silero {
    session: Session,
    rate: Rate,
    audio: Vec<f32>,
    states: Vec<f32>,
}

impl Silero {
    pub fn load(runtime: &Path, model: &Path, rate: Rate) -> Result<Self, Box<dyn Error>> {
        // ORT allows a single environment per process, even after a pool closes.
        static ENV: Mutex<Option<(PathBuf, Environment)>> = Mutex::new(None);
        // Resolve aliases while preserving the loader's search for bare library names.
        let runtime = runtime
            .canonicalize()
            .unwrap_or_else(|_| runtime.to_owned());
        let env = {
            let mut slot = ENV.lock().unwrap();
            if let Some((loaded, env)) = slot.as_ref() {
                if loaded != &runtime {
                    return Err(format!(
                        "ONNX Runtime already initialized from '{}'. Use a separate process to load '{}'",
                        loaded.display(), runtime.display()
                    ).into());
                }
                env.clone()
            } else {
                // Official runtime builds report usage to Microsoft by default.
                let env = ort::init_from(&runtime)?.with_telemetry(false).build()?;
                *slot = Some((runtime, env.clone()));
                env
            }
        };
        let mut session = Session::builder(&env)?
            .with_intra_threads(1)?
            .with_inter_threads(1)?
            .commit_from_file(model)?;
        if rate.hz == 8000 {
            check_8khz(&mut session)?;
        }
        Ok(Self {
            session,
            rate,
            audio: vec![0.; (rate.history + rate.window) * MAX_BATCH],
            states: vec![0.; 2 * HIDDEN * MAX_BATCH],
        })
    }

    pub fn predict(&mut self, batch: &[Job]) -> Result<Vec<f32>, Box<dyn Error>> {
        let n = batch.len();
        let history = self.rate.history;
        let input = history + self.rate.window;
        let audio = &mut self.audio[..n * input];
        let states = &mut self.states[..n * 2 * HIDDEN];
        for (i, job) in batch.iter().enumerate() {
            let row = &mut audio[i * input..(i + 1) * input];
            let state = job.state.lock().unwrap();
            row[..history].copy_from_slice(&state.tail[..history]);
            for (out, sample) in row[history..].iter_mut().zip(job.pcm.as_chunks::<2>().0) {
                *out = i16::from_le_bytes(*sample) as f32 / 32768.;
            }
            for (layer, src) in state.layers.iter().enumerate() {
                let start = (layer * n + i) * HIDDEN;
                states[start..start + HIDDEN].copy_from_slice(src);
            }
        }
        let outputs = self.session.run(ort::inputs![
            "input" => TensorRef::from_array_view(([n, input], &*audio))?,
            "state" => TensorRef::from_array_view(([2, n, HIDDEN], &*states))?,
            "sr" => TensorRef::from_array_view(((), &[self.rate.hz][..]))?,
        ])?;
        let (_, scores) = outputs
            .get("output")
            .ok_or("missing output")?
            .try_extract_tensor::<f32>()?;
        let (shape, updated) = outputs
            .get("stateN")
            .ok_or("missing stateN")?
            .try_extract_tensor::<f32>()?;
        // Validate the entire batch before advancing any stream's history.
        validate_output(n, scores, shape, updated)?;
        for (i, job) in batch.iter().enumerate() {
            let mut state = job.state.lock().unwrap();
            let end = (i + 1) * input;
            state.tail[..history].copy_from_slice(&audio[end - history..end]);
            for (layer, dst) in state.layers.iter_mut().enumerate() {
                let start = (layer * n + i) * HIDDEN;
                dst.copy_from_slice(&updated[start..start + HIDDEN]);
            }
        }
        Ok(scores.to_vec())
    }
}

/// Some Silero files hold only the 16 kHz model. They fail at 8 kHz, or ignore
/// the rate and return plausible but wrong scores.
fn check_8khz(session: &mut Session) -> Result<(), Box<dyn Error>> {
    const UNSUPPORTED: &str = "This model does not support 8 kHz. Use silero_vad.onnx from a \
        Silero release, or resample the audio to 16 kHz";
    let audio: [f32; 32 + 256] = std::array::from_fn(|i| (i * 37 % 64) as f32 / 64. - 0.5);
    let empty = [0_f32; 2 * HIDDEN];
    // One of the runs may fail as expected, so keep it out of the log.
    let mut options = RunOptions::new()?;
    options.set_log_level(LogLevel::Fatal)?;
    let mut state_at = |hz: i64| -> Result<Vec<f32>, ort::Error> {
        let rate = [hz];
        let inputs = ort::inputs![
            "input" => TensorRef::from_array_view(([1, audio.len()], &audio[..]))?,
            "state" => TensorRef::from_array_view(([2, 1, HIDDEN], &empty[..]))?,
            "sr" => TensorRef::from_array_view(((), &rate[..]))?,
        ];
        let outputs = session.run_with_options(inputs, &options)?;
        let (_, state) = outputs["stateN"].try_extract_tensor::<f32>()?;
        Ok(state.to_vec())
    };
    let state = state_at(8000).map_err(|error| format!("{UNSUPPORTED}: {error}"))?;
    // The 16 kHz model may refuse this length. That also proves a difference.
    if state_at(16000).is_ok_and(|other| other == state) {
        return Err(UNSUPPORTED.into());
    }
    Ok(())
}

fn validate_output(
    n: usize,
    scores: &[f32],
    state_shape: &[i64],
    state: &[f32],
) -> Result<(), Box<dyn Error>> {
    if scores.len() != n || state_shape != [2, n as i64, HIDDEN as i64] {
        return Err("unexpected Silero output dimensions".into());
    }
    if scores.iter().any(|score| !(0.0..=1.0).contains(score)) {
        return Err("Silero returned an invalid probability".into());
    }
    // A stream would keep a broken history and return wrong scores silently.
    if !state.iter().all(|value| value.is_finite()) {
        return Err("Silero returned an invalid state".into());
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reject_the_batch_if_any_score_is_not_a_probability() {
        let shape = [2, 2, HIDDEN as i64];
        validate_output(2, &[0.0, 1.0], &shape, &[0.; 4]).unwrap();
        for invalid in [f32::NAN, f32::INFINITY, -0.1, 1.1] {
            assert!(validate_output(2, &[0.5, invalid], &shape, &[0.; 4]).is_err());
        }
    }

    #[test]
    fn reject_the_batch_if_the_next_state_is_not_finite() {
        // The model can return plausible scores from a broken history.
        let shape = [2, 1, HIDDEN as i64];
        for invalid in [f32::NAN, f32::INFINITY, f32::NEG_INFINITY] {
            assert!(validate_output(1, &[0.5], &shape, &[0., invalid]).is_err());
        }
    }
}
