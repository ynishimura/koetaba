//! Silero without ONNX Runtime. Reads the weights from the same model file and
//! runs the same network: spectrum, four convolutions, LSTM cell and output.
//!
//! Reading the weights takes longer than the arithmetic, as they do not fit the
//! fastest cache. So each layer reads its weights once, in order, and skips those
//! of inputs that are zero. After a ReLU about half of the inputs are zero, and
//! three quarters of those of the LSTM cell. Calls in a batch share each block of
//! weights while it is in the cache. A score never depends on the batch.
//!
//! Computing the spectrum with an FFT instead of the table in the model, and
//! leaving out products with padding, follows silero.blood by Heman10x-NGU:
//! <https://github.com/Heman10x-NGU/silero.blood>. This file shares no code with it.
use crate::{
    MAX_BATCH,
    onnx::{self, Tensor},
    silero::{HIDDEN, MAX_HISTORY, Rate, State},
    worker::Job,
};
use std::{array, error::Error, f64::consts::TAU, fs, path::Path, slice};

const WIDTH: usize = 16;
/// Spectra per window.
const STEPS: usize = 4;

type Block = [f32; WIDTH];

// Keep a row of weights within one cache line.
#[repr(align(64))]
struct Row(Block);

/// A matrix in groups of 64 outputs, four blocks for each input.
struct Matrix {
    inputs: usize,
    rows: Vec<[Row; 4]>,
}

impl Matrix {
    fn new(outputs: usize, inputs: usize, weight: impl Fn(usize, usize) -> f32) -> Self {
        let rows = |at: usize| {
            let (group, input) = (at / inputs, at % inputs);
            let output = |block, i| (group * 4 + block) * WIDTH + i;
            array::from_fn(|block| Row(array::from_fn(|i| weight(output(block, i), input))))
        };
        let rows = (0..outputs / (4 * WIDTH) * inputs).map(rows).collect();
        Self { inputs, rows }
    }

    /// Add one group of this matrix times `x` to `y`, using only some inputs.
    #[inline(always)]
    fn add<const FMA: bool>(
        &self,
        group: usize,
        x: &[f32],
        inputs: impl Iterator<Item = usize>,
        y: &mut [Block; 4],
    ) {
        let rows = &self.rows[group * self.inputs..][..self.inputs];
        // Local sums stay in registers. Starting from zero keeps the low bits.
        let (mut a, mut b) = ([0.; WIDTH], [0.; WIDTH]);
        let (mut c, mut d) = ([0.; WIDTH], [0.; WIDTH]);
        for input in inputs {
            let (rows, x) = (&rows[input], x[input]);
            add_row::<FMA>(&mut a, &rows[0], x);
            add_row::<FMA>(&mut b, &rows[1], x);
            add_row::<FMA>(&mut c, &rows[2], x);
            add_row::<FMA>(&mut d, &rows[3], x);
        }
        for (y, sums) in y.iter_mut().zip([a, b, c, d]) {
            for (y, sum) in y.iter_mut().zip(sums) {
                *y += sum;
            }
        }
    }
}

#[inline(always)]
fn add_row<const FMA: bool>(sums: &mut Block, weights: &Row, x: f32) {
    for (sum, weight) in sums.iter_mut().zip(&weights.0) {
        *sum = madd::<FMA>(*weight, x, *sum);
    }
}

/// The inputs of a layer that are not zero.
struct Active {
    inputs: [u8; HIDDEN],
    count: usize,
}

impl Active {
    #[inline(always)]
    fn new(x: &[f32]) -> Self {
        let (mut inputs, mut count) = ([0; HIDDEN], 0);
        for (input, x) in x.iter().enumerate() {
            inputs[count] = input as u8;
            // Without a branch, which would be hard to predict.
            count += usize::from(*x != 0.);
        }
        Self { inputs, count }
    }

    #[inline(always)]
    fn iter(&self) -> impl Iterator<Item = usize> {
        self.inputs[..self.count]
            .iter()
            .map(|input| usize::from(*input))
    }
}

