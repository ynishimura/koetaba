//! Silero without ONNX Runtime. Reads the weights from the same model file and
//! runs the same network: spectrum, four convolutions, LSTM cell and output.
//!
//! Every layer is a sum of matrix products. A batch multiplies several columns
//! (time steps and calls) with each block of weights while it is in the cache.
//! No sum depends on the other columns, so a score never depends on the batch.
//!
//! Computing the spectrum with an FFT instead of the table in the model, and
//! leaving out products with padding, follows silero.blood by Heman10x-NGU:
//! <https://github.com/Heman10x-NGU/silero.blood>. This file shares no code with it.
use crate::{
    MAX_BATCH,
    onnx::{self, Tensor},
    silero::{HIDDEN, MAX_HISTORY, Rate},
    worker::Job,
};
use std::{array, error::Error, f64::consts::TAU, fs, path::Path};

const WIDTH: usize = 16;
/// Spectra per window.
const STEPS: usize = 4;
/// Columns multiplied at the same time. More would not fit the registers.
const COLUMNS: usize = 4;

type Block = [f32; WIDTH];

// Keep a row of weights within one cache line.
#[repr(align(64))]
struct Row(Block);

/// A matrix in groups of four panels of `WIDTH` outputs. A group holds the rows
/// of its panels next to each other for each input, in the order of a single
/// window, which reads every weight from a slower cache.
struct Matrix {
    inputs: usize,
    rows: Vec<[Row; 4]>,
}

impl Matrix {
    fn new(outputs: usize, inputs: usize, weight: impl Fn(usize, usize) -> f32) -> Self {
        let rows = |at: usize| {
            let (group, input) = (at / inputs, at % inputs);
            let output = |p, i| (group * 4 + p) * WIDTH + i;
            array::from_fn(|p| Row(array::from_fn(|i| weight(output(p, i), input))))
        };
        let rows = (0..outputs / (4 * WIDTH) * inputs).map(rows).collect();
        Self { inputs, rows }
    }

    fn panels(&self) -> usize {
        self.rows.len() / self.inputs * 4
    }

    /// Add this matrix times column `from` of `x` to column `to` of `y`.
    #[inline(always)]
    fn add<const FMA: bool>(&self, columns: &[(usize, usize)], x: &[f32], y: &mut [Block]) {
        let panels = self.panels();
        match columns {
            // Too few columns to keep the processor busy. Add more panels.
            [_] => {
                for panel in (0..panels).step_by(4) {
                    self.block::<FMA, 1, 4>(panel, columns, x, y);
                }
            }
            [_, _] => {
                for panel in (0..panels).step_by(2) {
                    self.block::<FMA, 2, 2>(panel, columns, x, y);
                }
            }
            _ => {
                for panel in 0..panels {
                    for group in columns.chunks(COLUMNS) {
                        match group.len() {
                            4 => self.block::<FMA, 4, 1>(panel, group, x, y),
                            3 => self.block::<FMA, 3, 1>(panel, group, x, y),
                            2 => self.block::<FMA, 2, 1>(panel, group, x, y),
                            _ => self.block::<FMA, 1, 1>(panel, group, x, y),
                        }
                    }
                }
            }
        }
    }

    #[inline(always)]
    fn block<const FMA: bool, const C: usize, const P: usize>(
        &self,
        panel: usize,
        columns: &[(usize, usize)],
        x: &[f32],
        y: &mut [Block],
    ) {
        let panels = self.panels();
        let rows = &self.rows[panel / 4 * self.inputs..][..self.inputs];
        let first = panel % 4;
        let x: [&[f32]; C] = array::from_fn(|c| &x[columns[c].0 * self.inputs..][..self.inputs]);
        // Local sums stay in registers. Starting from zero keeps the low bits.
        let mut sums = [[[0.; WIDTH]; P]; C];
        for (input, rows) in rows.iter().enumerate() {
            let rows: &[Row; P] = rows[first..].first_chunk().unwrap();
            for c in 0..C {
                for p in 0..P {
                    for (sum, weight) in sums[c][p].iter_mut().zip(&rows[p].0) {
                        *sum = madd::<FMA>(*weight, x[c][input], *sum);
                    }
                }
            }
        }
        for c in 0..C {
            for p in 0..P {
                let y = &mut y[columns[c].1 * panels + panel + p];
                for (y, sum) in y.iter_mut().zip(&sums[c][p]) {
                    *y += sum;
                }
            }
        }
    }
}

