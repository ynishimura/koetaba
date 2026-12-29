"""Evidence that is missing, stale, short or failed must never look like a pass."""

import json
import unittest
import unittest.mock
from pathlib import Path
from tempfile import TemporaryDirectory

import readiness
from capacity import FPS, segments

SOURCES, COMMIT = "a" * 64, "b" * 40


def recording(engine, calls, seconds=3600, **last):
    """A trial that kept every deadline. LAST changes its final event."""
    spans = [
        end - start for i in range(calls) for start, end in segments(i, seconds, 60)
    ]
    timing = {"p99_ms": 9, "send_p99_ms": 1, "after_send_p99_ms": 8}
    rows = [
        {
            "event": "start", "engine": engine, "fingerprint": SOURCES, "calls": calls,
            "seconds": seconds, "turnover": 60, "server_cpus": [0], "client_cpus": [1],
        }
    ]  # fmt: skip
    rows += [
        {"event": "interval", "end": end, "frames": 60 * FPS * calls, **timing}
        for end in range(60, seconds + 1, 60)
    ]
    done = {
        "event": "complete", "calls": calls, "frames": calls * seconds * FPS,
        "sessions": len(spans), "replacements": len(spans) - calls,
        "windows": sum(span * 20 // 32 for span in spans), **timing,
        "first_after_join_p99_ms": 12, "states_sha256": "c" * 64,
        "cpu_ns": 4 if engine == "koetaba" else 10,
        "peak_sampled_rss_bytes": 2 if engine == "koetaba" else 8,
    }  # fmt: skip
    return "\n".join(map(json.dumps, [*rows, done | last]))


def github(**ended):
    names = dict.fromkeys(readiness.PLATFORMS, "success") | ended
    return {
        "check_runs": [
            {"name": name, "conclusion": end, "head_sha": COMMIT}
            for name, end in names.items()
        ]
    }


def drill(**fault):
    faults = [{"fault": kind, "returned": 3} for kind in ("agent", "kill", "hang")] * 3
    return {
        "fingerprint": SOURCES,
        "budget": {"notice": 2, "returned": 15},
        "faults": [faults[0] | fault, *faults[1:]],
    }


def quality(**changed):
    names = ("ci", "lint", "wheel", "rustsec", "osv")
    checks = [{"name": name} for name in names]
    return {"fingerprint": SOURCES, "failed": [], "checks": checks} | changed


class Readiness(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.save("quality.json", quality())
        self.save("github.json", github())
        self.save("recovery.json", drill())
        self.save("128.jsonl", recording("koetaba", 128))
        self.save("256.jsonl", recording("koetaba", 256))
        self.save("stock-128.jsonl", recording("stock", 128))

    def save(self, name, value):
        text = value if isinstance(value, str) else json.dumps(value)
        (self.directory / name).write_text(text)

    def results(self):
        # The check of a recording compares it with the sources on disk.
        with unittest.mock.patch("quality.fingerprint", return_value=SOURCES):
            rows = readiness.judge(readiness.BEFORE, self.directory, SOURCES, COMMIT)
        return {row["file"]: row for row in rows}

    def only(self, file, result, detail):
        """The change shows in its own row and in no other."""
        rows = self.results()
        self.assertEqual(rows[file]["result"], result, rows[file])
        self.assertIn(detail, str(rows[file]["detail"]))
        for name, row in rows.items():
            if name != file and not name.startswith("livekit"):
                self.assertEqual(row["result"], "pass", row)

    def test_complete_evidence_passes_and_reports_its_hash(self):
        rows = self.results()
        self.assertEqual(
            [row["result"] for row in rows.values()], ["pass"] * 6 + ["missing"] * 2
        )
        self.assertEqual(len(rows["quality.json"]["sha256"]), 64)
        saved = rows["stock-128.jsonl"]["detail"]
        self.assertEqual(saved["CPU time saved by Koetaba, %"], 60)
        self.assertEqual(saved["peak memory saved by Koetaba, %"], 75)

    def test_a_missing_control(self):
        (self.directory / "stock-128.jsonl").unlink()
        self.only("stock-128.jsonl", "missing", "no evidence")

    def test_a_stale_report(self):
        self.save("quality.json", quality(fingerprint="d" * 64))
        self.only("quality.json", "stale", "d" * 64)

    def test_checks_of_another_commit(self):
        checks = github()
        checks["check_runs"][3]["head_sha"] = "e" * 40
        self.save("github.json", checks)
        self.only("github.json", "stale", "e" * 40)

    def test_a_failed_recovery_drill(self):
        self.save("recovery.json", drill(returned=15.1))
        self.only("recovery.json", "fail", "15.1")
        self.save("recovery.json", drill() | {"faults": drill()["faults"][:8]})
        self.only("recovery.json", "fail", "'cycles': 2")

    def test_a_skipped_platform_or_check(self):
        self.save("github.json", github(**{"wheel (macos-15)": "skipped"}))
        self.only("github.json", "fail", "wheel (macos-15)")
        self.save("github.json", github())
        self.save("quality.json", quality(checks=[{"name": "ci"}]))
        self.only("quality.json", "fail", "osv")

    def test_a_short_late_or_interrupted_hour(self):
        for name, trial in {
            "Need one hour": recording("koetaba", 256, seconds=60),
            "first reply p99": recording("koetaba", 256, first_after_join_p99_ms=48.5),
            "unequal work": recording("koetaba", 256, frames=1),
            "incomplete": recording("koetaba", 256).rpartition("\n")[0],
        }.items():
            with self.subTest(name):
                self.save("256.jsonl", trial)
                self.only("256.jsonl", "fail", name)

    def test_a_slow_control_is_evidence_and_another_decision_is_not(self):
        gave_up = recording("stock", 128, event="overload", end=60)
        self.save("stock-128.jsonl", gave_up)
        self.assertEqual(self.results()["stock-128.jsonl"]["result"], "pass")
        self.save("stock-128.jsonl", recording("stock", 128, p99_ms=2000))
        self.assertEqual(self.results()["stock-128.jsonl"]["result"], "pass")
        self.save("stock-128.jsonl", recording("stock", 128, states_sha256="f" * 64))
        self.only("stock-128.jsonl", "fail", "'same speech states': False")

    def test_a_file_that_nothing_checks_is_no_pass(self):
        self.save("livekit-jobs.json", {})
        self.assertEqual(self.results()["livekit-jobs.json"]["result"], "fail")

    def test_registry_checks_do_not_decide_readiness(self):
        for end, result in (("success", "pass"), ("cancelled", "fail")):
            jobs = [{"name": "plan", "conclusion": "success"}]
            jobs += [{"name": "python (macos-15)", "conclusion": end}]
            self.save("install.json", {"jobs": jobs})
            (row,) = readiness.judge(readiness.AFTER, self.directory, SOURCES, COMMIT)
            self.assertEqual(row["result"], result)
        self.assertFalse(set(readiness.AFTER) & set(readiness.BEFORE))


if __name__ == "__main__":
    unittest.main()
