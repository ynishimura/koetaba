"""A stopped trial has interval observations, never a full-run percentile."""

import json
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

from soak_report import main, render, summarize

START = {
    "event": "start",
    "calls": 2,
    "workers": 2,
    "seconds": 120,
    "turnover": 0,
    "server_cpus": [0, 1],
    "client_cpus": [2],
    "fingerprint": "a",
}
MINUTE = {
    "event": "interval",
    "end": 60,
    "frames": 6000,
    "p99_ms": 24,
    "send_p99_ms": 20,
    "after_send_p99_ms": 22,
    "over_20ms": 100,
    "server_core_pct": 80,
}
STOP = {"event": "overload", "end": 120, "scheduled": 12000, "received": 11995}


class SoakReport(unittest.TestCase):
    def test_join_p99_displays_one_transition_with_signed_offsets(self):
        from soak_report import collect

        start = dict(START, seconds=2, turnover=1)
        interval = dict(MINUTE, end=2, frames=200)
        total = dict(
            interval,
            event="complete",
            calls=2,
            sessions=4,
            windows=124,
            replacements=2,
            first_after_join_p99_ms=21.5,
            join_p99_sample={
                "session": 2,
                "previous_reply_us": -4000,
                "closed_us": -3200,
                "connected_us": -1300,
                "ready_us": 890,
                "send_us": 930,
                "reply_us": 21500,
                "server_setup_duration_us": 2010,
            },
        )
        with TemporaryDirectory() as directory:
            path = Path(directory) / "joins.jsonl"
            path.write_text("\n".join(map(json.dumps, [start, interval, total])))
            report = collect([path])
        text = render(report)
        self.assertIn("join p99 session 2", text)
        self.assertIn("closed -3200", text)
        self.assertIn("reply 21500", text)
        self.assertIn("server setup 2010 us", text)

    def test_paired_savings_require_the_same_work_and_input(self):
        from soak_report import paired_savings

        control = dict(START, engine="stock", fixture_sha256=["input", "output"])
        treatment = dict(control, engine="koetaba", max_wait_us=3000)
        baseline = {
            "states_sha256": "states",
            "peak_sampled_rss_bytes": 1000,
            "cpu_ns": 100,
        }
        result = dict(baseline, peak_sampled_rss_bytes=300, cpu_ns=75)
        stock = {"start": control, "complete": baseline}
        native = {"start": treatment, "complete": result}
        self.assertEqual(
            paired_savings([native, stock]), {"cpu_pct": 25, "peak_rss_pct": 70}
        )
        other = dict(native, start=dict(treatment, engine="native", max_wait_us=0))
        self.assertEqual(paired_savings([stock, other])["cpu_pct"], 25)
        with self.assertRaises(ValueError):
            paired_savings([native, other])
        for field, value in (
            ("calls", 4),
            ("server_cpus", [0, 2]),
            ("turn_tracking", "off"),
            ("fixture_sha256", ["other", "output"]),
            ("fingerprint", "b"),
        ):
            with self.subTest(field=field), self.assertRaises(ValueError):
                changed = dict(treatment, **{field: value})
                paired_savings([stock, dict(native, start=changed)])
        for bad in (
            {"start": treatment},
            dict(native, complete=dict(result, states_sha256="b")),
            stock,
        ):
            with self.assertRaises(ValueError):
                paired_savings([stock, bad])

    def test_overload_separates_late_replies_from_outstanding_replies(self):
        minute = dict(MINUTE, late_by_server=[51, 49], late_by_client=[100])
        stop = dict(STOP, missing_by_server=[0, 5], missing_by_client=[5])
        report = summarize([START, minute, stop], "a")
        self.assertEqual(report["seconds_recorded"], 60)
        self.assertEqual(report["outstanding"], 5)
        self.assertEqual(report["late_by_server"], [51, 49])
        self.assertEqual(report["overload"]["missing_by_server"], [0, 5])
        self.assertEqual(report["overload"]["end"], 120)
        self.assertNotIn("p99_ms", report)

    def test_first_checkpoint_can_fail_without_any_percentiles(self):
        stop = dict(STOP, end=60, scheduled=6000, received=5999)
        report = summarize([START, stop], "a")
        self.assertEqual(report["intervals"], 0)
        self.assertIsNone(report["worst_interval_ms"])
        self.assertNotIn("p99_ms", report)
        self.assertNotIn("complete", report)

    def test_inconsistent_checkpoint_and_breakdowns_are_rejected(self):
        for rows in (
            [START, STOP],
            [START, MINUTE, dict(STOP, received=12001)],
            [START, MINUTE, dict(STOP, missing_by_server=[1, 2])],
            [START, dict(MINUTE, late_by_client=[50])],
        ):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                summarize(rows, "a")

    def test_overall_p99_can_hide_late_minutes_and_overlapping_counts(self):
        second = dict(MINUTE, end=120, p99_ms=43, send_p99_ms=21)
        third = dict(
            MINUTE, end=180, p99_ms=10, send_p99_ms=2, after_send_p99_ms=9, over_20ms=0
        )
        total = dict(
            third,
            event="complete",
            calls=2,
            frames=18000,
            sessions=2,
            replacements=0,
            windows=11250,
            p99_ms=18,
            first_after_join_p99_ms=None,
            over_20ms=170,
        )
        rows = [
            dict(START, seconds=180),
            dict(MINUTE, over_20ms=70),
            second,
            third,
            total,
        ]
        report = summarize(rows, "b")
        self.assertFalse(report["source_matches"])
        self.assertEqual(report["p99_ms"], 18)
        self.assertEqual(report["worst_interval_ms"], 43)
        self.assertEqual(report["worst_minute"], 2)
        self.assertEqual(report["sender_over_budget"], 1)
        self.assertEqual(report["after_send_over_budget"], 2)
        self.assertEqual(report["both_over_budget"], 1)
        self.assertEqual(report["minutes_in_budget"], 1)
        self.assertIsNone(report["late_by_server"])
        with self.assertRaisesRegex(ValueError, "unequal work"):
            summarize([*rows[:-1], dict(total, windows=0)], "b")

    def test_partial_and_legacy_recordings_do_not_imply_zero_delay(self):
        minute = MINUTE.copy()
        del minute["after_send_p99_ms"]
        report = summarize([START, minute], "a")
        self.assertEqual(report["status"], "incomplete")
        self.assertIsNone(report["after_send_over_budget"])
        self.assertIsNone(report["both_over_budget"])
        with self.assertRaises(ValueError):
            summarize([START, minute, START], "a")

    def test_directory_and_file_share_one_report_for_json_and_terminal(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "trial.jsonl"
            start = dict(
                START,
                server_loop="uvloop",
                vad_dispatch="direct",
                engine="stock",
                client_loop="uvloop",
                max_wait_us=None,
            )
            path.write_text("\n".join(map(json.dumps, [start, MINUTE, STOP])))
            with redirect_stdout(StringIO()) as output:
                main(["--json", directory])
            report = json.loads(output.getvalue())
            with redirect_stdout(StringIO()) as output:
                main([str(path)])
            self.assertEqual(output.getvalue().strip(), render(report))
            self.assertIn("uvloop | direct VAD", output.getvalue())
            self.assertIn("stock | uvloop", output.getvalue())
            self.assertIn("uvloop clients", output.getvalue())
            self.assertIn("turn tracking on", output.getvalue())
            self.assertNotIn("batch wait", output.getvalue())
            report["trials"][0]["start"].update(engine="koetaba", max_wait_us=0)
            self.assertIn("batch wait 0 us", render(report))
            self.assertIn("overload", output.getvalue())
            self.assertIn("unknown", output.getvalue())
            self.assertIn("different source", output.getvalue())
            self.assertNotIn("overall p99 (ms)", output.getvalue())


if __name__ == "__main__":
    unittest.main()
