"""An isolated passing point cannot establish a maximum."""

import unittest

from limits import compare


def trial(engine, calls, passed):
    return {
        "start": {
            "engine": engine,
            "calls": calls,
            "workers": 4,
            "turnover": 60,
            "seconds": 3600,
            "fixture_sha256": ["in", "out"],
            "fingerprint": "abc",
            "server_cpus": list(range(8)),
            "client_cpus": [8, 9],
            "max_wait_us": 3000 if engine == "koetaba" else None,
        },
        "status": "complete",
        "complete": {"states_sha256": str(calls), "first_after_join_p99_ms": 10},
        "budget": {"pass": passed},
    }


class Limits(unittest.TestCase):
    def setUp(self):
        self.trials = [
            trial("stock", 128, True),
            trial("stock", 132, False),
            trial("koetaba", 256, True),
            trial("koetaba", 260, False),
        ]

    def test_both_edges_need_the_next_load(self):
        self.assertIsNone(compare(self.trials[:-1])["ratio"])
        self.assertEqual(compare(self.trials)["ratio"], 2)
        self.trials[-1]["start"]["calls"] = 288
        self.assertIsNone(compare(self.trials)["ratio"])

    def test_higher_stock_limit_changes_the_answer(self):
        self.trials[1]["budget"]["pass"] = True
        self.trials.append(trial("stock", 136, False))
        self.assertLess(compare(self.trials)["ratio"], 2)

    def test_overload_is_a_failure_but_truncation_is_unknown(self):
        last = self.trials[-1]
        last.pop("complete")
        last.pop("budget")
        last["status"] = "incomplete"
        with self.assertRaises(ValueError):
            compare(self.trials)
        last["status"] = "overload"
        self.assertEqual(compare(self.trials)["ratio"], 2)

    def test_unstable_or_nonmonotone_runs_do_not_establish_a_ratio(self):
        for count in (120, 128):
            group = self.trials + [trial("stock", count, False)]
            self.assertIsNone(compare(group)["ratio"])

    def test_different_settings_or_states_are_not_comparable(self):
        for key in (
            "fingerprint",
            "seconds",
            "fixture_sha256",
            "client_cpus",
            "workers",
            "turnover",
        ):
            with self.subTest(key=key), self.assertRaises(ValueError):
                extra = trial("koetaba", 128, True)
                extra["start"][key] = 0
                compare(self.trials + [extra])
        extra = trial("koetaba", 128, True)
        extra["complete"]["states_sha256"] = "other"
        with self.assertRaises(ValueError):
            compare(self.trials + [extra])

    def test_invalid_data_does_not_establish_a_failure_boundary(self):
        for row in self.trials:
            row["start"]["client_cpus"] = [7, 8]
        with self.assertRaises(ValueError):
            compare(self.trials)
        for row in self.trials:
            row["start"]["client_cpus"] = [8, 9]
        self.trials[1]["complete"].pop("first_after_join_p99_ms")
        with self.assertRaises(ValueError):
            compare(self.trials)
