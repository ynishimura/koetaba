"""Check what counts as a complete run of the room trial."""

import asyncio
import json
import unittest
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import linux_rooms as rooms

PLAN = {"arm": "S", "calls": 2, "seconds": 120, "turnover": 60, "begin": 100.0}
SPEECH = (0.25, 2.0)  # The first sound and its length.


def run():
    """Two callers for two minutes. The second one is replaced halfway."""
    calls, jobs = {}, {}
    for name, start, end in (("0-0", 90, 225), ("1-0", 90, 160), ("1-1", 160.5, 225)):
        ready = start + 1.0
        calls[name] = {"dispatched": start, "start": start, "end": end}
        due = [ready + 0.032 * i for i in range(1, int((end - ready) / 0.032))]
        states, at = [], start + SPEECH[0]
        while at < end:
            if at > ready:
                states += [(at + 0.2, "speaking"), (at + 2.4, "listening")]
            at += rooms.PERIOD
        jobs[name] = {
            "ready": ready,
            "errors": [],
            "states": states,
            "due": due,
            "late": [4.0] * len(due),
        }
    return calls, jobs


def judged(calls, jobs, **changes):
    report = {
        "plan": PLAN,
        "detectors": ["livekit.plugins.koetaba.vad"],
        "behind_s": 0.0,
        "left_over": 0,
        "worker": {"pool": {"queue_full": 0, "inference_errors": 0, "inflight": 0}},
        **rooms.reconcile(PLAN, calls, jobs, SPEECH),
        **changes,
    }
    return report | {"verdict": rooms.verdict(report)}


class Rooms(unittest.TestCase):
    def test_a_complete_run(self):
        report = judged(*run())
        self.assertEqual(report["verdict"]["problems"], [])
        self.assertTrue(report["verdict"]["within_limit"])
        self.assertEqual([row["mean_calls"] for row in report["minutes"]], [2, 1.98])
        self.assertAlmostEqual(report["windows"], 2 * 120 / 0.032, delta=60)
        self.assertAlmostEqual(report["speech_start_ms"]["p50"], 200, places=3)
        self.assertGreater(report["utterances"], 50)

    def test_missing_work_is_never_complete(self):
        def no_job(calls, jobs):
            del jobs["1-1"]

        def lost_windows(calls, jobs):
            del jobs["0-0"]["late"][-10:]

        def deaf(calls, jobs):
            for key in ("due", "late"):
                del jobs["0-0"][key][-200:]

        def refused(calls, jobs):
            calls["1-1"] = {"call": "1-1", "failed": "ConnectError"}

        def split_utterance(calls, jobs):
            at, _ = jobs["0-0"]["states"][4]
            jobs["0-0"]["states"][5:5] = [(at + 1, "listening"), (at + 1.1, "speaking")]

        def silent(calls, jobs):
            jobs["1-0"]["states"] = []

        def failed(calls, jobs):
            jobs["1-0"]["errors"] = ["StreamClosed"]

        def unknown_job(calls, jobs):
            jobs["7-7"] = jobs["0-0"]

        for change in (
            no_job, refused, lost_windows, deaf, split_utterance, silent, failed, unknown_job,
        ):  # fmt: skip
            with self.subTest(change=change.__name__):
                calls, jobs = deepcopy(run())
                change(calls, jobs)
                report = judged(calls, jobs)
                self.assertFalse(report["verdict"]["complete"])
                self.assertFalse(report["verdict"]["within_limit"])

    def test_a_run_that_did_not_stop_keeps_its_report(self):
        async def ends(report):
            async with rooms.stopping(lambda: report):
                raise RuntimeError("python exited with status -9")

        report = judged(*run())
        asyncio.run(ends(report))
        self.assertFalse(rooms.verdict(report)["complete"])
        with self.assertRaises(RuntimeError):
            asyncio.run(ends(None))

    def test_wrong_conditions_are_never_complete(self):
        busy = {"queue_full": 3, "inference_errors": 0, "inflight": 0}
        for changes in (
            {"detectors": ["livekit.agents.inference.vad"]},
            {"behind_s": 0.6},
            {"left_over": 1},
            {"worker": {"pool": busy}},
            {"minutes": judged(*run())["minutes"][:1]},
        ):
            with self.subTest(changes=changes):
                self.assertFalse(judged(*run(), **changes)["verdict"]["complete"])

    def test_use_between_two_marks(self):
        pool = SimpleNamespace(batches=10, succeeded=10, queued=0)
        later = SimpleNamespace(batches=30, succeeded=60, queued=2)
        self.assertEqual(
            rooms.spent((1.0, 2.0, 3.0, 4.0, pool), (4.5, 2.25, 3.5, 4.0, later)),
            {
                "agents_cpu_s": 3.5,
                "worker_cpu_s": 0.25,
                "callers_cpu_s": 0.5,
                "server_cpu_s": 0.0,
                "windows_per_batch": 2.5,
                "waiting": 2,
            },
        )
        self.assertNotIn("waiting", rooms.spent((1, 0, 0, 0, None), (2, 0, 0, 0, None)))
        self.assertEqual(
            rooms.peaks([(800, 90, 12), (790, 95, 11)]),
            {"pss_mib": 800, "open_files": 95, "processes": 12},
        )

    def test_one_slow_minute_misses_the_limit_and_stays_complete(self):
        calls, jobs = run()
        for i in range(200):
            jobs["1-1"]["late"][1000 + i] = 90.0
        report = judged(calls, jobs)
        self.assertTrue(report["verdict"]["complete"])
        self.assertFalse(report["verdict"]["within_limit"])
        self.assertEqual(report["verdict"]["minutes_over_limit"], [2])

    def test_summary_leaves_out_pairs_with_an_incomplete_run(self):
        def ran(number, arm, cpu, complete=True):
            return {
                "round": number,
                "plan": {"arm": arm, "calls": 4},
                "usage": {"agents_cpu_s": cpu, "worker_cpu_s": 0.0, "pss_mib": 100},
                "events_ms": {"p99": cpu / 10},
                "verdict": {"complete": complete},
            }

        with TemporaryDirectory() as folder:
            one, two = Path(folder, "1.json"), Path(folder, "2.json")
            runs = [
                ran(0, "D", 10),
                ran(0, "S", 12),
                ran(1, "D", 10, False),
                ran(1, "S", 99),
            ]
            one.write_text(json.dumps({"runs": runs}))
            two.write_text(json.dumps({"runs": [ran(0, "D", 20), ran(0, "S", 20)]}))
            table, enough = rooms.summary([one, two])
            self.assertTrue(enough)
            *_, bundled, shared = table.splitlines()
            self.assertIn("| 2/3 | 15.0 s | | 100 MiB | | 1.50 ms | 2.00 ms |", bundled)
            self.assertIn("| 2/3 | 16.0 s | +10.0% (+0.0 to +20.0) |", shared)
            two.write_text(
                json.dumps({"runs": [ran(0, "D", 1), ran(0, "S", 1, False)]})
            )
            self.assertFalse(rooms.summary([two])[1])


if __name__ == "__main__":
    unittest.main()
