"""Break a copy of a released package on purpose. KOETABA_RELEASE is its site-packages."""

import os
import shutil
import tempfile
import unittest
from pathlib import Path

from check import api_breaks, cli_breaks

RELEASE = Path(os.environ["KOETABA_RELEASE"])


class Api(unittest.TestCase):
    def changed(self, *edits):
        """Apply (file, old, new) edits to a copy and compare it with the release."""
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        shutil.copytree(RELEASE / "koetaba", directory / "koetaba")
        for name, old, new in edits:
            path = directory / "koetaba" / name
            text = path.read_text()
            self.assertIn(old, text)
            path.write_text(text.replace(old, new))
        return api_breaks(RELEASE, directory)

    def both(self, old, new, source="__init__.py"):
        return [(source, old, new), ("__init__.pyi", old, new)]

    def test_the_release_is_compatible_with_itself(self):
        self.assertEqual(self.changed(), [])

    def test_additions_are_compatible(self):
        found = self.changed(
            (
                "_pool.py",
                "telemetry=False,\n    ):",
                "telemetry=False,\n        rate=16000,\n    ):",
            ),
            (
                "__init__.pyi",
                "telemetry: bool = False,",
                "telemetry: bool = False,\n        rate: int = 16000,",
            ),
            (
                "__init__.pyi",
                "class QueueFull(RuntimeError): ...",
                "class QueueFull(RuntimeError): ...\nclass Added: ...",
            ),
            *self.both('"VadStream",\n]', '"VadStream",\n    "Added",\n]'),
            (
                "__init__.py",
                "class InferenceError",
                "class Added:\n    pass\n\n\nclass InferenceError",
            ),
        )
        self.assertEqual(found, [])

    def test_breaks_are_reported(self):
        cases = {
            "StreamClosed": [
                *self.both('    "StreamClosed",\n', ""),
                ("__init__.py", "class StreamClosed(", "class _StreamClosed("),
                ("__init__.pyi", "class StreamClosed(RuntimeError): ...\n", ""),
            ],
            "SharedVADAnalyzer": [
                (
                    "__init__.pyi",
                    "from .pipecat import SharedVADAnalyzer as SharedVADAnalyzer\n",
                    "",
                ),
            ],
            "rate": [
                ("_pool.py", "def stream(self):", "def stream(self, rate):"),
                ("__init__.pyi", "def stream(self)", "def stream(self, rate: int)"),
            ],
            "use_reader": [
                ("_pool.py", "        use_reader=True,\n", ""),
                ("__init__.pyi", "        use_reader: bool = True,\n", ""),
            ],
            "max_batch_size": [
                ("_pool.py", "max_batch_size=8", "max_batch_size=4"),
                ("__init__.pyi", "max_batch_size: int = 8", "max_batch_size: int = 4"),
            ],
            "InferenceError": self.both(
                "InferenceError(RuntimeError)", "InferenceError(Exception)"
            ),
            "latency_budget_ms": [
                ("_pool.py", "        latency_budget_ms=None,\n", ""),
                (
                    "__init__.pyi",
                    "        latency_budget_ms: float | None = None,\n",
                    "",
                ),
            ],
            "queue_full": self.both("    queue_full: int\n", "", "_pool.py"),
            "closed": [
                ("pipecat.py", "def closed(", "def _closed("),
                ("pipecat.pyi", "def closed(", "def _closed("),
            ],
        }
        for name, edits in cases.items():
            with self.subTest(name):
                found = self.changed(*edits)
                self.assertTrue(any(name in line for line in found), found)


RELEASED_CLI = {
    (): (0, "OK  2 windows on two streams, silence score 0.001670\n", ""),
    ("--version",): (0, "koetaba 0.1.0\n", ""),
    ("--model", "missing.onnx"): (1, "", "Koetaba check failed"),
    ("--runtime", "."): (1, "", "Koetaba check failed"),
    ("--unknown",): (2, "", "usage"),
    ("--help",): (0, "usage: [-h] [--version]\n  --model MODEL\n", ""),
}


class Cli(unittest.TestCase):
    def breaks(self, **changes):
        new = RELEASED_CLI | {tuple(k.split()): v for k, v in changes.items()}
        return cli_breaks(
            "old",
            "new",
            lambda env, *args: (RELEASED_CLI if env == "old" else new)[args],
        )

    def test_versions_scores_and_new_flags_may_change(self):
        self.assertEqual(
            self.breaks(
                **{
                    "--version": (0, "koetaba 0.1.1\n", ""),
                    "": (
                        0,
                        "OK  2 windows on two streams, silence score 0.001671\n",
                        "",
                    ),
                    "--help": (
                        0,
                        "usage: [-h] [--version]\n  --model MODEL\n  --json\n",
                        "",
                    ),
                }
            ),
            [],
        )

    def test_changed_behavior_is_reported(self):
        for name, change in {
            "exit status 0 became 1": {"": (1, "", "no model")},
            "'koetaba N' became": {"--version": (0, "N\n", "")},
            "exit status 1 became 0": {"--model missing.onnx": (0, "", "")},
            "--model: removed": {"--help": (0, "usage: [-h] [--version]\n", "")},
        }.items():
            with self.subTest(name):
                found = self.breaks(**change)
                self.assertEqual(len(found), 1, found)


if __name__ == "__main__":
    unittest.main()
