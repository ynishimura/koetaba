"""The upgrade drill must notice a call that changed, and audio scored twice."""

import unittest
from contextlib import redirect_stdout
from io import StringIO

from upgrade import check

EXPECTED = {
    "0": {"states": [1, 2, 3, 3, 4, 1], "windows": 10},
    "1": {"states": [1, 1, 2, 3, 4, 1], "windows": 12},
}


class Check(unittest.TestCase):
    def fails(self, states, windows, message):
        ended = {"0": dict(EXPECTED["0"], states=states), "1": EXPECTED["1"]}
        with self.assertRaisesRegex(RuntimeError, message):
            check("drill", ended, EXPECTED, windows)

    def test_equal_calls_pass(self):
        with redirect_stdout(StringIO()) as shown:
            check("drill", EXPECTED, EXPECTED, 22)
        self.assertIn("22 windows", shown.getvalue())

    def test_another_calls_history_or_a_fresh_start_fails(self):
        self.fails(EXPECTED["1"]["states"], 22, "call 0 differs from stock at packet 1")
        self.fails([1, 2, 3, 1, 1, 1], 22, "at packet 3")

    def test_lost_audio_fails(self):
        self.fails([1, 2, 3], 22, "at packet the end")
        self.fails(EXPECTED["0"]["states"], 21, "21 windows scored instead of 22")

    def test_audio_scored_by_both_versions_fails(self):
        self.fails(EXPECTED["0"]["states"], 32, "32 windows scored instead of 22")


if __name__ == "__main__":
    unittest.main()