/// Without hardware support `mul_add` calls a slow library function.
#[inline(always)]
fn madd<const FMA: bool>(a: f32, b: f32, c: f32) -> f32 {
    if FMA { a.mul_add(b, c) } else { a * b + c }
}

/// Ends a layer with a ReLU. The bias comes last: a sum that starts from it,
/// often its largest term, would lose the low bits of all others.
#[inline(always)]
fn activate(y: &mut [Block], bias: &[Block]) {
    for (y, bias) in y.iter_mut().zip(bias) {
        for (y, bias) in y.iter_mut().zip(bias) {
            *y = (*y + bias).max(0.);
        }
    }
}

/// The first convolution. Few of its inputs are zero. The weights of its three
/// taps alternate, so that one pass over them computes all steps.
struct First {
    rows: Vec<[Row; 3]>,
    bias: [Block; HIDDEN / WIDTH],
}

impl First {
    /// Compute one block of the outputs of each step.
    #[inline(always)]
    fn run<const FMA: bool>(&self, block: usize, x: &[Lanes], y: &mut [[Block; 8]; STEPS]) {
        let rows = &self.rows[block * x.len()..][..x.len()];
        let (mut a, mut b) = ([0.; WIDTH], [0.; WIDTH]);
        let (mut c, mut d) = ([0.; WIDTH], [0.; WIDTH]);
        for (x, [before, same, after]) in x.iter().zip(rows) {
            add_row::<FMA>(&mut b, before, x[0]);
            add_row::<FMA>(&mut c, before, x[1]);
            add_row::<FMA>(&mut d, before, x[2]);
            add_row::<FMA>(&mut a, same, x[0]);
            add_row::<FMA>(&mut b, same, x[1]);
            add_row::<FMA>(&mut c, same, x[2]);
            add_row::<FMA>(&mut d, same, x[3]);
            add_row::<FMA>(&mut a, after, x[1]);
            add_row::<FMA>(&mut b, after, x[2]);
            add_row::<FMA>(&mut c, after, x[3]);
        }
        for (y, sums) in y.iter_mut().zip([a, b, c, d]) {
            y[block] = sums;
            activate(&mut y[block..=block], &self.bias[block..=block]);
        }
    }
}

/// A convolution with three taps, a padding of one and a ReLU.
struct Conv {
    taps: [Matrix; 3],
    bias: Vec<Block>,
    stride: usize,
}

impl Conv {
    #[inline(always)]
    fn run<const FMA: bool>(&self, x: &[&[f32]], y: &mut [&mut [Block]]) {
        for y in y.iter_mut() {
            y.fill([0.; WIDTH]);
        }
        for (step, x) in x.iter().enumerate() {
            let active = Active::new(x);
            for (tap, matrix) in self.taps.iter().enumerate() {
                // An input meets each tap in another output, if there is one.
                let Some(at) = (step + 1).checked_sub(tap) else {
                    continue;
                };
                if at % self.stride != 0 || at / self.stride >= y.len() {
                    continue;
                }
                let y = y[at / self.stride].as_chunks_mut::<4>().0;
                for (group, y) in y.iter_mut().enumerate() {
                    matrix.add::<FMA>(group, x, active.iter(), y);
                }
            }
        }
        for y in y.iter_mut() {
            activate(y, &self.bias);
        }
    }
}

/// The same value for all `STEPS` spectra of a window.
type Lanes = [f32; STEPS];

/// Real and imaginary parts.
type Bin = [Lanes; 2];

/// Magnitudes of a real Fourier transform, `STEPS` at a time.
struct Spectrum {
    window: Vec<f32>,
    // exp(-i * tau * k / window), for each bin.
    turns: Vec<[f32; 2]>,
}

impl Spectrum {
    fn new(size: usize) -> Self {
        let angle = |k| TAU * k as f64 / size as f64;
        Self {
            window: (0..size)
                .map(|k| (0.5 - 0.5 * angle(k).cos()) as f32)
                .collect(),
            turns: (0..size)
                .map(|k| [angle(k).cos() as f32, -angle(k).sin() as f32])
                .collect(),
        }
    }

