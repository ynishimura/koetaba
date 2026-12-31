"""Check how a campaign chooses call counts without replaying any audio."""

import json
import signal
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from campaign import CONFIRM, STEP, growth, judge, leaks, rated, search


def run(passes):
    """Drive one search with a rule in place of the replays."""
    steps, tried = search(), []
    step = next(steps)
    while True:
        tried.append(step)
        try:
            step = steps.send(passes(step[0], len(tried)))
        except StopIteration as end:
            return end.value, tried


class Search(unittest.TestCase):
    def test_limit_is_confirmed_three_times_on_both_sides(self):
        for capacity in (8, 40, 64, 100, 135, 200):
            with self.subTest(capacity=capacity):
                limit, tried = run(lambda calls, _, most=capacity: calls <= most)
                self.assertEqual(limit, capacity // STEP * STEP)
                self.assertGreaterEqual(tried.count((limit, CONFIRM)), 3)
                self.assertGreaterEqual(tried.count((limit + STEP, CONFIRM)), 3)

    def test_one_slow_short_replay_does_not_end_the_search(self):
        limit, _ = run(lambda calls, n: n != 1 and calls <= 64)
        self.assertEqual(limit, 64)

    def test_unstable_limit_steps_down(self):
        seen = []

        def flaky(calls, _):
            seen.append(calls)
            return calls < 64 or (calls == 64 and seen.count(64) < 3)

        self.assertEqual(run(flaky)[0], 56)

    def test_nothing_passes(self):
        self.assertEqual(run(lambda *_: False)[0], 0)

    def test_everything_passes_without_an_upper_bound(self):
        limit, tried = run(lambda *_: True)
        self.assertEqual(limit, 256)
        self.assertEqual(tried[-3:], [(256, CONFIRM)] * 3)

    def test_headroom(self):
        self.assertEqual([rated(n) for n in (0, 4, 8, 64, 136)], [0, 4, 8, 48, 96])


class Verdict(unittest.TestCase):
    def test_overload_and_empty_recordings_fail(self):
        self.assertFalse(judge([])["pass"])
        rows = [{"event": "start"}, {"event": "overload"}]
        self.assertEqual(judge(rows)["reason"], "overload")

    def test_slow_first_reply_fails_but_stays_steady(self):
        total = {"event": "complete", "p99_ms": 4, "p999_ms": 30}
        late = {"pass": False, "reason": "first reply", "worst_interval_ms": 5}
        with patch("campaign.evaluate", return_value=late):
            outcome = judge([{"event": "start"}, total])
            self.assertEqual((outcome["pass"], outcome["steady"]), (False, True))
            for slow in ({"p99_ms": 21}, {"p999_ms": 41}):
                self.assertFalse(judge([{"event": "start"}, total | slow])["steady"])

    def test_tail_limit_applies_after_the_scored_rules(self):
        within = {"pass": True, "reason": "within budget", "worst_interval_ms": 5}
        total = {"event": "complete", "p99_ms": 4, "p999_ms": 41}
        with patch("campaign.evaluate", return_value=within):
            self.assertFalse(judge([{"event": "start"}, total])["pass"])

    def test_growth_ignores_the_first_hour_and_flags_a_leak(self):
        def hour(fds):
            return [{"fds": fds, "threads": 10, "anon_kb": 1000}] * 60

        self.assertIsNone(growth(hour(100) * 2))
        steady = growth(hour(50) + hour(100) + hour(101))
        self.assertEqual(leaks(steady), [])
        self.assertEqual(leaks(growth(hour(100) + hour(100) + hour(110))), ["fds"])

    def test_a_stopped_machine_leaves_a_pause(self):
        command = [sys.executable, Path(__file__).with_name("pauses.py")]
        with subprocess.Popen(command, stdout=subprocess.PIPE, text=True) as watcher:
            time.sleep(0.5)
            watcher.send_signal(signal.SIGSTOP)
            time.sleep(0.3)
            watcher.send_signal(signal.SIGCONT)
            time.sleep(0.1)
            watcher.kill()
            rows = [json.loads(line) for line in watcher.stdout]
        self.assertGreater(max(row["late_ms"] for row in rows), 200)


if __name__ == "__main__":
    unittest.main()
