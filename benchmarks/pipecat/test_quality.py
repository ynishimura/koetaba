"""Never award points for lost evidence or a failed advisory lookup."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event

from capacity import fingerprint
from quality import advisories, assess, check_load


class Quality(unittest.TestCase):
    def test_wheel_assets_in_windows_and_unix_virtualenvs(self):
        from quality import wheel_assets

        for layout, library in (
            ("Lib/site-packages", "onnxruntime.dll"),
            ("lib/python3.13/site-packages", "libonnxruntime.so.1.32.0"),
            ("lib/python3.13/site-packages", "libonnxruntime.1.32.0.dylib"),
        ):
            with self.subTest(library=library), TemporaryDirectory() as temp:
                site = Path(temp) / layout
                runtime = site / "onnxruntime/capi" / library
                model = site / "pipecat/audio/vad/data/silero_vad.onnx"
                for file in (runtime, model):
                    file.parent.mkdir(parents=True)
                    file.touch()
                self.assertEqual(wheel_assets(Path(temp)), (runtime, model))

    def test_python_and_rust_versions_must_agree(self):
        from check_dist import GO_FILES, ROOT, check_versions

        with TemporaryDirectory() as temp:
            root = Path(temp)
            manifests = ("Cargo.toml", "bindings/python/Cargo.toml", "bindings/python/pyproject.toml")
            for path in (*manifests, *GO_FILES):
                (root / path).parent.mkdir(parents=True, exist_ok=True)
                (root / path).write_bytes((ROOT / path).read_bytes())
            check_versions(root)
            for path in ("bindings/python/Cargo.toml", "bindings/python/pyproject.toml"):
                original = (root / path).read_text()
                with self.subTest(path=path), self.assertRaisesRegex(ValueError, "version"):
                    (root / path).write_text(original.replace('version = "', 'version = "99.', 1))
                    check_versions(root)
                (root / path).write_text(original)
            version = check_versions(root)
            for path in GO_FILES:
                original = (root / path).read_text()
                with self.subTest(path=path), self.assertRaisesRegex(ValueError, path):
                    (root / path).write_text(original.replace(version, "99.0.0", 1))
                    check_versions(root)
                (root / path).write_text(original)

    def test_functional_mode_skips_load_evidence_and_never_awards_a_score(self):
        from unittest.mock import patch

        import quality

        with patch.object(quality, "assess") as run:
            run.return_value = {"score": 70, "failed": []}
            report = quality.run_suite(None)
            self.assertIsNone(report["score"])
            self.assertEqual(report["skipped"], ["calls128", "calls256"])
            self.assertEqual(
                [name for name, _, _ in run.call_args.args[0]],
                ["ci", "lint", "wheel", "rustsec", "osv"],
            )
            run.return_value = {"score": 70, "failed": ["calls128", "calls256"]}
            report = quality.run_suite(Path("missing"))
            self.assertEqual(report["score"], 70)
            loads = [r[0] for r in run.call_args.args[0][-2:]]
            self.assertEqual(loads, ["calls128", "calls256"])

    def test_sources_changed_during_checks_invalidate_the_score(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            for path in (
                "bindings/go/native.go",
                "bindings/go/loader.h",
                "integrations/livekit-go/detector.go",
                "scripts/package-go",
                "scripts/zig-cc-2.28",
                "scripts/check-go-sdk",
                "bindings/go/src/lib.rs",
                "examples/go/main.go",
                "examples/livekit-go/go.mod",
                "examples/livekit-go/go.sum",
                "examples/livekit-agents/uv.lock",
                "examples/shared-worker/README.md",
                "scripts/check-livekit",
                "examples/livekit/uv.lock",
                "scripts/check-native",
                "bindings/python/README.md",
                "bindings/python/THIRD-PARTY-LICENSES.txt",
                "docs/guide.md",
                "README.ja.md",
                "tests/stream_parity.rs",
                "benchmarks/pipecat/test_quality.py",
                "bindings/python/python/koetaba/__init__.pyi",
                "bindings/python/python/koetaba/py.typed",
            ):
                with self.subTest(path=path):
                    source = root / path
                    source.parent.mkdir(parents=True, exist_ok=True)
                    source.write_text("before")

                    def edit(source=source):
                        source.write_text("edited")
                        return "ok"

                    result = assess([("ci", 100, edit)], root=root)
                    self.assertEqual(result["score"], 0)
                    self.assertEqual(result["failed"], ["sources"])
                    self.assertTrue(result["checks"][0]["passed"])
                    self.assertIn("changed", result["checks"][-1]["detail"])

    def test_generated_files_do_not_invalidate_the_score(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)

            def build():
                for path in (
                    "bindings/go/target/out.rs",
                    "benchmarks/pipecat/.venv/module.py",
                    "bindings/python/python/koetaba/_native.abi3.so",
                    "benchmarks/pipecat/results/128.jsonl",
                ):
                    output = root / path
                    output.parent.mkdir(parents=True)
                    output.write_text("generated")
                return "ok"

            result = assess([("wheel", 100, build)], root=root)
            self.assertEqual(result["score"], 100)
            self.assertEqual(result["failed"], [])

    def test_audits_overlap_ci_and_keep_report_order(self):
        audit_started, ci_started = Event(), Event()

        def ci():
            ci_started.set()
            self.assertTrue(audit_started.wait(timeout=3))
            return "tested"

        def audit():
            audit_started.set()
            self.assertTrue(ci_started.wait(timeout=3))
            raise RuntimeError("offline")

        result = assess([("ci", 35, ci), ("osv", 10, audit)])
        self.assertEqual(result["score"], 35)
        self.assertEqual(result["failed"], ["osv"])
        self.assertEqual([row["name"] for row in result["checks"]], ["ci", "osv"])
        self.assertGreaterEqual(result["duration_s"], 0)

    def test_progress_keeps_unfinished_trials_separate_from_results(self):
        from quality import progress

        start = {"event": "start", "calls": 128, "seconds": 3600}
        interval = {"event": "interval", "end": 60, "p99_ms": 3}
        late = {**interval, "end": 120, "p99_ms": 44}
        active = progress([start, interval, late])
        self.assertEqual(active["status"], "incomplete")
        self.assertEqual(active["seconds_recorded"], 120)
        self.assertEqual(active["minutes_in_budget"], 1)
        self.assertNotIn("p99_ms", active)
        stop = {"event": "overload", "end": 180, "scheduled": 200, "received": 188}
        failed = progress([start, interval, late, stop])
        self.assertEqual(failed["status"], "overload")
        self.assertEqual(failed["outstanding"], 12)
        self.assertNotIn("p99_ms", failed)

    def test_advisory_result_is_mandatory(self):
        with self.assertRaises(ValueError):
            advisories({"results": []})
        package = {
            "package": {"name": "example"},
            "vulnerabilities": [{"id": "GHSA-test"}],
        }
        report = {"results": [{"packages": [package]}]}
        self.assertIn("GHSA-test", advisories(report)[0])

    def test_missing_framework_lock_does_not_pass_an_audit(self):
        project = Path("benchmarks/pipecat/uv.lock")
        report = {"results": [{"source": {"path": str(project)}, "packages": [{}]}]}
        with self.assertRaisesRegex(ValueError, "livekit"):
            advisories(report, [project, Path("examples/livekit/uv.lock")])

    def test_missing_runs_and_changed_code_do_not_pass(self):
        with TemporaryDirectory() as temp:
            file = Path(temp) / "128.jsonl"
            with self.assertRaises(FileNotFoundError):
                check_load(file, 128)
            file.write_text('{"event":"start","fingerprint":"old"}')
            with self.assertRaisesRegex(ValueError, "stale"):
                check_load(file, 128)

    def test_failure_does_not_prevent_remaining_checks(self):
        def broken():
            raise RuntimeError("no database")

        result = assess([("audit", 20, broken), ("tests", 80, lambda: "ok")])
        self.assertEqual(result["score"], 80)
        self.assertEqual(result["failed"], ["audit"])
        self.assertEqual(result["checks"][1]["detail"], "ok")

    def test_bad_minutes_are_attributed_without_adding_percentiles(self):
        start = {
            "event": "start",
            "calls": 1,
            "seconds": 3600,
            "turnover": 60,
            "server_cpus": [0],
            "client_cpus": [1],
            "fingerprint": fingerprint(),
        }
        intervals = [
            {
                "event": "interval",
                "end": i * 60,
                "frames": 3000,
                "p99_ms": 8,
                "send_p99_ms": 1,
                "after_send_p99_ms": 7,
            }
            for i in range(1, 61)
        ]
        intervals[3].update(p99_ms=25, after_send_p99_ms=23)
        intervals[8].update(p99_ms=75, send_p99_ms=31, after_send_p99_ms=70)
        total = {
            "event": "complete",
            "calls": 1,
            "frames": 180000,
            "sessions": 61,
            "replacements": 60,
            "windows": 112499,
            "p99_ms": 9,
            "first_after_join_p99_ms": 28,
        }
        with TemporaryDirectory() as temp:
            path = Path(temp) / "calls.jsonl"
            path.write_text("\n".join(map(json.dumps, [start, *intervals, total])))
            report = assess([("load", 15, lambda: check_load(path, 1))])
            self.assertEqual(report["score"], 0)
            detail = report["checks"][0]["detail"]
            self.assertEqual(detail["bad_intervals"], 2)
            self.assertEqual(detail["sender_over_budget"], 1)
            self.assertEqual(detail["after_send_over_budget"], 2)
            self.assertEqual(detail["worst_minute"], 9)
            self.assertEqual(detail["p99_ms"], 9)
            self.assertEqual(detail["first_after_join_p99_ms"], 28)
            for i in (3, 8):
                intervals[i].update(p99_ms=8, send_p99_ms=1, after_send_p99_ms=7)
            path.write_text("\n".join(map(json.dumps, [start, *intervals, total])))
            self.assertFalse(check_load(path, 1)["pass"])
            total.update(first_after_join_p99_ms=20)
            path.write_text("\n".join(map(json.dumps, [start, *intervals, total])))
            self.assertEqual(
                assess([("load", 15, lambda: check_load(path, 1))])["score"], 15
            )
            for engine in ("stock", "native"):
                other = dict(start, engine=engine)
                path.write_text("\n".join(map(json.dumps, [other, *intervals, total])))
                with self.assertRaisesRegex(ValueError, "default"):
                    check_load(path, 1)
            failure = {
                "event": "overload",
                "end": 120,
                "scheduled": 6000,
                "received": 5600,
            }
            minute = {**intervals[0], "p99_ms": 45, "after_send_p99_ms": 44}
            path.write_text("\n".join(map(json.dumps, [start, minute, failure])))
            diagnosis = check_load(path, 1)
            self.assertFalse(diagnosis["pass"])
            self.assertEqual(diagnosis["outstanding"], 400)
            self.assertEqual(diagnosis["intervals"], 1)
            self.assertEqual(diagnosis["bad_intervals"], 1)
            self.assertNotIn("p99_ms", diagnosis)
            path.write_text("[]")
            with self.assertRaises(ValueError):
                check_load(path, 1)