    /// The model holds its transform as a table. Compare it with this one.
    fn matches(&self, table: &[f32]) -> bool {
        let size = self.window.len();
        table.iter().enumerate().all(|(i, value)| {
            let (row, k) = (i / size, i % size);
            let (bin, part) = (row % (size / 2 + 1), row / (size / 2 + 1));
            (self.window[k] * self.turns[bin * k % size][part] - value).abs() < 1e-6
        })
    }

    /// Transform half as many complex points, then separate the bins.
    #[inline(always)]
    fn run(&self, audio: &[f32], out: &mut [Lanes]) {
        let size = self.window.len();
        let half = size / 2;
        let bins = half + 1;
        let zero = [[0.; STEPS]; 2];
        let (mut a, mut b) = ([zero; 128], [zero; 128]);
        let (mut x, mut y) = (&mut a[..half], &mut b[..half]);
        for (k, bin) in x.iter_mut().enumerate() {
            for (part, lanes) in bin.iter_mut().enumerate() {
                let at = 2 * k + part;
                for (step, value) in lanes.iter_mut().enumerate() {
                    *value = audio[step * half + at] * self.window[at];
                }
            }
        }
        let (mut points, mut stride) = (half, 1);
        while points >= 4 {
            self.radix4(x, y, points, stride);
            (x, y) = (y, x);
            points /= 4;
            stride *= 4;
        }
        if points == 2 {
            let (low, high) = x.split_at(stride);
            let (sum, difference) = y.split_at_mut(stride);
            for q in 0..stride {
                for part in 0..2 {
                    for i in 0..STEPS {
                        sum[q][part][i] = low[q][part][i] + high[q][part][i];
                        difference[q][part][i] = low[q][part][i] - high[q][part][i];
                    }
                }
            }
            (x, y) = (y, x);
        }
        let _ = y;
        for k in 0..bins {
            let ([zr, zi], [mr, mi]) = (x[k & (half - 1)], x[(half - k) & (half - 1)]);
            let [tr, ti] = self.turns[k];
            for i in 0..STEPS {
                let (er, ei) = (zr[i] + mr[i], zi[i] - mi[i]);
                let (or, oi) = (zi[i] + mi[i], mr[i] - zr[i]);
                let re = er + or * tr - oi * ti;
                let im = ei + or * ti + oi * tr;
                out[k][i] = 0.5 * (re * re + im * im).sqrt();
            }
        }
    }

    /// One pass of a Stockham transform, which needs no reordering.
    #[inline(always)]
    fn radix4(&self, x: &[Bin], y: &mut [Bin], points: usize, stride: usize) {
        let quarter = points / 4 * stride;
        for p in 0..points / 4 {
            // The table turns by half the angle of this transform.
            let [t1, t2, t3] = array::from_fn(|i| self.turns[2 * (i + 1) * p * stride]);
            let from = |i: usize| &x[i * quarter + p * stride..][..stride];
            let (a, b, c, d) = (from(0), from(1), from(2), from(3));
            let (y0, rest) = y[4 * p * stride..][..4 * stride].split_at_mut(stride);
            let (y1, rest) = rest.split_at_mut(stride);
            let (y2, y3) = rest.split_at_mut(stride);
            for q in 0..stride {
                for i in 0..STEPS {
                    let (sr, si) = (a[q][0][i] + c[q][0][i], a[q][1][i] + c[q][1][i]);
                    let (dr, di) = (a[q][0][i] - c[q][0][i], a[q][1][i] - c[q][1][i]);
                    let (tr, ti) = (b[q][0][i] + d[q][0][i], b[q][1][i] + d[q][1][i]);
                    let (jr, ji) = (b[q][1][i] - d[q][1][i], d[q][0][i] - b[q][0][i]);
                    (y0[q][0][i], y0[q][1][i]) = (sr + tr, si + ti);
                    (y1[q][0][i], y1[q][1][i]) = turn(dr + jr, di + ji, t1);
                    (y2[q][0][i], y2[q][1][i]) = turn(sr - tr, si - ti, t2);
                    (y3[q][0][i], y3[q][1][i]) = turn(dr - jr, di - ji, t3);
                }
            }
        }
    }
}

