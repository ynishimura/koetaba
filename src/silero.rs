//! Gather each call's context and two recurrent layers into a dynamic ONNX
//! batch. The model's state layout is [layer, batch, hidden], not call-major.
use crate::{MAX_BATCH, worker::Job};
use ort::{environment::Environment, session::Session, value::TensorRef};
use std::{
    error::Error,
    path::{Path, PathBuf},
    sync::Mutex,
};

const HIDDEN: usize = 128;
const HISTORY: usize = 64;
const INPUT: usize = HISTORY + 512;

pub(crate) struct State {
    pub tail: [f32; HISTORY],
    layers: [[f32; HIDDEN]; 2],
}

impl Default for State {
    fn default() -> Self {
        Self {
            tail: [0.; HISTORY],
            layers: [[0.; HIDDEN]; 2],
        }
    }
}

pub(crate) struct Silero {
    session: Session,
    audio: Vec<f32>,
    states: Vec<f32>,
}

impl Silero {
    pub fn load(runtime: &Path, model: &Path) -> Result<Self, Box<dyn Error>> {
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
        let session = Session::builder(&env)?
            .with_intra_threads(1)?
            .with_inter_threads(1)?
            .commit_from_file(model)?;
        Ok(Self {
            session,
            audio: vec![0.; INPUT * MAX_BATCH],
            states: vec![0.; 2 * HIDDEN * MAX_BATCH],
        })
    }

    pub fn predict(&mut self, batch: &[Job]) -> Result<Vec<f32>, Box<dyn Error>> {
        let n = batch.len();
        let audio = &mut self.audio[..n * INPUT];
        let states = &mut self.states[..n * 2 * HIDDEN];
        for (i, job) in batch.iter().enumerate() {
            let row = &mut audio[i * INPUT..(i + 1) * INPUT];
            let state = job.state.lock().unwrap();
            row[..HISTORY].copy_from_slice(&state.tail);
            for (out, sample) in row[HISTORY..].iter_mut().zip(job.pcm.as_chunks::<2>().0) {
                *out = i16::from_le_bytes(*sample) as f32 / 32768.;
            }
            for (layer, src) in state.layers.iter().enumerate() {
                let start = (layer * n + i) * HIDDEN;
                states[start..start + HIDDEN].copy_from_slice(src);
            }
        }
        let outputs = self.session.run(ort::inputs![
            "input" => TensorRef::from_array_view(([n, INPUT], &*audio))?,
            "state" => TensorRef::from_array_view(([2, n, HIDDEN], &*states))?,
            "sr" => TensorRef::from_array_view(((), &[16000_i64][..]))?,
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
            let end = (i + 1) * INPUT;
            state.tail.copy_from_slice(&audio[end - HISTORY..end]);
            for (layer, dst) in state.layers.iter_mut().enumerate() {
                let start = (layer * n + i) * HIDDEN;
                dst.copy_from_slice(&updated[start..start + HIDDEN]);
            }
        }
        Ok(scores.to_vec())
    }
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
