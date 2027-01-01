import json
import unittest
from pathlib import Path

from verify import verify

PILOT = Path(__file__).with_name("pilot")


def read(task="factory"):
    return json.loads((PILOT / f"{task}.json").read_text(encoding="utf-8"))


class TrialEvidence(unittest.TestCase):
    def test_decisions(self):
        self.assertEqual(verify(read(), "factory"), 6000)
        self.assertEqual(verify(read("pipeline"), "pipeline"), 24000)

    def test_missing_pair(self):
        report = read()
        del report["trials"][-2:]
        with self.assertRaisesRegex(ValueError, "missing trials"):
            verify(report, "factory")

    def test_wrong_load(self):
        with self.assertRaisesRegex(ValueError, "wrong benchmark"):
            verify(read(), "pipeline")

    def test_partial_or_changed_decisions(self):
        for data in ("", "00" * 250):
            report = read()
            report["trials"][0]["states"]["0"] = data
            with self.assertRaisesRegex(ValueError, "decisions"):
                verify(report, "factory")

    def test_bad_trial(self):
        for change in (
            {"error": "timeout"},
            {"pair": 4},
            {"replies": 0},
            {"windows": 0},
            {"reply_p99_ms": float("nan")},
            {"input_sha256": "a" * 64},
        ):
            report = read()
            report["trials"][0].update(change)
            with self.assertRaises(ValueError):
                verify(report, "factory")


class DiscoveryLinks(unittest.TestCase):
    def test_context_folders(self):
        root = PILOT.parents[2]
        config = json.loads((root / "context7.json").read_text(encoding="utf-8"))
        for folder in config["folders"]:
            self.assertTrue((root / folder).is_dir(), folder)

    def test_repository_index(self):
        root = PILOT.parents[2]
        prefix = "https://raw.githubusercontent.com/ynishimura/koetaba/main/"
        index = (root / "llms.txt").read_text(encoding="utf-8")
        self.assertIn(prefix + "docs/silero-memory.md", index)
        for line in index.splitlines():
            if prefix in line:
                path = line.split(prefix, 1)[1].split(")", 1)[0]
                self.assertTrue((root / path).is_file(), path)
