//! Loudness of the latest 400 ms, as Pipecat measures it: ITU-R BS.1770 with
//! one gating block whose filters start from rest.
//!
//! Filtering 400 ms again for every 32 ms window would cost more than the
//! inference. The filters are linear, so their output is the sum of two parts:
//! the response to the audio of a slice alone, and the decay of the state that
//! the slice starts with. Each slice is filtered once, from rest. Its summary is
//! enough to add up the energy of any run of slices, without an approximation.
use std::{array, f64::consts::PI, iter, sync::OnceLock};

/// Slices in 400 ms. A window of 32 ms has two.
const SLICES: usize = 25;
const MAX_SLICE: usize = 256;

type Vector = [f64; 4];
type Lanes = [f64; 2];

/// A slice filtered from rest.
#[derive(Clone, Copy, Default)]
struct Slice {
    energy: f64,
    /// Products of the output and the decay of each part of the state.
    cross: Vector,
    /// The state after the slice.
    state: Vector,
}

/// The two filters of BS.1770 in series: a shelf and a high pass.
struct Filter {
    b: [f64; 3],
    a: [f64; 2],
    c: [f64; 2],
}

impl Filter {
    /// The coefficients of libebur128 and libloudness.
    fn new(rate: f64) -> Self {
        let k = (PI * 1_681.974_450_955_533 / rate).tan();
        let (q, high) = (
            0.707_175_236_955_419_6,
            10f64.powf(3.999_843_853_973_347 / 20.),
        );
        let band = high.powf(0.499_666_774_154_541_6);
        let a0 = 1. + k / q + k * k;
        let b = [
            (high + band * k / q + k * k) / a0,
            2. * (k * k - high) / a0,
            (high - band * k / q + k * k) / a0,
        ];
        let a = [2. * (k * k - 1.) / a0, (1. - k / q + k * k) / a0];
        let (k, q) = (
            (PI * 38.135_470_876_024_44 / rate).tan(),
            0.500_327_037_323_877_3,
        );
        let a0 = 1. + k / q + k * k;
        let c = [2. * (k * k - 1.) / a0, (1. - k / q + k * k) / a0];
        Self { b, a, c }
    }

    /// Filter one sample in each lane.
    #[inline(always)]
    fn step(&self, [p, q, r, s]: &mut [Lanes; 4], x: Lanes) -> Lanes {
        let ([b0, b1, b2], [a1, a2], [c1, c2]) = (self.b, self.a, self.c);
        array::from_fn(|i| {
            let u = b0 * x[i] + p[i];
            p[i] = (b1 * x[i] + q[i]) - a1 * u;
            q[i] = b2 * x[i] - a2 * u;
            let y = u + r[i];
            r[i] = (s[i] - 2. * u) - c1 * y;
            s[i] = u - c2 * y;
            y
        })
    }
}

/// What all calls at one sample rate share.
struct Meter {
    filter: Filter,
    /// Output `n` samples after each part of the state was one.
    decay: Vec<Vector>,
    /// Products of these outputs, summed over a slice.
    energy: [Vector; 4],
    /// The state after a slice of silence, for each part of the state.
    carry: [Vector; 4],
}

impl Meter {
    fn shared(rate: u32) -> &'static Self {
        static METERS: [OnceLock<Meter>; 2] = [const { OnceLock::new() }; 2];
        METERS[usize::from(rate == 16000)].get_or_init(|| Self::new(rate))
    }

    fn new(rate: u32) -> Self {
        let filter = Filter::new(rate.into());
        let slice = rate as usize * 2 / 5 / SLICES;
        let mut decay = vec![[0.; 4]; slice];
        let mut carry = [[0.; 4]; 4];
        for part in 0..4 {
            let mut state = [[0.; 2]; 4];
            state[part][0] = 1.;
            for out in &mut decay {
                out[part] = filter.step(&mut state, [0.; 2])[0];
            }
            carry[part] = state.map(|lanes| lanes[0]);
        }
        let product = |i: usize, j: usize| decay.iter().map(|out| out[i] * out[j]).sum();
        let energy = array::from_fn(|i| array::from_fn(|j| product(i, j)));
        Self {
            filter,
            decay,
            energy,
            carry,
        }
    }

    /// Filter the two halves of a window at the same time.
    fn slices(&self, pcm: &[u8]) -> [Slice; 2] {
        let (first, second) = pcm.as_chunks::<2>().0.split_at(self.decay.len());
        let sample = |bytes: &[u8; 2]| f64::from(i16::from_le_bytes(*bytes)) / 32768.;
        let mut state = [[0.; 2]; 4];
        let mut out = [[0.; 2]; MAX_SLICE];
        for ((out, a), b) in out.iter_mut().zip(first).zip(second) {
            *out = self.filter.step(&mut state, [sample(a), sample(b)]);
        }
        let mut energy = [0.; 2];
        let mut cross = [[0.; 4]; 2];
        for (out, decay) in out.iter().zip(&self.decay) {
            for lane in 0..2 {
                energy[lane] += out[lane] * out[lane];
                for part in 0..4 {
                    cross[lane][part] += out[lane] * decay[part];
                }
            }
        }
        array::from_fn(|lane| Slice {
            energy: energy[lane],
            cross: cross[lane],
            state: state.map(|lanes| lanes[lane]),
        })
    }
}

