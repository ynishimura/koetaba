"""Reject comparisons with changed output, partial work or missing controls."""

import unittest

from comparison import summarize


def trial(mode="stock", **changes):
    row = {
        "calls": 2,
        "pair": 1,
        "frames_per_call": 8,
        "mode": mode,
        "windows": 10,
        "states_sha256": "same",
        "cpu_ns": 200,
        "elapsed_ns": 300,
        "pipeline_p99_ms": 2,
        "round_trip_p99_ms": 8,
        "send_lag_p99_ms": 0.2,
    }
    if mode != "stock":
        row["batches"] = 5
    return {**row, **changes}


class Comparison(unittest.TestCase):
    def test_paired_cpu_and_latency_deltas_retain_regressions(self):
        rows = summarize([trial("ready", cpu_ns=150, round_trip_p99_ms=32), trial()])
        self.assertEqual(rows[1]["cpu_saved_pct"], 25)
        self.assertEqual(rows[1]["rtt_delta_ms"], 24)
        self.assertEqual(rows[1]["mean_batch"], 2)
        self.assertEqual(rows[1]["slow_trials"], 1)

    def test_no_speedup_for_changed_results_or_missing_trials(self):
        for bad in (
            trial("ready", states_sha256="different"),
            trial("ready", windows=8),
            trial("ready", frames_per_call=7),
            trial("ready", pair=2),
            trial(),
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                summarize([trial(), bad])

    def test_pressure_comparison_uses_explicit_reference_and_same_load(self):
        rows = [
            trial("callback", burst_us=150),
            trial("wait1", burst_us=150, cpu_ns=180),
        ]
        self.assertEqual(summarize(rows, reference="callback")[1]["cpu_saved_pct"], 10)
        rows[1]["burst_us"] = 0
        with self.assertRaises(ValueError):
            summarize(rows, reference="callback")

    def test_tail_summary_preserves_worst_second_and_total_late_frames(self):
        samples = [
            trial(
                mode,
                pair=i,
                round_trip_p999_ms=i * 10,
                round_trip_max_ms=i * 90,
                worst_second_p99_ms=i * 50,
                frames_over_20ms=i,
                slowest_1pct={"previous_busy_ms": 3 * i},
                burst_threads=[{"cpu_ns": 80, "elapsed_ns": 100}],
            )
            for mode in ("callback", "wait1")
            for i in (1, 2)
        ]
        row = summarize(samples, "callback")[0]
        self.assertEqual(row["rtt_p999_ms"], 15)
        self.assertEqual(row["worst_second_p99_ms"], 100)
        self.assertEqual(row["rtt_max_ms"], 180)
        self.assertEqual(row["late_frames_pct"], 9.375)
        self.assertEqual(row["previous_busy_ms"], 4.5)
        self.assertEqual(row["burst_thread_pct"], 80)
