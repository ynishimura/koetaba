"""Break an installation in known ways and check what `koetaba doctor` says."""

import json
import os
import platform
import re
import struct
import subprocess
import sys
import tempfile
import unittest
from importlib.resources import files
from pathlib import Path
from unittest.mock import patch

import koetaba
from koetaba import _doctor

ROOT = Path(__file__).resolve().parents[2]
MODEL = Path(str(files("pipecat.audio.vad.data") / "silero_vad.onnx"))
SECRET = "sentinel-4f1c"


def elf(machine):
    return (
        b"\x7fELF\x02\x01\x01" + bytes(9) + struct.pack("<HH", 3, machine) + bytes(64)
    )


class Doctor(unittest.TestCase):
    def setUp(self):
        # Nothing from this directory name may reach a report.
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory())) / SECRET
        self.directory.mkdir()

    def file(self, name, data):
        path = self.directory / name
        path.write_bytes(data)
        return path

    def run_doctor(self, *args):
        done = subprocess.run(
            [sys.executable, "-m", "koetaba", "doctor", *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=90,
            env=os.environ | {"API_TOKEN": SECRET},
        )
        self.assertNotIn(SECRET, done.stdout + done.stderr)
        self.assertNotIn(str(Path.home()), done.stdout + done.stderr)
        return done

    def report(self, *args, code=0):
        done = self.run_doctor("--json", *args)
        self.assertEqual(done.returncode, code, done.stdout + done.stderr)
        report = json.loads(done.stdout)
        self.assertEqual((report["schema"], report["ok"]), (1, code == 0))
        return {check["id"]: check for check in report["checks"]}

    def failed(self, name, *args, hint):
        checks = self.report(*args, code=1)
        self.assertEqual(checks[name]["status"], "failed", checks)
        self.assertRegex(checks[name]["detail"] + " " + checks[name]["fix"], hint)
        self.assertEqual(
            [i for i, check in checks.items() if check["status"] == "failed"], [name]
        )
        return checks

    def test_a_working_installation(self):
        checks = self.report()
        self.assertEqual(
            list(checks),
            [
                "python",
                "package",
                "pipecat",
                "prometheus",
                "opentelemetry",
                "runtime",
                "model",
                "inference",
            ],
        )
        for name in ("python", "package", "pipecat", "runtime", "model", "inference"):
            self.assertEqual(checks[name]["status"], "ok", checks[name])
        self.assertIn("v6.2.3", checks["model"]["detail"])
        mode = "callback" if platform.system() == "Windows" else "reader"
        self.assertIn(mode, checks["inference"]["detail"])
        self.assertRegex(self.run_doctor().stdout, r"(?m)^ok +inference")

    def test_explicit_files(self):
        checks = self.report("--model", MODEL, "--runtime", koetaba._runtime())
        self.assertIn("--runtime", checks["runtime"]["detail"])
        self.assertIn("--model", checks["model"]["detail"])

    def test_missing_files(self):
        self.failed("runtime", "--runtime", self.directory / "gone.so", hint="gone.so")
        self.failed("model", "--model", self.directory / "gone.onnx", hint="models.md")

    def test_a_library_for_another_processor(self):
        other = 62 if platform.machine() in ("arm64", "aarch64") else 183
        path = self.file("libonnxruntime.so", elf(other))
        name = {62: "x86_64", 183: "arm64"}[other]
        self.failed("runtime", "--runtime", path, hint=f"for Linux {name}")

    def test_files_that_are_not_what_they_claim(self):
        text = self.file("notes.txt", b"not a library")
        self.failed("runtime", "--runtime", text, hint="not a shared library")
        self.failed("model", "--model", text, hint="models.md")
        # A library, but another one. The interpreter's own extension will do.
        self.failed(
            "runtime", "--runtime", koetaba._native.__file__, hint="ONNX Runtime"
        )

    def test_a_truncated_model(self):
        path = self.file("cut.onnx", MODEL.read_bytes()[:100_000])
        self.failed("model", "--model", path, hint="models.md")

    def test_inference_that_never_ends(self):
        with (
            patch.object(_doctor, "PROBE", "import time; time.sleep(60)"),
            patch.object(_doctor, "TIMEOUT", 0.5),
        ):
            checks = {check.id: check for check in _doctor.diagnose(None, None)}
        self.assertEqual(checks["inference"].status, "failed")
        self.assertIn("0.5 seconds", checks["inference"].detail)

    def test_a_crash_is_not_a_pass(self):
        with patch.object(_doctor, "PROBE", "import os; os.abort()"):
            checks = {check.id: check for check in _doctor.diagnose(None, None)}
        self.assertEqual(checks["inference"].status, "failed")
        self.assertIn("stopped", checks["inference"].detail)

    def test_versions_outside_the_supported_range(self):
        real = _doctor.version
        for package, name, status in (
            ("pipecat-ai", "pipecat", "failed"),
            ("onnxruntime", "runtime", "failed"),
        ):
            with (
                self.subTest(package),
                patch.object(
                    _doctor,
                    "version",
                    lambda p, package=package: "1.0.0" if p == package else real(p),
                ),
            ):
                checks = {check.id: check for check in _doctor.diagnose(None, None)}
                self.assertEqual(checks[name].status, status)
                self.assertIn("1.0.0", checks[name].detail)

    def test_missing_packages(self):
        with patch.object(_doctor, "installed", lambda package: None):
            checks = {check.id: check for check in _doctor.diagnose(None, None)}
        self.assertEqual(checks["pipecat"].status, "optional")
        self.assertEqual(checks["runtime"].status, "failed")
        self.assertEqual(checks["model"].status, "failed")
        self.assertEqual(checks["inference"].status, "skipped")
        self.assertIn("koetaba[pipecat]", checks["model"].fix)

    def test_known_models_match_the_guide(self):
        guide = (ROOT / "docs/models.md").read_text(encoding="utf-8")
        rows = re.findall(
            r"^\| (v[\d.]+)[^|]*\| `([0-9a-f]{64})` \|$", guide, re.MULTILINE
        )
        self.assertEqual({sha: name for name, sha in rows}, _doctor.MODELS)

    def test_the_first_command_still_works(self):
        for args, code, words in (
            ((), 0, "OK  2 windows on two streams"),
            (("--version",), 0, f"koetaba {koetaba.__version__}"),
            (("--model", MODEL), 0, "OK"),
            (("--json",), 2, "doctor"),
            (("dcotor",), 2, "doctor"),
        ):
            with self.subTest(args):
                done = subprocess.run(
                    [sys.executable, "-m", "koetaba", *args],
                    check=False,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(done.returncode, code, done.stderr)
                self.assertIn(words, done.stdout + done.stderr)


if __name__ == "__main__":
    unittest.main()
