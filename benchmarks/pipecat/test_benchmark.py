"""Check the benchmark command's audio, statistics and refusals without Pipecat."""

import argparse
import hashlib
import html
import json
import re
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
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
    from koetaba._benchmark import audio, report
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


def document(*trials, rounds=3, **changes):
    settings = {
        "calls": [2],
        "processes": [1],
        "policies": {
            "ready": {"max_batch_size": 8, "max_wait_us": 0},
            "single": {"max_batch_size": 1, "max_wait_us": 0},
        },
        "seconds": 0.32,
        "rounds": rounds,
        "sample_rate": 16000,
        "smoke": False,
        "budget_ms": 20,
    }
    return report.document(
        {"koetaba": "0", "Platform": "Test <x>"},
        {"description": "Generated speech", "sha256": SPEECH},
        settings | changes,
        [trial | {"order": i} for i, trial in enumerate(trials, 1)],
    )


def three(mode="stock", cpu=2.0, **changes):
    changes |= {"cpu_ns": round(cpu * 1e9), "elapsed_ns": 10**10}
    return [trial(mode, pair, **changes) for pair in (1, 2, 3)]


class Advice(unittest.TestCase):
    def advice(self, *trials, **changes):
        found = document(*trials, **changes)
        return found["advice"][0], " ".join(report.suggestions(found))

    def test_the_least_cpu_time_wins(self):
        item, line = self.advice(
            *three(), *three("ready", cpu=1), *three("single", cpu=1.5)
        )
        self.assertEqual((item["mode"], item["processes"]), ("ready", 1))
        self.assertEqual(item["options"], {"max_batch_size": 8, "max_wait_us": 0})
        self.assertIn("max_wait_us=0", line)
        self.assertIn("saved 50.0% CPU time (50.0 to 50.0)", line)
        self.assertIn("Tested only stock, ready, single with 1 server", line)

    def test_latency_decides_between_equal_cpu_times(self):
        item, _ = self.advice(
            *three(),
            *three("ready", cpu=1, reply_p99_ms=9.0),
            *three("single", cpu=1.02, reply_p99_ms=6.0),
        )
        self.assertEqual(item["mode"], "single")

    def test_a_fast_run_that_changed_the_work_never_wins(self):
        for change in ({"replies": 31}, {"windows": 19}, {"states": {"0": "03" * 16}}):
            with self.subTest(change=change):
                broken = three("ready", cpu=0.01)
                broken[1] |= change
                item, line = self.advice(*three(), *broken)
                self.assertIsNone(item["mode"])
                self.assertIn("ready in 1 process has no valid result", line)
                item, _ = self.advice(*three(), *broken, *three("single", cpu=1.5))
                self.assertEqual(item["mode"], "single")

    def test_a_late_tail_outweighs_a_good_median(self):
        late = three("ready", cpu=0.01)
        late[2]["reply_p99_ms"] = 20.1
        item, line = self.advice(*three(), *late)
        self.assertIsNone(item["mode"])
        self.assertIn("reply p99 above 20 ms in 1 of 3 rounds", line)

    def test_ties_slowdowns_and_unsteady_savings_change_nothing(self):
        unsteady = three("ready", cpu=1)
        unsteady[0]["cpu_ns"] = 1_990_000_000
        for trials in (three("ready"), three("ready", cpu=3), unsteady):
            item, line = self.advice(*three(), *trials)
            self.assertIsNone(item["mode"])
            self.assertIn("did not save 5% CPU time in every round", line)

    def test_stock_with_fewer_processes_can_be_the_best(self):
        item, line = self.advice(
            *three(cpu=0.9),
            *three("ready", cpu=0.9),
            *three(processes=2),
            *three("ready", processes=2, cpu=1),
        )
        self.assertIsNone(item["mode"])
        self.assertIn("no less CPU time than stock Pipecat in 1 process", line)
        # A stock result that is itself too late is no alternative.
        item, _ = self.advice(
            *three(cpu=0.9, reply_p99_ms=30.0),
            *three(processes=2),
            *three("ready", processes=2, cpu=1),
        )
        self.assertEqual((item["mode"], item["processes"]), ("ready", 2))

    def test_a_clock_that_did_not_move_shows_no_savings(self):
        for stock, ready in ((0, 0), (0, 1), (1, 0)):
            with self.subTest(stock=stock, ready=ready):
                trials = *three(cpu=stock), *three("ready", cpu=ready)
                item, line = self.advice(*trials)
                self.assertIsNone(item["mode"])
                self.assertIn("used too little CPU time to measure", line)
                found = document(*trials)
                self.assertEqual(report.cost(found["summary"][1])[2:4], ["-", "-"])
                self.assertNotIn("Server CPU time saved", report.html(found))

    def test_too_few_rounds_and_smoke_tests_give_no_advice(self):
        pair = trial(), trial("ready", cpu_ns=1)
        item, line = self.advice(*pair, rounds=1)
        self.assertIsNone(item["mode"])
        self.assertIn("needs at least 3 rounds", line)
        found = document(*pair, rounds=1, smoke=True)
        self.assertEqual(found["advice"], [])
        for shown in ("\n".join(report.text(found)), report.html(found)):
            self.assertIn("ll 32 speech decisions match", shown)
            self.assertNotIn("CPU s", shown)


