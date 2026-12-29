"""Check the benchmark command's audio, statistics and refusals without Pipecat."""

import argparse
import hashlib
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

PACKAGE = Path(__file__).resolve().parents[2] / "bindings/python/python"

# The standard-library CI job has neither the extension nor a WebSocket client.
NATIVE = SimpleNamespace(
    NativePool=None, PoolClosed=RuntimeError, QueueFull=RuntimeError, __version__="0"
)
ABSENT = {"koetaba._native": NATIVE, "websockets.asyncio.client": Mock()}
with (
    patch.dict("sys.modules", ABSENT),
    patch.object(sys, "path", [str(PACKAGE), *sys.path]),
):
    from koetaba import _benchmark
    from koetaba._benchmark import audio
    from koetaba._benchmark.summary import percentile, summarize


def trial(mode="stock", pair=1, **changes):
    """Two calls of 16 frames, whose 320 ms hold 10 windows each."""
    row = {
        "calls": 2,
        "processes": 1,
        "frames": 16,
        "mode": mode,
        "pair": pair,
        "input_sha256": "audio",
        "replies": 32,
        "windows": 20,
        "batches": 20 if mode == "stock" else 10,
        "states": {"0": "01" * 16, "1": "01" * 8 + "03" * 8},
        "cpu_ns": 200,
        "elapsed_ns": 1000,
        "peak_rss": 100 * 2**20,
        "replies_over_20ms": 0,
    }
    for stage in ("reply", "pipeline"):
        row |= {f"{stage}_{p}_ms": 5.0 for p in ("p50", "p95", "p99")}
    return row | changes


def rows(*trials):
    return {row["mode"]: row for row in summarize(trials)}


class Refusals(unittest.TestCase):
    def test_changed_work_has_no_savings(self):
        states = trial()["states"]
        cases = {
            "scored 19 of 20 windows": {"windows": 19},
            "31 of 32 replies arrived": {"replies": 31},
            "different audio": {"input_sha256": "other"},
            "8 of 32 speech decisions differ": {
                "states": states | {"1": "01" * 4 + "03" * 12} | {"0": "01" * 12 + "03" * 4}
            },
            "16 of 32 speech decisions differ": {
                "states": states | {"1": "03" * 8 + "01" * 8}
            },
            "did not finish": {"error": "did not finish within 60 seconds"},
        }  # fmt: skip
        for message, change in cases.items():
            with self.subTest(message=message):
                result = rows(trial(), trial("ready", cpu_ns=1, **change))["ready"]
                self.assertIn(message, " ".join(result["problems"]))
                self.assertNotIn("cpu_saved_percent", result)

    def test_calls_whose_states_are_swapped_are_found(self):
        states = trial()["states"]
        swapped = {"0": states["1"], "1": states["0"]}
        result = rows(trial(), trial("ready", states=swapped))["ready"]
        self.assertIn("16 of 32", result["problems"][0])

    def test_one_bad_round_withholds_the_whole_row(self):
        result = rows(
            trial(), trial("ready"), trial(pair=2), trial("ready", 2, windows=19)
        )
        self.assertEqual(
            result["ready"]["problems"], ["round 2: scored 19 of 20 windows"]
        )
        self.assertEqual(result["stock"]["pairs"], 2)

    def test_a_missing_or_broken_control_has_no_savings(self):
        for control in ((), (trial(windows=19),), (trial(error="stopped"),)):
            with self.subTest(control=control):
                result = rows(*control, trial("ready"))["ready"]
                self.assertIn("no valid result", result["problems"][0])
        result = rows(trial(), trial("ready"), trial(pair=2))["ready"]
        self.assertEqual(result["problems"], ["round 2: the trial is missing"])

    def test_a_duplicate_trial_is_an_error(self):
        with self.assertRaises(ValueError):
            summarize([trial(), trial()])