/// Without hardware support `mul_add` calls a slow library function.
#[inline(always)]
fn madd<const FMA: bool>(a: f32, b: f32, c: f32) -> f32 {
    if FMA { a.mul_add(b, c) } else { a * b + c }
}

/// Comes after the products. A sum that starts from the bias, often its largest
/// term, would lose the low bits of all others.
#[inline(always)]
fn add_bias(y: &mut [Block], bias: &[Block]) {
    for column in y.chunks_exact_mut(bias.len()) {
        for (value, bias) in column
            .as_flattened_mut()
            .iter_mut()
            .zip(bias.as_flattened())
        {
            *value += bias;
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
    /// Returns the number of output steps per call.
    #[inline(always)]
    fn run<const FMA: bool>(
        &self,
        calls: usize,
        steps: usize,
        x: &[f32],
        y: &mut [Block],
    ) -> usize {
        let outputs = (steps - 1) / self.stride + 1;
        let y = &mut y[..calls * outputs * self.bias.len()];
        y.fill([0.; WIDTH]);
        for (tap, matrix) in self.taps.iter().enumerate() {
            // Skip the padding, which is always zero.
            let mut columns = [(0, 0); MAX_BATCH * STEPS];
            let mut count = 0;
            for call in 0..calls {
                for output in 0..outputs {
                    let step = output * self.stride + tap;
                    if (1..=steps).contains(&step) {
                        columns[count] = (call * steps + step - 1, call * outputs + output);
                        count += 1;
                    }
                }
            }
            if count > 0 {
                matrix.add::<FMA>(&columns[..count], x, y);
            }
        }
        add_bias(y, &self.bias);
        for value in y.as_flattened_mut() {
            *value = value.max(0.);
        }
        outputs
    }
}

/// Real and imaginary parts of the same bin in all `STEPS` spectra.
type Bin = [[f32; STEPS]; 2];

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
    fn run(&self, audio: &[f32], out: &mut [f32]) {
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
            let ([zr, zi], [mr, mi]) = (x[k % half], x[(half - k) % half]);
            let [tr, ti] = self.turns[k];
            for i in 0..STEPS {
                let (er, ei) = (zr[i] + mr[i], zi[i] - mi[i]);
                let (or, oi) = (zi[i] + mi[i], mr[i] - zr[i]);
                let re = er + or * tr - oi * ti;
                let im = ei + or * ti + oi * tr;
                out[i * bins + k] = 0.5 * (re * re + im * im).sqrt();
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
fn exp(x: f32) -> f32 {
    // Adding 1.5 * 2^23 leaves the rounded integer in the low bits.
    const ROUND: f32 = 12_582_912.;
    let x = x.clamp(-87., 88.);
    let shifted = x * std::f32::consts::LOG2_E + ROUND;
    let n = shifted - ROUND;
    let r = x - n * 0.693_359_4 + n * 2.121_944_4e-4;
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
        y = y * r + c;
    }
    let exponent = shifted
        .to_bits()
        .wrapping_sub(ROUND.to_bits())
        .wrapping_add(127);
    y * f32::from_bits(exponent << 23)
}

#[inline(always)]
fn sigmoid(x: f32) -> f32 {
    1. / (1. + exp(-x))
}

#[inline(always)]
fn tanh(x: f32) -> f32 {
    let e = exp(2. * x.clamp(-20., 20.));
    (e - 1.) / (e + 1.)
}

struct Network {
    spectrum: Spectrum,
    encoder: [Conv; 4],
    // Gates in PyTorch's order: input, forget, candidate, output.
    input: Matrix,
    recurrent: Matrix,
    bias: Vec<Block>,
    output: Vec<f32>,
    output_bias: f32,
}

pub(crate) struct Native {
    rate: Rate,
    network: Network,
    buffers: Buffers,
}

/// Everything a batch writes. Calls follow each other in each buffer.
struct Buffers {
    spectra: [f32; MAX_BATCH * STEPS * 129],
    layers: [[Block; MAX_BATCH * STEPS * 8]; 2],
    gates: [Block; MAX_BATCH * 4 * HIDDEN / WIDTH],
    hidden: [[f32; HIDDEN]; MAX_BATCH],
    cells: [[f32; HIDDEN]; MAX_BATCH],
    scores: [f32; MAX_BATCH],
}

impl Buffers {
    fn new() -> Self {
        Self {
            spectra: [0.; _],
            layers: [[[0.; WIDTH]; _]; 2],
            gates: [[0.; WIDTH]; _],
            hidden: [[0.; HIDDEN]; _],
            cells: [[0.; HIDDEN]; _],
            scores: [0.; _],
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
        Ok(Self {
            rate,
            network,
            buffers: Buffers::new(),
        })
    }

    pub fn predict(&mut self, batch: &[Job]) -> Vec<f32> {
        let Rate {
            history, window, ..
        } = self.rate;
        let bins = window / 4 + 1;
        let buffers = &mut self.buffers;
        for (i, job) in batch.iter().enumerate() {
            let mut state = job.state.lock().unwrap();
            let mut audio = [0.; 2 * MAX_HISTORY + 512];
            let audio = &mut audio[..2 * history + window];
            audio[..history].copy_from_slice(&state.tail[..history]);
            for (out, sample) in audio[history..].iter_mut().zip(job.pcm.as_chunks::<2>().0) {
                *out = i16::from_le_bytes(*sample) as f32 / 32768.;
            }
            let end = history + window;
            // Mirror the end, without repeating the last sample.
            for k in 0..history {
                audio[end + k] = audio[end - 2 - k];
            }
            state.tail[..history].copy_from_slice(&audio[window..end]);
            let spectra = &mut buffers.spectra[i * STEPS * bins..][..STEPS * bins];
            self.network.spectrum.run(audio, spectra);
            [buffers.hidden[i], buffers.cells[i]] = state.layers;
        }
        self.network.run(batch.len(), buffers);
        for (i, job) in batch.iter().enumerate() {
            job.state.lock().unwrap().layers = [buffers.hidden[i], buffers.cells[i]];
        }
        buffers.scores[..batch.len()].to_vec()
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
        let conv = |index: usize, inputs: usize, outputs: usize, stride| {
            let name = format!("encoder.{index}.reparam_conv");
            let weights = find(
                &format!("{name}.weight"),
                &[outputs as u64, inputs as u64, 3],
            )?;
            let bias = find(&format!("{name}.bias"), &[outputs as u64])?;
            Some(Conv {
                taps: array::from_fn(|tap| {
                    Matrix::new(outputs, inputs, |o, i| weights[(o * inputs + i) * 3 + tap])
                }),
                bias: bias.as_chunks().0.to_vec(),
                stride,
            })
        };
        let recurrent = |name: &str| {
            let weights = find(name, &[4 * HIDDEN as u64, HIDDEN as u64])?;
            Some(Matrix::new(4 * HIDDEN, HIDDEN, |o, i| {
                weights[o * HIDDEN + i]
            }))
        };
        let [a, b] = ["decoder.rnn.bias_ih", "decoder.rnn.bias_hh"]
            .map(|name| find(name, &[4 * HIDDEN as u64]));
        let bias: Vec<_> = a?.iter().zip(b?).map(|(a, b)| a + b).collect();
        Some(Self {
            spectrum,
            encoder: [
                conv(0, bins, 128, 1)?,
                conv(1, 128, 64, 2)?,
                conv(2, 64, 64, 2)?,
                conv(3, 64, 128, 1)?,
            ],
            input: recurrent("decoder.rnn.weight_ih")?,
            recurrent: recurrent("decoder.rnn.weight_hh")?,
            bias: bias.as_chunks().0.to_vec(),
            output: find("decoder.decoder.2.weight", &[1, HIDDEN as u64, 1])?,
            output_bias: find("decoder.decoder.2.bias", &[1])?[0],
        })
    }

    fn run(&self, calls: usize, buffers: &mut Buffers) {
        #[cfg(target_arch = "x86_64")]
        {
            #[target_feature(enable = "avx2,fma")]
            fn fused(network: &Network, calls: usize, buffers: &mut Buffers) {
                network.forward::<true>(calls, buffers);
            }
            if is_x86_feature_detected!("avx2") && is_x86_feature_detected!("fma") {
                // SAFETY: this processor has both features.
                #[allow(unsafe_code)]
                return unsafe { fused(self, calls, buffers) };
            }
        }
        self.forward::<{ cfg!(target_arch = "aarch64") }>(calls, buffers);
    }

    #[inline(always)]
    fn forward<const FMA: bool>(&self, calls: usize, buffers: &mut Buffers) {
        let Buffers {
            spectra,
            layers: [odd, even],
            gates,
            hidden,
            cells,
            scores,
        } = buffers;
        let [first, second, third, fourth] = &self.encoder;
        let steps = first.run::<FMA>(calls, STEPS, spectra, odd);
        let steps = second.run::<FMA>(calls, steps, odd.as_flattened(), even);
        let steps = third.run::<FMA>(calls, steps, even.as_flattened(), odd);
        fourth.run::<FMA>(calls, steps, odd.as_flattened(), even);

        let gates = &mut gates[..calls * self.bias.len()];
        gates.fill([0.; WIDTH]);
        let columns: [_; MAX_BATCH] = array::from_fn(|call| (call, call));
        self.input
            .add::<FMA>(&columns[..calls], even.as_flattened(), gates);
        self.recurrent
            .add::<FMA>(&columns[..calls], hidden.as_flattened(), gates);
        add_bias(gates, &self.bias);

        let gates = gates
            .as_flattened()
            .as_chunks::<HIDDEN>()
            .0
            .as_chunks::<4>()
            .0;
        for (call, [input, forget, candidate, output]) in gates.iter().enumerate() {
            let (hidden, cell) = (&mut hidden[call], &mut cells[call]);
            for i in 0..HIDDEN {
                cell[i] = sigmoid(forget[i]) * cell[i] + sigmoid(input[i]) * tanh(candidate[i]);
                hidden[i] = sigmoid(output[i]) * tanh(cell[i]);
            }
            let mut sum = self.output_bias;
            for (value, weight) in hidden.iter().zip(&self.output) {
                sum += value.max(0.) * weight;
            }
            scores[call] = sigmoid(sum);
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
            let mut buffers = Buffers::new();
            for count in (1..=MAX_BATCH).chain([3, 1, 8]) {
                let mut expected = [0.; MAX_BATCH];
                for (call, expected) in expected[..count].iter_mut().enumerate() {
                    let samples = size / 2 * (STEPS + 1);
                    let level = [0., 1e-4, 0.1, 1.][call % 4];
                    let audio: Vec<f32> = (0..samples)
                        .map(|_| (random(65536) as f32 / 32768. - 1.) * level)
                        .collect();
                    let spectra = STEPS * (size / 2 + 1);
                    let out = &mut buffers.spectra[call * spectra..][..spectra];
                    network.spectrum.run(&audio, out);
                    *expected = calls[call].score(&audio);
                }
                network.run(count, &mut buffers);
                for (call, expected) in expected[..count].iter().enumerate() {
                    let gap = (f64::from(buffers.scores[call]) - expected).abs();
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

    #[test]
    fn activations_stay_close_to_the_exact_functions() {
        for i in -4000..=4000 {
            let x = i as f32 / 40.;
            let exact = f64::from(x);
            let gap = |y: f32, exact: f64| (f64::from(y) - exact).abs();
            assert!(gap(sigmoid(x), 1. / (1. + (-exact).exp())) < 2e-7, "{x}");
            assert!(gap(tanh(x), exact.tanh()) < 2e-7, "{x}");
        }
        for x in [f32::MAX, f32::INFINITY] {
            assert!(sigmoid(x) == 1. && sigmoid(-x) < 1e-37);
            assert!(tanh(x) == 1. && tanh(-x) == -1.);
        }
    }
}
