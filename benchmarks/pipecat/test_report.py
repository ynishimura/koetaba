"""Fixed scenarios for the CPU report. No inference or timers involved."""

import unittest

from report import summarize


def pair(index=1, cpu=100, off=45):
    common = {
        "calls": 2,
        "frames_per_call": 8,
        "pair": index,
        "elapsed_ns": 200,
        "pipeline_p99_ms": 3,
        "send_lag_p99_ms": 1,
        "round_trip_p99_ms": 4,
    }
    return [
        dict(
            common, vad=True, cpu_ns=cpu, vad_ns=40, score_ns=30, windows=10, speaking=6
        ),
        dict(
            common, vad=False, cpu_ns=off, vad_ns=0, score_ns=0, windows=0, speaking=0
        ),
    ]


class CPUReport(unittest.TestCase):
    def test_cpu_share_uses_process_time_and_counts_score_only_once(self):
        (row,) = summarize(pair())
        self.assertEqual(row["server_cpu_pct"], 50)
        self.assertEqual(row["analyzer_pct"], 40)
        self.assertEqual(row["score_pct"], 30)
        self.assertEqual(row["paired_delta_pct"], 55)
        self.assertEqual(row["windows"], 10)

    def test_pairs_by_key_before_taking_medians(self):
        a, b = pair()
        c, d = pair(2, cpu=200, off=150)
        (row,) = summarize([a, d, c, b])
        self.assertEqual(row["paired_delta_pct"], 40)
        self.assertEqual(row["analyzer_pct"], 30)
        self.assertEqual(row["analyzer_range_pct"], [20, 40])

    def test_noise_can_make_delta_negative(self):
        (row,) = summarize(pair(off=115))
        self.assertEqual(row["paired_delta_pct"], -15)

    def test_incomplete_or_duplicate_trials_cannot_report_a_speedup(self):
        a, b = pair()
        for records in (
            [],
            [a],
            [a, b, b],
            [a, dict(b, frames_per_call=12)],
            [dict(a, windows=0), b],
            [dict(a, windows=9), b],
        ):
            with self.subTest(records=records), self.assertRaises(ValueError):
                summarize(records)

    def test_backlog_is_visible_even_when_every_frame_returns(self):
        a, b = pair()
        (row,) = summarize([dict(a, round_trip_p99_ms=80), b])
        self.assertEqual(row["over_20ms_runs"], 1)
