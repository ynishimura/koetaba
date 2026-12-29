"""Check pools at 8 kHz next to pools at 16 kHz, or compare the two paths.

Usage: telephone.py [--compare [ROUNDS] | --voices]

compatibility.py compares the scores, speech states and resets with stock Pipecat
at both rates. --compare replays the same telephone calls through Pipecat's
conversion to 16 kHz and without it. --voices looks for differences in what the
two rates detect in the calls of voices.py, which needs a speech synthesizer.
"""

import asyncio
import json
import random
import statistics
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from koetaba import VadPool

SIZES = {8000: 512, 16000: 1024}  # bytes in 32 ms


def field(number, value):
    """Encode one field of a protocol buffer."""

    def varint(value):
        while value > 127:
            yield value & 127 | 128
            value >>= 7
        yield value

    if isinstance(value, int):
        return bytes([*varint(number << 3), *varint(value)])
    value = value.encode() if isinstance(value, str) else value
    return bytes([*varint(number << 3 | 2), *varint(len(value))]) + value


def model(*, takes_rate):
    """An ONNX file that looks like Silero but never uses the sample rate."""

    def tensor(name, kind, *shape):
        sizes = b"".join(
            field(1, field(1 if isinstance(size, int) else 2, size)) for size in shape
        )
        return field(1, name) + field(2, field(1, field(1, kind) + field(2, sizes)))

    def node(operator, inputs, output, attributes=b""):
        names = b"".join(field(1, name) for name in inputs)
        return field(1, names + field(2, output) + field(4, operator) + attributes)

    axes = field(5, field(1, "axes") + field(20, 7) + field(8, 1))
    graph = (
        node("ReduceMean", ["input"], "mean", axes)
        + node("Sigmoid", ["mean"], "output")
        + node("Add", ["state", "mean"], "stateN")
        + field(2, "stand-in")
        + field(11, tensor("input", 1, "batch", "samples"))
        + field(11, tensor("state", 1, 2, "batch", 128))
        + (field(11, tensor("sr", 7)) if takes_rate else b"")
        + field(12, tensor("output", 1, "batch", 1))
        + field(12, tensor("stateN", 1, 2, "batch", 128))
    )
    return field(1, 8) + field(8, field(1, "") + field(2, 13)) + field(7, graph)


def noise(seed, rate, windows=30):
    source = random.Random(seed)
    # Every third window is silent.
    return [
        source.randbytes(SIZES[rate]) if i % 3 else bytes(SIZES[rate])
        for i in range(windows)
    ]


async def score(stream, windows):
    return [await stream.score(window) for window in windows]


