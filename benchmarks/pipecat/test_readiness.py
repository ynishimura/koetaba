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
            {"id": 2, "name": name, "conclusion": end, "head_sha": COMMIT}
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


def replay(*, rounds=6, windows=3750, source=SOURCES, **pair):
    """A complete replay in which the shared worker cost more CPU time."""
    pair = {
        "eligible": True, "cpu_saved_pct": -5, "pss_saved_pct": 40, "flag_errors": 0,
        "jobs_with_shifted_events": 0, "jobs_with_duration_changes": 0,
    } | pair  # fmt: skip
    names = ("koetaba/shared.py", "livekit/plugins/koetaba/vad.py")
    return {
        "plan": {"fingerprint": source, "rate": 16000, "preload": "unset", "warm": 188},
        "environment": {"code": readiness.replayed(names)},
        "rounds": [
            {
                "calls": calls,
                "round": i,
                "order": ["DSABC", "ACBSD", "DSBAC", "BCASD", "DSCAB", "CBASD"][i % 6],
                "rows": {
                    arm: {"windows": calls * windows, "events_ms": {"p99": 9}}
                    for arm in "DSABC"
                },
                "comparisons": dict.fromkeys(readiness.PAIRS, pair),
            }
            for calls in readiness.JOBS
            for i in range(rounds)
        ],
    }


def hours(source=SOURCES, seconds=3600, **shared):
    """An hour of 16 calls with each detector. The shared worker cost more."""
    runs = []
    for arm, detector in ("D", "agents.inference"), ("S", "plugins.koetaba"):
        minute = {"n": 30000, "p99": 4.0}
        runs.append(
            {
                "plan": {"arm": arm, "calls": 16, "seconds": seconds},
                "environment": {"code": readiness.replayed(["koetaba/shared.py"])},
                "detectors": [f"livekit.{detector}.vad"],
                "minutes": [minute | {"minute": i + 1} for i in range(60)],
                "problems": [],
                "events_ms": minute,
                "jobs": 976,
                "behind_s": 0.0,
                "left_over": 0,
                "usage": {"agents_cpu_s": 900, "worker_cpu_s": 0, "pss_mib": 1200},
            }
        )
    pool = {"queue_full": 0, "inference_errors": 0, "inflight": 0}
    runs[1] |= {"worker": {"pool": pool}} | shared
    runs[1]["usage"] = runs[1]["usage"] | {"worker_cpu_s": 200}
    return {"fingerprint": source, "runs": runs}


def network(commit=COMMIT, ended=0.5):
    rows = {
        side: [
            {kind: float(value) if "." in value else int(value), "ended_after": ended}
            for kind, value in map(str.split, names)
        ]
        for side, names in readiness.NETWORKS.items()
    }
    return {"commit": commit} | rows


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
        self.save("livekit-jobs.json", replay())
        self.save("livekit-rooms.json", hours())
        self.save("livekit-media.json", network())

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
            if name != file:
                self.assertEqual(row["result"], "pass", row)

    def test_complete_evidence_passes_and_reports_its_hash(self):
        rows = self.results()
        self.assertEqual({row["result"] for row in rows.values()}, {"pass"}, rows)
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

    def test_the_newest_run_of_a_check_counts(self):
        # GitHub lists the newest first.
        runs = github()["check_runs"]
        old = runs[0] | {"id": 1, "conclusion": "cancelled"}
        self.save("github.json", {"check_runs": [*runs, old]})
        self.only("github.json", "pass", "")
        new = runs[0] | {"id": 3, "conclusion": "failure"}
        self.save("github.json", {"check_runs": [new, *runs]})
        self.only("github.json", "fail", "failure")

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

    def test_a_slower_shared_worker_is_evidence_and_shows_its_cost(self):
        self.save("livekit-jobs.json", replay(eligible=False))
        row = self.results()["livekit-jobs.json"]
        self.assertEqual(row["result"], "pass")
        shown = row["detail"]["min, median and max of the rounds"]
        shared = shown["shared_vs_builtin"][64]
        self.assertEqual(shared["CPU time saved, %"], [-5, -5, -5])
        self.assertEqual(shared["rounds within 20 ms"], "0/6")

    def test_livekit_jobs_without_a_control_or_enough_work(self):
        missing = replay()
        del missing["rounds"][0]["rows"]["D"]
        for detail, evidence in {
            "KeyError: 'D'": missing,
            "'too short': [1, 2, 4, 8, 16, 32, 64]": replay(rounds=5),
            "'too short': [1, 2, 4, 8, 16, 32, 64], ": replay(windows=130),
            "shared_vs_plugin at 64": replay(flag_errors=1),
        }.items():
            with self.subTest(detail):
                self.save("livekit-jobs.json", evidence)
                self.only("livekit-jobs.json", "fail", detail)

    def test_livekit_jobs_require_a_complete_rotation_and_warmup(self):
        for wrong in ({"round": 0}, {"order": "CBASD"}, {"order": "ACB"}):
            evidence = replay()
            evidence["rounds"][1].update(wrong)
            self.save("livekit-jobs.json", evidence)
            self.only("livekit-jobs.json", "fail", "wrong order")
        evidence = replay()
        evidence["plan"]["warm"] = 187
        self.save("livekit-jobs.json", evidence)
        self.only("livekit-jobs.json", "fail", "warm-up")

    def test_livekit_jobs_of_other_sources(self):
        self.save("livekit-jobs.json", replay(source="d" * 64))
        self.only("livekit-jobs.json", "stale", "d" * 64)
        other = replay()
        other["environment"]["code"]["koetaba/shared.py"] = "e" * 64
        self.save("livekit-jobs.json", other)
        self.only("livekit-jobs.json", "stale", "e" * 64)

    def test_an_hour_of_rooms_may_cost_more_and_has_to_be_whole(self):
        shown = self.results()["livekit-rooms.json"]["detail"]
        self.assertEqual(shown["S"]["CPU time, s"], 1100)
        slow = [{"minute": i + 1, "n": 9, "p99": 21 * (i == 7)} for i in range(60)]
        without = hours()
        del without["runs"][0]
        other = hours()
        other["runs"][0]["plan"]["calls"] = 8
        for detail, evidence in {
            "D: not one hour": hours(seconds=600),
            "S: a minute is missing": hours(minutes=slow[:59]),
            "'minutes over 20 ms': [8]": hours(minutes=slow),
            "S: call 3-1 had no job": hours(problems=["call 3-1 had no job"]),
            "S: unexpected detectors": hours(detectors=["livekit.plugins.silero.vad"]),
            "KeyError: 'D'": without,
            "different plans": other,
        }.items():
            with self.subTest(detail):
                self.save("livekit-rooms.json", evidence)
                self.only("livekit-rooms.json", "fail", detail)
        self.save("livekit-rooms.json", hours(source="d" * 64))
        self.only("livekit-rooms.json", "stale", "d" * 64)

    def test_livekit_media_that_was_cut_short_or_left_speech_active(self):
        self.save("livekit-media.json", network(COMMIT + "-dirty"))
        self.only("livekit-media.json", "stale", "-dirty")
        self.save("livekit-media.json", network() | {"python": []})
        self.only("livekit-media.json", "fail", "python outage 45")
        self.save("livekit-media.json", network(ended=2.1))
        self.only("livekit-media.json", "fail", "go outage 20")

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
