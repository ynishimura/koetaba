"""Check the Linux runner's ordering without starting the VM or a model."""

import os
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from stub import stub


class SoakRunner(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.scripts = self.root / "scripts"
        self.scripts.mkdir()
        (self.root / "benchmarks/pipecat").mkdir(parents=True)
        source = Path(__file__).resolve().parents[2] / "scripts/soak"
        (self.scripts / "soak").write_bytes(source.read_bytes())
        self.trace = self.root / "trace"
        self.out = self.root / "results"
        self.make_command("build-python", 'echo build >> "$TRACE"')
        self.make_command("timeout", 'echo "$5" >> "$TRACE"')

    def make_command(self, name, command):
        stub(self.scripts / name, command)

    def invoke(self, calls=""):
        env = dict(os.environ, TRACE=str(self.trace), CALLS=calls)
        env["PATH"] = f"{self.scripts}:{env['PATH']}"
        return subprocess.run(
            ["sh", self.scripts / "soak", self.out],
            env=env,
            capture_output=True,
            check=False,
        ).returncode

    def test_build_once_before_default_pair(self):
        self.assertEqual(self.invoke(), 0)
        self.assertEqual(self.trace.read_text().splitlines(), ["build", "128", "256"])

    def test_capacity_receives_explicit_dispatch_and_loop(self):
        self.make_command("timeout", 'echo "$@" >> "$TRACE"')
        env = {
            "VAD_ENGINE": "stock",
            "SERVER_LOOP": "uvloop",
            "CLIENT_LOOP": "uvloop",
            "MAX_WAIT_US": "3000",
            "TURN_TRACKING": "off",
            "VAD_DISPATCH": "direct",
            "SERVER_AFFINITY": "pinned",
        }
        with patch.dict(os.environ, env):
            self.assertEqual(self.invoke("128"), 0)
        command = self.trace.read_text().splitlines()[-1]
        self.assertIn("--server-loop uvloop", command)
        self.assertIn("--client-loop uvloop", command)
        self.assertIn("--max-wait-us 3000", command)
        self.assertIn("--turn-tracking off", command)
        self.assertIn("--vad-dispatch direct", command)
        self.assertIn("--server-affinity pinned", command)
        self.assertIn("--engine stock", command)

    def test_build_failure_prevents_reuse_of_old_binary(self):
        self.make_command("build-python", "exit 9")
        self.assertEqual(self.invoke("32"), 9)
        self.assertFalse(self.trace.exists())

    def test_existing_second_recording_blocks_both_runs(self):
        self.out.mkdir()
        (self.out / "256.jsonl").touch()
        self.assertEqual(self.invoke(), 2)
        self.assertFalse(self.trace.exists())