#[inline(always)]
fn turn(re: f32, im: f32, [c, s]: [f32; 2]) -> (f32, f32) {
    (re * c - im * s, re * s + im * c)
}

/// Cephes expf without its special cases. Relative error below 2e-7.
#[inline(always)]
fn exp<const FMA: bool>(x: f32) -> f32 {
    // Adding 1.5 * 2^23 leaves the rounded integer in the low bits.
    const ROUND: f32 = 12_582_912.;
    let x = x.clamp(-87., 88.);
    let shifted = madd::<FMA>(x, std::f32::consts::LOG2_E, ROUND);
    let n = shifted - ROUND;
    let r = madd::<FMA>(n, -0.693_359_4, x);
    let r = madd::<FMA>(n, 2.121_944_4e-4, r);
    let mut y = 1.987_569_1e-4;
    for c in [
        1.398_2e-3,
        8.333_452e-3,
        4.166_579_6e-2,
        0.166_666_65,
        0.5,
        1.,
        1.,
    ] {
        y = madd::<FMA>(y, r, c);
    }
    let exponent = shifted
        .to_bits()
        .wrapping_sub(ROUND.to_bits())
        .wrapping_add(127);
    y * f32::from_bits(exponent << 23)
}

#[inline(always)]
fn sigmoid<const FMA: bool>(x: f32) -> f32 {
    1. / (1. + exp::<FMA>(-x))
}

#[inline(always)]
fn tanh<const FMA: bool>(x: f32) -> f32 {
    let e = exp::<FMA>(2. * x.clamp(-20., 20.));
    (e - 1.) / (e + 1.)
}

struct Network {
    spectrum: Spectrum,
    first: First,
    second: Conv,
    third: Conv,
    fourth: Conv,
    // Gates in PyTorch's order: input, forget, candidate, output.
    input: Matrix,
    recurrent: Matrix,
    bias: Vec<f32>,
    output: Vec<f32>,
    output_bias: f32,
}

/// The network for one sample rate. Any number of threads can use it at once.
pub(crate) struct Native {
    rate: Rate,
    network: Network,
}

/// What the layers hand over for one window.
#[derive(Clone)]
struct Work {
    spectra: [Lanes; 129],
    first: [[Block; HIDDEN / WIDTH]; STEPS],
    encoded: [Block; HIDDEN / WIDTH],
    gates: [[Block; 4]; 4 * HIDDEN / 64],
    layers: [[f32; HIDDEN]; 2],
    score: f32,
}

impl Work {
    fn new() -> Self {
        Self {
            spectra: [[0.; STEPS]; _],
            first: [[[0.; WIDTH]; _]; _],
            encoded: [[0.; WIDTH]; _],
            gates: [[[0.; WIDTH]; 4]; _],
            layers: [[0.; HIDDEN]; 2],
            score: 0.,
        }
    }
}

impl Native {
    pub fn load(model: &Path, rate: Rate) -> Result<Self, Box<dyn Error>> {
        let file = fs::read(model)
            .map_err(|error| format!("Load model from {} failed: {error}", model.display()))?;
        let graphs = onnx::graphs(&file).ok_or("This file is not an ONNX model")?;
        let network = graphs
            .iter()
            .find_map(|graph| Network::new(graph, rate.window / 2))
            .ok_or_else(|| {
                format!(
                    "The native backend found no Silero network for {} Hz in this model. \
                     Use silero_vad.onnx from a Silero release",
                    rate.hz
                )
            })?;
        Ok(Self { rate, network })
    }

    /// Score one window on the calling thread.
    pub fn score(&self, state: &mut State, pcm: &[u8]) -> f32 {
        let mut work = Work::new();
        self.start(state, pcm, &mut work);
        self.network.run(slice::from_mut(&mut work));
        state.layers = work.layers;
        work.score
    }