class Report(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "result.json"

    def test_text_json_and_html_show_the_same_values(self):
        saved = document(
            *three(peak_rss=None),
            *three("ready", cpu=2.3, peak_rss=None, reply_p99_ms=7.125),
        )
        report.write(self.path, saved)
        self.assertEqual(report.read(self.path), saved)
        row = json.loads(self.path.read_text())["summary"][1]
        self.assertEqual(
            (row["cpu_saved_percent"], row["reply_p99_ms"], row["peak_rss_mib"]),
            (-15, 7.125, None),
        )
        page = report.html(saved)
        cells = [
            [html.unescape(cell) for cell in re.findall(r"<td[^>]*>(.*?)</td>", line)]
            for line in re.findall(r"<tr>.*?</tr>", page)
        ]
        lines = [re.split(r"\s{2,}", line.strip()) for line in report.text(saved)]
        for cost in (report.cost(row), report.latency(row)):
            self.assertIn(["2", "1", "ready", *cost], cells)
            self.assertIn(["2", "1", "ready", *cost], lines)
        self.assertIn("-15.0%", report.cost(row))
        self.assertEqual(report.cost(row)[4:6], ["-", "-"])

    def test_the_page_escapes_names_and_loads_nothing(self):
        evil = "<script>alert(1)</script>"
        failed = three("ready", error=f"{evil} at /Users/someone/secret/koetaba.py")
        saved = document(*three(), *failed)
        self.assertNotIn("someone", json.dumps(saved))
        page = report.html(saved)
        self.assertIn("&lt;script&gt;", page)
        self.assertIn("Test &lt;x&gt;", page)
        self.assertNotRegex(
            page, r"<script|<link|<img|src=|href=|url\(|@import|someone"
        )
        self.assertIn("default-src 'none'", page)
        self.assertIn("No result for 2 calls, 1 process, ready", page)
        self.assertNotIn("CPU time saved", page)

    def test_other_files_are_refused(self):
        valid = document(*three(), *three("ready"))
        for change, reason in (
            ({"schema": 2}, "has schema 2. This version of koetaba reads schema 1"),
            ({"kind": "other"}, "is not a Koetaba benchmark"),
            ({"trials": [{"mode": "stock"}]}, "is incomplete"),
            ({"settings": {}}, "is incomplete"),
        ):
            with self.subTest(change=change):
                self.path.write_text(json.dumps(valid | change))
                with self.assertRaisesRegex(ValueError, reason):
                    report.read(self.path)
        for content in ("[]", "no JSON"):
            self.path.write_text(content)
            with self.assertRaises(ValueError):
                report.read(self.path)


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
        args = self.parse(
            "--calls", "1,8", "--policies", "single,native,wait3000us,budget10ms"
        )
        self.assertEqual(args.calls, [1, 8])
        policies = [_benchmark.policy(name) for name in args.policies]
        self.assertEqual(
            policies,
            [
                {"max_batch_size": 1, "max_wait_us": 0},
                {"max_batch_size": 8, "max_wait_us": 0, "backend": "native"},
                {"max_batch_size": 8, "max_wait_us": 3000},
                {"max_batch_size": 8, "latency_budget_ms": 10},
            ],
        )

    def test_invalid_values(self):
        for option, *values in (
            ("--calls", "0", "1,1", "a", "", "-3"),
            ("--processes", "0"),
            (
                "--policies",
                "wait0us",
                "wait1ms",
                "budget0ms",
                "budget33ms",
                "ready,ready",
                "",
            ),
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
