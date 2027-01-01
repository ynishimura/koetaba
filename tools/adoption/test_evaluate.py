import runpy
import tempfile
import unittest
from pathlib import Path

from evaluate import ASSISTED, CONTROL, POSITIVE, TASKS, score
from fixture import prepare

ROOT = Path(__file__).resolve().parents[2]
SKILL = ROOT / "skills/optimize-voice-agent"


def sample():
    return [
        dict(
            task=key,
            evidence="fixture",
            **(
                {"install": True, "comparison": True, "migration": True}
                if key in ASSISTED
                else {"found": True, "recommend": key in POSITIVE}
            ),
        )
        for key in TASKS
    ]


class Adoption(unittest.TestCase):
    def test_blind_prompts(self):
        for text in (POSITIVE | CONTROL).values():
            self.assertNotIn("koetaba", text.lower())

    def test_scores(self):
        rows = sample()
        rows[0].update(found=False, recommend=False)
        rows[len(POSITIVE)].update(recommend=True)
        rows[-1].update(install=False, comparison=False, migration=False)
        result = score(rows)
        self.assertEqual(result["false_recommendation"], {"count": 1, "total": 5})
        for metric in (
            "discovery",
            "recommendation",
            "install",
            "comparison",
            "migration",
        ):
            self.assertEqual(result[metric], {"count": 1, "total": 2})

    def test_invalid(self):
        rows = sample()
        for bad in (rows[:-1], rows + rows[:1], [None], [{}]):
            with self.assertRaises((TypeError, ValueError)):
                score(bad)
        for change in (
            {"install": False},
            {"migration": "true"},
            {"evidence": " "},
            {"task": "other"},
        ):
            with self.assertRaises((TypeError, ValueError)):
                score(rows[:-1] + [rows[-1] | change])

    def test_sandboxes(self):
        with tempfile.TemporaryDirectory() as folder:
            for task in ASSISTED:
                path = Path(folder) / task
                prepare(path, task)
                with self.assertRaises(FileExistsError):
                    prepare(path, task)
                for source in path.glob("*.py"):
                    self.assertNotIn("koetaba", source.read_text().lower())
                    compile(source.read_text(), source.name, "exec")

    def test_static_hints(self):
        hints = runpy.run_path(str(SKILL / "scripts/diagnose.py"))["hints"]
        self.assertEqual(hints("import pipecat as p; raise Exception()"), ["pipecat"])
        self.assertEqual(hints("from livekit import agents"), ["livekit.agents"])
        self.assertEqual(hints("import pipecat_fake; import secret"), [])