    /// Score a window of each of several calls.
    pub fn predict(&self, batch: &[Job]) -> Vec<f32> {
        let mut works = vec![Work::new(); batch.len()];
        for (job, work) in batch.iter().zip(&mut works) {
            self.start(&mut job.state.lock().unwrap(), &job.pcm, work);
        }
        self.network.run(&mut works);
        for (job, work) in batch.iter().zip(&works) {
            job.state.lock().unwrap().layers = work.layers;
        }
        works.iter().map(|work| work.score).collect()
    }

    fn start(&self, state: &mut State, pcm: &[u8], work: &mut Work) {
        let Rate {
            history, window, ..
        } = self.rate;
        let mut audio = [0.; 2 * MAX_HISTORY + 512];
        let audio = &mut audio[..2 * history + window];
        audio[..history].copy_from_slice(&state.tail[..history]);
        for (out, sample) in audio[history..].iter_mut().zip(pcm.as_chunks::<2>().0) {
            *out = i16::from_le_bytes(*sample) as f32 / 32768.;
        }
        let end = history + window;
        // Mirror the end, without repeating the last sample.
        for k in 0..history {
            audio[end + k] = audio[end - 2 - k];
        }
        state.tail[..history].copy_from_slice(&audio[window..end]);
        self.network.spectrum.run(audio, &mut work.spectra);
        work.layers = state.layers;
    }
}

impl Network {
    /// Returns `None` if the graph holds another network, or this one for a
    /// Fourier transform of another size.
    fn new(graph: &[Tensor], size: usize) -> Option<Self> {
        let bins = size / 2 + 1;
        let table = [2 * bins as u64, 1, size as u64];
        let suffix = "stft.forward_basis_buffer";
        let spectra = graph
            .iter()
            .find(|tensor| tensor.shape == table && tensor.name.ends_with(suffix))?;
        let prefix = spectra.name.strip_suffix(suffix)?;
        let spectrum = Spectrum::new(size);
        let find = |name: &str, shape: &[u64]| {
            let name = format!("{prefix}{name}");
            let tensor = graph.iter().find(|t| t.name == name && t.shape == shape)?;
            let values = tensor.values();
            let complete = values.len() as u64 == shape.iter().product::<u64>();
            (complete && values.iter().all(|value| value.is_finite())).then_some(values)
        };
        if !spectrum.matches(&find(suffix, &table)?) {
            return None;
        }
        let conv = |index: usize, inputs: usize, outputs: usize| {
            let name = format!("encoder.{index}.reparam_conv");
            let shape = [outputs as u64, inputs as u64, 3];
            let weights = find(&format!("{name}.weight"), &shape)?;
            let bias = find(&format!("{name}.bias"), &shape[..1])?;
            let weight = move |tap, output, input| weights[(output * inputs + input) * 3 + tap];
            Some((weight, bias.as_chunks().0.to_vec()))
        };
        let strided = |index, inputs, outputs, stride| {
            let (weight, bias) = conv(index, inputs, outputs)?;
            let taps = array::from_fn(|tap| Matrix::new(outputs, inputs, |o, i| weight(tap, o, i)));
            Some(Conv { taps, bias, stride })
        };
        let (weight, bias) = conv(0, bins, HIDDEN)?;
        let row = |at: usize, tap| {
            let (block, bin) = (at / bins, at % bins);
            Row(array::from_fn(|i| weight(tap, block * WIDTH + i, bin)))
        };
        let first = First {
            rows: (0..HIDDEN / WIDTH * bins)
                .map(|at| array::from_fn(|tap| row(at, tap)))
                .collect(),
            bias: bias.try_into().ok()?,
        };
        let recurrent = |name: &str| {
            let weights = find(name, &[4 * HIDDEN as u64, HIDDEN as u64])?;
            let weight = |output, input| weights[output * HIDDEN + input];
            Some(Matrix::new(4 * HIDDEN, HIDDEN, weight))
        };
        let [a, b] = ["decoder.rnn.bias_ih", "decoder.rnn.bias_hh"]
            .map(|name| find(name, &[4 * HIDDEN as u64]));
        Some(Self {
            first,
            second: strided(1, 128, 64, 2)?,
            third: strided(2, 64, 64, 2)?,
            fourth: strided(3, 64, 128, 1)?,
            input: recurrent("decoder.rnn.weight_ih")?,
            recurrent: recurrent("decoder.rnn.weight_hh")?,
            bias: a?.iter().zip(b?).map(|(a, b)| a + b).collect(),
            output: find("decoder.decoder.2.weight", &[1, HIDDEN as u64, 1])?,
            output_bias: find("decoder.decoder.2.bias", &[1])?[0],
            spectrum,
        })
    }

