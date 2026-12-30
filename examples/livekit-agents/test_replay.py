"""Check the LiveKit profile of `koetaba benchmark` from an installed wheel."""

import json
import os
import signal
import subprocess
import sys
import time
import unittest
from argparse import Namespace
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

from livekit.plugins.koetaba import _replay

COMMAND = [sys.executable, "-I", "-m", "koetaba", "benchmark", "--profile", "livekit"]


def summary(*, rounds=3, p99=9, flags=0, cpu=(10, 20, 30), memory=-8):
    timing = {"p50": 1, "p99": p99, "over_20": 0}
    row = {
        "processes": 10, "cpu_s": 2, "peak_pss_kib": 2048, "events_ms": timing,
        "windows": 1040, "worker": {"sizes": {"1": 3, "2": 1}},
    }  # fmt: skip
    return {
        "plan": {
            "calls": [8], "loops": 1, "rounds": rounds, "cpus": 8,
            "preload": "<unset>", "rate": 16000,
        },
        "environment": {"versions": {"livekit-agents": "1.9.7"}},
        "rounds": [
            {
                "calls": 8,
                "round": i,
                "rows": {arm: row for arm in _replay.SETUPS},
                "comparisons": {
                    name: {
                        "flag_errors": flags,
                        "jobs_with_shifted_events": 0,
                        "jobs_with_duration_changes": 0,
                        "cpu_saved_pct": cpu[i],
                        "pss_saved_pct": memory,
                    }
                    for name in _replay.PAIRS
                },
            }
            for i in range(rounds)
        ],
    }  # fmt: skip


def shown(smoke=False, error=None, **changes):
    """Return the text of a report, and check that the page repeats it."""
    report = _replay.document(summary(**changes), smoke=smoke, error=error)
    page = _replay.html(report)
    for line in _replay.conclusions(report):
        assert line.replace("'", "&#x27;") in page, line
    return "\n".join(_replay.text(report)), page


class Report(unittest.TestCase):
    def test_a_saving_and_its_price(self):
        text, page = shown()
        self.assertIn(
            "8 calls, instead of LiveKit's bundled detector: sharing saved 20% CPU "
            "time (10 to 30) and used 8% more memory (8 to 8).", text,
        )  # fmt: skip
        self.assertIn("25%", text)  # One of four inferences had several calls.
        self.assertIn("OK  all speech decisions agree", text)
        self.assertIn("&lt;unset&gt;", page)
        self.assertNotIn("<unset>", page)
        for outside in ("http", "<script", "src="):
            self.assertNotIn(outside, page.partition("</style>")[2])

    def test_changing_signs_are_no_saving(self):
        text, _ = shown(cpu=(-3, 20, 30))
        self.assertIn("no clear difference in CPU time (-3 to 30% saved)", text)

    def test_what_never_wins(self):
        for changes, reason in (
            ({"p99": 21}, "keep it, because sharing had a p99 above 20 ms in 3 of 3"),
            ({"rounds": 1}, "unknown, because it takes 3 rounds"),
            ({"flags": 1}, "no result, because the speech decisions differ"),
        ):
            with self.subTest(reason):
                text, _ = shown(**changes)
                self.assertIn(reason, text)
                self.assertNotIn("sharing saved", text)
        self.assertNotIn("OK", text)

    def test_a_smoke_or_interrupted_run_shows_no_speed_or_success(self):
        text, page = shown(smoke=True, rounds=1)
        self.assertNotIn(
            "CPU", text + page.partition("<h2>How")[0].partition("<h1>")[2]
        )
        text, page = shown(error="stopped")
        self.assertIn("Incomplete: stopped", text)
        self.assertIn("Incomplete: stopped", page)
        self.assertNotIn("OK", text)

    def test_a_saved_report_is_judged_again(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "saved.json"
            report = _replay.document(summary(flags=1), smoke=False, error=None)
            path.write_text(json.dumps(report | {"results": []}))
            args = Namespace(saved=path, json=None, html=None)
            output = StringIO()
            with redirect_stdout(output):
                self.assertEqual(_replay.main(args), 1)
            self.assertIn("the speech decisions differ", output.getvalue())
            path.write_text(json.dumps(report | {"schema": 2}))
            with redirect_stderr(output):
                self.assertEqual(_replay.main(args), 2)
            self.assertIn("schema 2", output.getvalue())


@unittest.skipUnless(sys.platform == "linux", "needs /proc")
class Command(unittest.TestCase):
    def test_smoke(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "result.json"
            subprocess.run(
                [*COMMAND, "--smoke", "--json", path], check=True, cwd=folder
            )
            report = json.loads(path.read_text())
        self.assertEqual(report["plan"]["calls"], [1, 2])
        self.assertIsNone(report["error"])
        for item in report["rounds"]:
            for arm, row in item["rows"].items():
                # A call is a process. The others start processes or serve the model.
                self.assertEqual(row["processes"], item["calls"] + 2 + (arm in "SC"))
                self.assertEqual(row["windows"], 130 * item["calls"])

    def test_it_never_runs_less_than_asked(self):
        for option in (["--calls", "3"], ["--calls", "2", "--processes", "2"]):
            done = subprocess.run(
                [*COMMAND, *option], check=False, capture_output=True, text=True
            )
            self.assertNotEqual(done.returncode, 0)
            self.assertTrue(done.stderr.startswith("The LiveKit profile"), done.stderr)

    def test_stopping_leaves_no_process_and_says_so(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "result.json"
            child = subprocess.Popen(
                [*COMMAND, "--calls", "2", "--json", path],
                start_new_session=True, stderr=subprocess.DEVNULL,
            )  # fmt: skip
            time.sleep(12)
            os.killpg(child.pid, signal.SIGINT)
            self.assertEqual(child.wait(20), 130)
            report = json.loads(path.read_text())
            self.assertEqual(report["error"], "stopped")
        # The group is gone when no process of it is left.
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                os.killpg(child.pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.1)
        self.fail("A process of the stopped run is still there")


if __name__ == "__main__":
    unittest.main()