/// The rolling 400 ms of one call.
pub(super) struct Volume {
    meter: &'static Meter,
    slices: [Slice; SLICES],
    /// Slices so far. The next one replaces the oldest.
    count: usize,
}

impl Volume {
    pub fn new(rate: u32) -> Self {
        Self {
            meter: Meter::shared(rate),
            slices: [Slice::default(); SLICES],
            count: 0,
        }
    }

    /// Add 32 ms. Returns the volume from 0 to 1, or 0 before the first 400 ms.
    pub fn update(&mut self, pcm: &[u8]) -> f64 {
        let meter = self.meter;
        for slice in meter.slices(pcm) {
            self.slices[self.count % SLICES] = slice;
            self.count += 1;
        }
        if self.count < SLICES {
            return 0.;
        }
        let (new, old) = self.slices.split_at(self.count % SLICES);
        let mut state = [0.; 4];
        let mut total = 0.;
        for slice in iter::chain(old, new) {
            total += slice.energy;
            let mut next = slice.state;
            for i in 0..4 {
                let decay: f64 = (0..4).map(|j| meter.energy[i][j] * state[j]).sum();
                total += state[i] * (2. * slice.cross[i] + decay);
                for (next, carry) in next.iter_mut().zip(&meter.carry[i]) {
                    *next += state[i] * carry;
                }
            }
            state = next;
        }
        volume(total / (SLICES * meter.decay.len()) as f64)
    }
}

/// From the mean square of 400 ms to Pipecat's scale.
fn volume(energy: f64) -> f64 {
    let bin = ((loudness(energy) + 70.) * 10.).floor();
    // Quieter audio does not pass the absolute gate.
    if bin < 0. {
        return 0.;
    }
    // libloudness answers with the middle of a bin of 0.1 LU.
    let middle = 10f64.powf((bin / 10. - 69.95 + 0.691) / 10.);
    ((loudness(middle) + 110.) / 100.).min(1.)
}

fn loudness(energy: f64) -> f64 {
    10. * energy.log10() - 0.691
}

#[cfg(test)]
mod tests {
    use super::*;

    /// The definition: filter all 400 ms from rest.
    fn reference(meter: &Meter, samples: &[i16]) -> f64 {
        let mut state = [[0.; 2]; 4];
        let energy =
            |x: &i16| meter.filter.step(&mut state, [f64::from(*x) / 32768., 0.])[0].powi(2);
        volume(samples.iter().map(energy).sum::<f64>() / samples.len() as f64)
    }

    #[test]
    fn a_rolling_volume_matches_the_whole_filter() {
        for rate in [8000, 16000] {
            let (window, block) = (rate as usize * 4 / 125, rate as usize * 2 / 5);
            let mut noise = 1u32;
            let samples: Vec<i16> = (0..window * 200)
                .map(|n| {
                    noise = noise.wrapping_mul(1_103_515_245).wrapping_add(12345);
                    let noise = (noise >> 16) as i16;
                    // A constant offset, noise that fades, silence and full scale.
                    match n * 4 / (window * 200) {
                        0 => 20000 + noise % 3,
                        1 => noise >> (n / window % 16),
                        2 => 0,
                        _ => [i16::MAX, i16::MIN][n / 20 % 2],
                    }
                })
                .collect();
            let mut volume = Volume::new(rate);
            for (i, pcm) in samples.chunks_exact(window).enumerate() {
                let bytes: Vec<u8> = pcm.iter().flat_map(|x| x.to_le_bytes()).collect();
                let end = (i + 1) * window;
                let expected = end
                    .checked_sub(block)
                    .map_or(0., |start| reference(volume.meter, &samples[start..end]));
                let gap = (volume.update(&bytes) - expected).abs();
                assert!(gap < 1e-12, "{rate} Hz, window {i}: {gap:e}");
            }
        }
    }
}