class Statistics(unittest.TestCase):
    def test_percentiles_use_the_nearest_rank(self):
        samples = list(range(1, 101))
        for percent in (1, 50, 95, 99, 100):
            self.assertEqual(percentile(samples, percent), percent)
        self.assertEqual(percentile([1, 2, 3], 50), 2)
        self.assertEqual(percentile([1, 2, 3], 99), 3)
        self.assertEqual(percentile([7.12345], 1), 7.123)

    def test_savings_pair_the_rounds_and_keep_slowdowns(self):
        result = rows(
            trial(cpu_ns=100), trial("ready", cpu_ns=80),
            trial(pair=2, cpu_ns=200), trial("ready", 2, cpu_ns=220),
            trial(pair=3, cpu_ns=400), trial("ready", 3, cpu_ns=300, reply_p99_ms=25.0),
        )  # fmt: skip
        ready = result["ready"]
        # The savings of the rounds are 20, -10 and 25 percent.
        self.assertEqual(ready["cpu_saved_percent"], 20)
        self.assertEqual(ready["cpu_saved_range"], [-10, 25])
        self.assertEqual(ready["pairs"], 3)
        self.assertEqual(ready["mean_batch"], 2)
        self.assertEqual(ready["slow_trials"], 1)
        self.assertEqual(ready["reply_p99_change_ms"], 0)
        self.assertNotIn("cpu_saved_percent", result["stock"])

    def test_unknown_memory_stays_unknown(self):
        ready = rows(trial(peak_rss=None), trial("ready", peak_rss=None))["ready"]
        self.assertIsNone(ready["peak_rss_mib"])
        self.assertIsNone(ready["rss_saved_percent"])

    def test_loads_and_process_counts_are_compared_separately(self):
        trials = [
            trial(mode, processes=processes, cpu_ns=cpu)
            for processes, cpus in ((1, (100, 50)), (2, (100, 150)))
            for mode, cpu in zip(("stock", "ready"), cpus, strict=True)
        ]
        saved = [row.get("cpu_saved_percent") for row in summarize(trials)]
        self.assertEqual(saved, [None, 50, None, -50])

    def test_servers_are_merged_from_raw_samples(self):
        import base64
        from array import array

        def server(call, delays):
            return {
                "elapsed_ns": 10, "cpu_ns": 5, "peak_rss": 7, "windows": 3, "batches": 2,
                "states": {str(call): "01"},
                "delays_us": base64.b64encode(array("I", delays).tobytes()).decode(),
            }  # fmt: skip

        merged = _benchmark.merge([server(0, [1000, 2000]), server(1, [9000])])
        self.assertEqual(merged["cpu_ns"], 10)
        self.assertEqual(merged["states"], {"0": "01", "1": "01"})
        self.assertEqual(merged["pipeline_p50_ms"], 2)
        self.assertEqual(merged["pipeline_p99_ms"], 9)


class Audio(unittest.TestCase):
    def test_the_speech_is_the_same_everywhere(self):
        speech = audio.speech()
        self.assertEqual(len(speech), 15360)
        digest = hashlib.sha256(audio.little_endian(speech)).hexdigest()
        self.assertEqual(digest, SPEECH)

    def test_mulaw_decodes_to_the_same_sound(self):
        # Decode as in ITU-T G.711 and compare with the encoder's input.
        samples = [*range(-32768, 32768, 7), 0, 1, -1, 32767]
        for sample, code in zip(samples, audio.mulaw(samples), strict=True):
            code = ~code & 255
            size = ((((code & 15) << 3) + 132) << (code >> 4 & 7)) - 132
            decoded = -size if code & 128 else size
            self.assertLessEqual(abs(decoded - sample), max(8, abs(sample) / 16))
        self.assertEqual(audio.mulaw([0]), b"\xff")


class Arguments(unittest.TestCase):
    def parse(self, *values):
        parser = argparse.ArgumentParser(exit_on_error=False)
        _benchmark.add_arguments(parser)
        return parser.parse_args(values)

    def test_valid_values(self):
        args = self.parse("--calls", "1,8", "--policies", "single,wait3000us")
        self.assertEqual(args.calls, [1, 8])
        policies = [_benchmark.policy(name) for name in args.policies]
        self.assertEqual(
            policies,
            [
                {"max_batch_size": 1, "max_wait_us": 0},
                {"max_batch_size": 8, "max_wait_us": 3000},
            ],
        )

    def test_invalid_values(self):
        for option, *values in (
            ("--calls", "0", "1,1", "a", "", "-3"),
            ("--processes", "0"),
            ("--policies", "wait0us", "wait1ms", "ready,ready", ""),
            ("--seconds", "0", "nan", "inf", "-1"),
            ("--rounds", "0", "1.5"),
        ):
            for value in values:
                with (
                    self.subTest(option=option, value=value),
                    self.assertRaises(argparse.ArgumentError),
                ):
                    self.parse(f"{option}={value}")


SPEECH = "9a457814a577d41f68deb9f402eec4ce87907bfcc163ab8f0d2ecb6d8110c3b2"

if __name__ == "__main__":
    unittest.main()