    fn run(&self, works: &mut [Work]) {
        #[cfg(target_arch = "x86_64")]
        {
            #[target_feature(enable = "avx2,fma")]
            fn fused(network: &Network, works: &mut [Work]) {
                network.forward::<true>(works);
            }
            if is_x86_feature_detected!("avx2") && is_x86_feature_detected!("fma") {
                // SAFETY: this processor has both features.
                #[allow(unsafe_code)]
                return unsafe { fused(self, works) };
            }
        }
        self.forward::<{ cfg!(target_arch = "aarch64") }>(works);
    }

    #[inline(always)]
    fn forward<const FMA: bool>(&self, works: &mut [Work]) {
        let bins = self.spectrum.window.len() / 2 + 1;
        for block in 0..HIDDEN / WIDTH {
            for work in &mut *works {
                let Work { spectra, first, .. } = work;
                self.first.run::<FMA>(block, &spectra[..bins], first);
            }
        }
        for work in &mut *works {
            let [mut a, mut b, mut c] = [[[0.; WIDTH]; 4]; 3];
            let first = work.first.each_ref().map(|step| step.as_flattened());
            self.second.run::<FMA>(&first, &mut [&mut a, &mut b]);
            self.third
                .run::<FMA>(&[a.as_flattened(), b.as_flattened()], &mut [&mut c]);
            self.fourth
                .run::<FMA>(&[c.as_flattened()], &mut [&mut work.encoded]);
            work.gates.as_flattened_mut().fill([0.; WIDTH]);
        }
        let active: [_; MAX_BATCH] = array::from_fn(|call| {
            works
                .get(call)
                .map(|work| Active::new(work.encoded.as_flattened()))
        });
        for group in 0..4 * HIDDEN / 64 {
            for (work, active) in works.iter_mut().zip(active.iter().flatten()) {
                let (encoded, gates) = (work.encoded.as_flattened(), &mut work.gates[group]);
                self.input.add::<FMA>(group, encoded, active.iter(), gates);
                self.recurrent
                    .add::<FMA>(group, &work.layers[0], 0..HIDDEN, gates);
            }
        }
        for work in works {
            let gates = work.gates.as_flattened_mut().as_flattened_mut();
            for (gate, bias) in gates.iter_mut().zip(&self.bias) {
                *gate += bias;
            }
            let [input, forget, candidate, output] = gates.as_chunks::<HIDDEN>().0 else {
                unreachable!()
            };
            let [hidden, cell] = &mut work.layers;
            for i in 0..HIDDEN {
                cell[i] = sigmoid::<FMA>(forget[i]) * cell[i]
                    + sigmoid::<FMA>(input[i]) * tanh::<FMA>(candidate[i]);
                hidden[i] = sigmoid::<FMA>(output[i]) * tanh::<FMA>(cell[i]);
            }
            let mut sum = self.output_bias;
            for (value, weight) in hidden.iter().zip(&self.output) {
                sum += value.max(0.) * weight;
            }
            work.score = sigmoid::<FMA>(sum);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Random weights under the names and shapes of a Silero file.
    fn weights(size: usize, seed: u64) -> Vec<(&'static str, Vec<u64>, Vec<f32>)> {
        let mut random = crate::random(seed);
        let bins = size as u64 / 2 + 1;
        let spectrum = Spectrum::new(size);
        let table = (0..2 * bins as usize * size).map(|i| {
            let (row, k) = (i / size, i % size);
            let (bin, part) = (row % bins as usize, row / bins as usize);
            spectrum.window[k] * spectrum.turns[bin * k % size][part]
        });
        let mut all = vec![(
            "16k/stft.forward_basis_buffer",
            vec![2 * bins, 1, size as u64],
            table.collect(),
        )];
        for (name, shape) in [
            ("16k/encoder.0.reparam_conv.weight", vec![128, bins, 3]),
            ("16k/encoder.0.reparam_conv.bias", vec![128]),
            ("16k/encoder.1.reparam_conv.weight", vec![64, 128, 3]),
            ("16k/encoder.1.reparam_conv.bias", vec![64]),
            ("16k/encoder.2.reparam_conv.weight", vec![64, 64, 3]),
            ("16k/encoder.2.reparam_conv.bias", vec![64]),
            ("16k/encoder.3.reparam_conv.weight", vec![128, 64, 3]),
            ("16k/encoder.3.reparam_conv.bias", vec![128]),
            ("16k/decoder.rnn.weight_ih", vec![512, 128]),
            ("16k/decoder.rnn.weight_hh", vec![512, 128]),
            ("16k/decoder.rnn.bias_ih", vec![512]),
            ("16k/decoder.rnn.bias_hh", vec![512]),
            ("16k/decoder.decoder.2.weight", vec![1, 128, 1]),
            ("16k/decoder.decoder.2.bias", vec![1]),
        ] {
            let count: u64 = shape.iter().product();
            let values = (0..count).map(|_| random(2001) as f32 / 1e4 - 0.1);
            all.push((name, shape, values.collect()));
        }
        all
    }

    fn load(weights: &[(&'static str, Vec<u64>, Vec<f32>)], size: usize) -> Option<Network> {
        let raw: Vec<Vec<u8>> = weights
            .iter()
            .map(|(.., values)| values.iter().flat_map(|v| v.to_le_bytes()).collect())
            .collect();
        let tensors = weights.iter().zip(&raw).map(|((name, shape, _), raw)| {
            let shape = shape.clone();
            Tensor { name, shape, raw }
        });
        Network::new(&tensors.collect::<Vec<_>>(), size)
    }

    /// The network as its definition reads, in double precision.
    struct Reference<'a> {
        weights: &'a [(&'static str, Vec<u64>, Vec<f32>)],
        size: usize,
        hidden: Vec<f64>,
        cell: Vec<f64>,
    }

    impl Reference<'_> {
        fn weight(&self, index: usize, at: usize) -> f64 {
            self.weights[index].2[at].into()
        }

        fn score(&mut self, audio: &[f32]) -> f64 {
            let bins = self.size / 2 + 1;
            let mut steps: Vec<Vec<f64>> = (0..STEPS)
                .map(|step| {
                    let part = |row: usize| -> f64 {
                        let at = |k| f64::from(audio[step * self.size / 2 + k]);
                        (0..self.size)
                            .map(|k| self.weight(0, row * self.size + k) * at(k))
                            .sum()
                    };
                    (0..bins)
                        .map(|bin| part(bin).hypot(part(bins + bin)))
                        .collect()
                })
                .collect();
            for (layer, stride) in [1, 2, 2, 1].into_iter().enumerate() {
                let (inputs, outputs) = (steps[0].len(), self.weights[2 * layer + 2].2.len());
                let value = |step: usize, output: usize| {
                    let mut sum = self.weight(2 * layer + 2, output);
                    for tap in 0..3 {
                        let Some(x) = (step + tap).checked_sub(1).and_then(|at| steps.get(at))
                        else {
                            continue;
                        };
                        for (input, x) in x.iter().enumerate() {
                            let at = (output * inputs + input) * 3 + tap;
                            sum += self.weight(2 * layer + 1, at) * x;
                        }
                    }
                    sum.max(0.)
                };
                steps = (0..steps.len())
                    .step_by(stride)
                    .map(|step| (0..outputs).map(|output| value(step, output)).collect())
                    .collect();
            }
            let gate = |index: usize| -> f64 {
                let products = (0..HIDDEN).map(|k| {
                    self.weight(9, index * HIDDEN + k) * steps[0][k]
                        + self.weight(10, index * HIDDEN + k) * self.hidden[k]
                });
                products.sum::<f64>() + self.weight(11, index) + self.weight(12, index)
            };
            let gates: Vec<f64> = (0..4 * HIDDEN).map(gate).collect();
            let sigmoid = |x: f64| 1. / (1. + (-x).exp());
            let mut score = self.weight(14, 0);
            for i in 0..HIDDEN {
                self.cell[i] = sigmoid(gates[HIDDEN + i]) * self.cell[i]
                    + sigmoid(gates[i]) * gates[2 * HIDDEN + i].tanh();
                self.hidden[i] = sigmoid(gates[3 * HIDDEN + i]) * self.cell[i].tanh();
                score += self.hidden[i].max(0.) * self.weight(13, i);
            }
            sigmoid(score)
        }
    }

