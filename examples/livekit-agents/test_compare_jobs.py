"""Refuse to compare resource use when jobs did different work."""

import unittest

from compare_jobs import compare, summarize


def job():
    return {
        "pcm_sha256": "same",
        "speaking": [False, True, False],
        "transitions": [["START_OF_SPEECH", 512], ["END_OF_SPEECH", 1536]],
        "states": ["speaking", "listening"],
        "latency_ms": [2, 1, 4],
    }


class Comparison(unittest.TestCase):
    def test_counts_worker_and_tail(self):
        reference = summarize([job(), job()], [1, 2], [100, 100], [70, 70])
        shared = summarize([job(), job()], [0.5, 0.5, 1], [60, 60, 40], [50, 50, 20])
        self.assertEqual(shared["windows"], 6)
        self.assertEqual(shared["p99_ms"], 4)
        self.assertEqual(shared["cpu_seconds"], 2)
        self.assertEqual(shared["rss_bytes"], 160)
        savings = compare(reference, shared)
        self.assertAlmostEqual(savings["cpu_saved_pct"], 100 / 3)
        self.assertAlmostEqual(savings["uss_saved_pct"], 100 / 7)
        self.assertAlmostEqual(savings["rss_saved_pct"], 20)

    def test_worker_cannot_be_omitted(self):
        a = summarize([job()], [1], [100], [70])
        with self.assertRaises(ValueError):
            compare(a, a)

    def test_rejects_missing_or_mismatched_results(self):
        a = summarize([job()], [1], [100], [70])
        for change in (
            {"pcm_sha256": "other"},
            {"speaking": [True] * 3},
            {"transitions": [["START_OF_SPEECH", 512], ["END_OF_SPEECH", 1024]]},
            {"states": ["speaking"]},
            {"latency_ms": [1, 2]},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                compare(a, summarize([job() | change], [1, 1], [50, 20], [45, 15]))
        with self.assertRaises(ValueError):
            compare(a, summarize([job(), job()], [1, 1, 1], [50, 50, 20], [45, 45, 15]))


if __name__ == "__main__":
    unittest.main()