class Telephone(unittest.IsolatedAsyncioTestCase):
    async def test_calls_at_both_rates_do_not_affect_each_other(self):
        # The four calls of a pool always meet in one batch.
        batches = {"max_batch_size": 4, "max_wait_us": 50_000}
        with (
            VadPool(sample_rate=8000, **batches) as phone,
            VadPool(**batches) as wide,
        ):
            pools = {8000: phone, 16000: wide}
            calls = [(rate, seed) for rate in pools for seed in range(4)]
            together = await asyncio.gather(
                *(score(pools[r].stream(), noise(s, r)) for r, s in calls)
            )
            self.assertLess(phone.batches, phone.windows)
        for (rate, seed), scores in zip(calls, together, strict=True):
            with VadPool(sample_rate=rate, max_batch_size=1) as alone:
                expected = await score(alone.stream(), noise(seed, rate))
            for a, b in zip(scores, expected, strict=True):
                self.assertAlmostEqual(a, b, delta=1e-6)

    async def test_a_window_of_the_other_rate_changes_nothing(self):
        for rate, other in ((8000, 16000), (16000, 8000)):
            with self.subTest(rate=rate), VadPool(sample_rate=rate) as pool:
                stream, reference = pool.stream(), pool.stream()
                for window in noise(1, rate, 6):
                    with self.assertRaisesRegex(ValueError, f"{SIZES[rate]} bytes"):
                        await stream.score(bytes(SIZES[other]))
                    self.assertAlmostEqual(
                        await stream.score(window),
                        await reference.score(window),
                        delta=1e-6,
                    )
                self.assertEqual(pool.stats().accepted, 12)

    async def test_models_without_8_khz_are_refused(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "model.onnx"
            for takes_rate in (True, False):
                path.write_bytes(model(takes_rate=takes_rate))
                with (
                    self.subTest(takes_rate=takes_rate),
                    self.assertRaisesRegex(ValueError, "resample the audio to 16 kHz"),
                ):
                    VadPool(model_path=path, sample_rate=8000)
            path.write_bytes(model(takes_rate=True))
            with VadPool(model_path=path) as pool:  # The stand-in itself works.
                self.assertEqual(await pool.stream().score(bytes(1024)), 0.5)

    async def test_other_rates_are_refused(self):
        for rate in (0, 11025, 44100, 48000):
            with (
                self.subTest(rate=rate),
                self.assertRaisesRegex(ValueError, "8000 or 16000"),
            ):
                VadPool(sample_rate=rate)

    async def test_a_pipeline_at_another_rate_is_refused(self):
        with VadPool(sample_rate=8000) as phone, VadPool() as wide:
            for pool, rate, other in ((phone, 8000, 16000), (wide, 16000, 8000)):
                analyzer = pool.analyzer()
                self.addAsyncCleanup(analyzer.cleanup)
                analyzer.set_sample_rate(rate)
                self.assertEqual(analyzer.num_frames_required(), rate * 32 // 1000)
                with self.assertRaisesRegex(ValueError, "audio_in_sample_rate"):
                    analyzer.set_sample_rate(other)
                self.assertEqual(analyzer.sample_rate, rate)

    @unittest.skipIf(sys.platform == "win32", "needs Unix sockets")
    async def test_a_shared_worker_has_the_rate_of_its_pool(self):
        from koetaba.shared import IncompatibleWorker, RemotePool, serve

        with TemporaryDirectory(dir="/tmp") as folder, VadPool(
            sample_rate=8000
        ) as pool:  # fmt: skip
            path = Path(folder) / "vad.sock"
            async with serve(path, pool):
                call = RemotePool(path, sample_rate=8000).stream()
                expected = await score(pool.stream(), noise(3, 8000))
                for segment in range(2):
                    if segment:
                        await call.reset()
                    for a, b in zip(
                        await score(call, noise(3, 8000)), expected, strict=True
                    ):
                        self.assertAlmostEqual(a, b, delta=1e-6)
                await call.aclose()
                with self.assertRaisesRegex(IncompatibleWorker, "16000 Hz"):
                    await RemotePool(path).stream().score(bytes(1024))
                analyzer = RemotePool(path, sample_rate=8000).analyzer()
                analyzer.set_sample_rate(8000)
                await analyzer.analyze_audio(bytes(512))
                await analyzer.cleanup()
            with self.assertRaisesRegex(ValueError, "8000 or 16000"):
                RemotePool(path, sample_rate=48000)


def events(states):
    """Return the packets at which speech was confirmed and at which it ended."""
    quiet, speaking = 1, 3  # VADState
    found, active = [], False
    for i, state in enumerate(states):
        if state in (quiet, speaking) and active != (state == speaking):
            active = not active
            found.append((i, "start" if active else "stop"))
    return found


async def compare(rounds, calls=16, frames=750):
    from koetaba._benchmark import trial

    paths = [(rate, mode) for rate in (16000, 8000) for mode in ("stock", "ready")]
    trials = {path: [] for path in paths}
    for i in range(rounds):
        for rate, mode in paths if i % 2 else reversed(paths):
            record = await trial(calls, 1, frames, mode, sample_rate=rate)
            if "error" in record:
                raise SystemExit(record["error"])
            trials[rate, mode].append(record)
    for rate in (16000, 8000):
        states = [
            record["states"] for m in ("stock", "ready") for record in trials[rate, m]
        ]
        if any(other != states[0] for other in states):
            raise AssertionError(f"Koetaba and stock Pipecat differ at {rate} Hz")
    converted, native = (trials[rate, "stock"][0]["states"] for rate in (16000, 8000))
    moved, missing = [], 0
    for call in converted:
        a, b = (events(bytes.fromhex(path[call])) for path in (converted, native))
        if [kind for _, kind in a] != [kind for _, kind in b]:
            missing += 1
            continue
        moved += [(kind, (y - x) * 20) for (x, kind), (y, _) in zip(a, b, strict=True)]
    summary = {
        "calls": calls,
        "seconds": frames / 50,
        "rounds": rounds,
        "cpu_seconds": {
            f"{rate} {mode}": round(
                statistics.median(r["cpu_ns"] for r in records) / 1e9, 3
            )
            for (rate, mode), records in trials.items()
        },
        "windows": {rate: trials[rate, "ready"][0]["windows"] for rate in SIZES},
        "calls with other events": missing,
    }
    for kind in ("start", "stop"):
        shifts = sorted(shift for name, shift in moved if name == kind)
        summary[f"{kind} moved, ms"] = {
            "events": len(shifts),
            "median": statistics.median(shifts),
            "range": [shifts[0], shifts[-1]],
        }
    print(json.dumps(summary, indent=2))


async def compare_voices():
    """Count the utterances that only one of the two rates detects."""
    import numpy as np
    import voices
    from pipecat.audio.utils import create_stream_resampler

    async def line(audio):
        """Return the packets of a telephone call at both rates."""
        pcm = np.clip(audio, -32768, 32767).astype("<i2").tobytes()
        narrow, widen = create_stream_resampler(), create_stream_resampler()
        pcm = await narrow.resample(pcm, 16000, 8000)
        packets = [pcm[i : i + 320] for i in range(0, len(pcm), 320)]
        return packets, [await widen.resample(p, 8000, 16000) for p in packets]

    async def hear(pool, packets):
        analyzer = pool.analyzer()
        try:
            return events([(await analyzer.analyze_audio(p)).value for p in packets])
        finally:
            await analyzer.cleanup()

    voices.prepare()
    totals = {}
    with VadPool(sample_rate=8000) as phone, VadPool() as wide:
        for _, condition, audio in voices.cases():
            packets, converted = await line(audio)
            native, usual = await asyncio.gather(
                hear(phone, packets), hear(wide, converted)
            )
            native, usual = (
                [at for at, kind in found if kind == "start"]
                for found in (native, usual)
            )
            # The same utterance, if both rates confirm it within half a second.
            shifts = [min((b - a for b in native), key=abs, default=99) for a in usual]
            shifts = [shift * 20 for shift in shifts if abs(shift) <= 25]
            row = totals.setdefault(condition, [0, 0, 0, []])
            row[0] += len(usual)
            row[1] += len(usual) - len(shifts)
            row[2] += len(native) - len(shifts)
            row[3] += shifts
    print(f"{'condition':20}starts at 16 kHz  only 16 kHz  only 8 kHz  median shift")
    for condition, (starts, missed, extra, shifts) in totals.items():
        shift = f"{statistics.median(shifts):.0f} ms" if shifts else "-"
        print(f"{condition:20}{starts:16}{missed:13}{extra:12}{shift:>14}")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--compare"]:
        asyncio.run(compare(int(sys.argv[2]) if sys.argv[2:] else 5))
    elif sys.argv[1:] == ["--voices"]:
        asyncio.run(compare_voices())
    else:
        unittest.main()
