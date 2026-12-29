"""Speech-like audio made from arithmetic, the same on every machine.

Silero hears a voice that glides through vowels. No recording is needed.
"""

import math
from array import array

RATE = 8000
_VOWEL = RATE * 160 // 1000  # samples
# Frequency and bandwidth in Hz of each resonance of the vocal tract.
_VOWELS = {
    "a": ((750, 90), (1200, 110), (2500, 160), (3400, 250)),
    "i": ((300, 60), (2250, 120), (3000, 180), (3500, 250)),
    "u": ((350, 70), (1250, 110), (2250, 160), (3300, 250)),
    "e": ((480, 70), (1900, 120), (2500, 160), (3500, 250)),
    "o": ((480, 80), (850, 90), (2500, 160), (3300, 250)),
}


def _resonator(frequency, bandwidth):
    # Math libraries can differ in the last digit, so round the constants.
    radius = math.exp(-math.pi * bandwidth / RATE)
    b = round(2 * radius * math.cos(2 * math.pi * frequency / RATE), 6)
    c = round(-radius * radius, 6)
    return 1 - b - c, b, c


def _glottis(phase):
    """Air flow while the vocal folds open, close and stay closed."""
    if phase < 0.4:
        x = phase / 0.4
        return x * x * (3 - 2 * x)
    if phase < 0.56:
        x = (phase - 0.4) / 0.16
        return 1 - x * x
    return 0.0


def speech(vowels="oaieouaieaou"):
    """Return mono 16-bit samples at 8 kHz."""
    total = _VOWEL * len(vowels)
    history = [[0.0, 0.0] for _ in range(4)]
    samples = []
    phase = flow = 0.0
    noise = 1
    for n in range(total):
        vowel, at = divmod(n, _VOWEL)
        if n % 40 == 0:
            glide = min(1.0, at / (0.4 * _VOWEL))
            before, after = (_VOWELS[vowels[max(0, v)]] for v in (vowel - 1, vowel))
            filters = [
                _resonator(*(p + (q - p) * glide for p, q in zip(a, b, strict=True)))
                for a, b in zip(before, after, strict=True)
            ]
        pitch = 118 * (1.18 - 0.36 * n / total) * (0.95 + 0.025 * (vowel * 7 % 5))
        phase = (phase + pitch / RATE) % 1
        previous, flow = flow, _glottis(phase)
        noise = (noise * 1103515245 + 12345) % 2**31
        x = flow - previous + (noise / 2**31 - 0.5) * 0.004
        for (a, b, c), y in zip(filters, history, strict=True):
            x = a * x + b * y[0] + c * y[1]
            y[1], y[0] = y[0], x
        # Fade at both ends and dip between vowels.
        edge = min(1.0, min(at, _VOWEL - 1 - at) / (0.15 * _VOWEL))
        ends = min(1.0, min(n, total - 1 - n) / (0.3 * _VOWEL))
        samples.append(x * (0.45 + 0.55 * edge) * ends)
    peak = max(map(abs, samples))
    return array("h", (round(22000 * x / peak) for x in samples))


def mulaw(samples):
    """Encode as G.711, the format of telephone calls."""
    encoded = bytearray()
    for sample in samples:
        size = min(abs(sample), 32635) + 132
        exponent = size.bit_length() - 8
        code = exponent << 4 | (size >> (exponent + 3)) & 15
        encoded.append(~(code | (128 if sample < 0 else 0)) & 255)
    return bytes(encoded)


def little_endian(samples):
    return b"".join(x.to_bytes(2, "little", signed=True) for x in samples)