    #[test]
    fn every_batch_size_matches_the_definition() {
        for size in [256, 128] {
            let weights = weights(size, size as u64);
            let network = load(&weights, size).unwrap();
            let mut calls: Vec<_> = (0..MAX_BATCH)
                .map(|_| Reference {
                    weights: &weights,
                    size,
                    hidden: vec![0.; HIDDEN],
                    cell: vec![0.; HIDDEN],
                })
                .collect();
            let mut random = crate::random(7);
            let mut works = vec![Work::new(); MAX_BATCH];
            for count in (1..=MAX_BATCH).chain([3, 1, 8]) {
                let mut expected = [0.; MAX_BATCH];
                for (call, expected) in expected[..count].iter_mut().enumerate() {
                    let samples = size / 2 * (STEPS + 1);
                    let level = [0., 1e-4, 0.1, 1.][call % 4];
                    let audio: Vec<f32> = (0..samples)
                        .map(|_| (random(65536) as f32 / 32768. - 1.) * level)
                        .collect();
                    network.spectrum.run(&audio, &mut works[call].spectra);
                    *expected = calls[call].score(&audio);
                }
                network.run(&mut works[..count]);
                for (call, expected) in expected[..count].iter().enumerate() {
                    let gap = (f64::from(works[call].score) - expected).abs();
                    assert!(
                        gap < 1e-6,
                        "{size}: call {call} of {count} is off by {gap:e}"
                    );
                }
            }
        }
    }

    #[test]
    fn reject_another_network() {
        let complete = weights(256, 1);
        assert!(load(&complete, 256).is_some());
        assert!(load(&complete, 128).is_none());
        for index in 0..complete.len() {
            let mut missing = complete.clone();
            missing.remove(index);
            assert!(
                load(&missing, 256).is_none(),
                "without {}",
                complete[index].0
            );
            let mut broken = complete.clone();
            broken[index].2[0] = f32::NAN;
            assert!(load(&broken, 256).is_none(), "NaN in {}", complete[index].0);
        }
        let mut other = complete;
        other[0].2[300] += 1e-3; // Not a Fourier transform with a Hann window.
        assert!(load(&other, 256).is_none());
    }

    fn check_activations<const FMA: bool>() {
        for i in -4000..=4000 {
            let x = i as f32 / 40.;
            let exact = f64::from(x);
            let gap = |y: f32, exact: f64| (f64::from(y) - exact).abs();
            let logistic = 1. / (1. + (-exact).exp());
            assert!(gap(sigmoid::<FMA>(x), logistic) < 2e-7, "{x}");
            assert!(gap(tanh::<FMA>(x), exact.tanh()) < 2e-7, "{x}");
        }
        for x in [f32::MAX, f32::INFINITY] {
            assert!(sigmoid::<FMA>(x) == 1. && sigmoid::<FMA>(-x) < 1e-37);
            assert!(tanh::<FMA>(x) == 1. && tanh::<FMA>(-x) == -1.);
        }
    }

    #[test]
    fn activations_stay_close_to_the_exact_functions() {
        check_activations::<false>();
        check_activations::<true>();
    }
}
