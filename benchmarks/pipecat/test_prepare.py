"""Exercise the fixture script with no installed synthesizer or codec."""

import os
import shutil
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from stub import stub


class Prepare(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.audio = self.root / "benchmarks/pipecat/.audio"
        source = Path(__file__).resolve().parents[2]
        for path in ("benchmarks/pipecat/prepare.sh", "scripts/ci"):
            (self.root / path).parent.mkdir(parents=True)
            (self.root / path).symlink_to(source / path)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        for name in ("dirname", "mkdir", "mktemp", "mv", "rm", "cat"):
            (self.bin / name).symlink_to(shutil.which(name))
        self.command("uname", "echo Linux")
        self.command(
            "ffmpeg",
            'while [ "$1" != -i ]; do shift; done\n'
            'for output do :; done\ncat "$2" > "$output"',
        )

    def command(self, name, body):
        stub(self.bin / name, "set -eu\n" + body)

    def run_script(self, *args, ci=False):
        return subprocess.run(
            ["scripts/ci" if ci else "benchmarks/pipecat/prepare.sh", *args],
            cwd=self.root,
            env=dict(os.environ, PATH=str(self.bin)),
            capture_output=True,
            check=False,
            text=True,
        )

    def test_platform_defaults(self):
        self.command("espeak-ng", 'echo "$2" > "$4"')
        for platform, voice in (("Linux", "en-us"), ("Darwin", "Kyoko")):
            self.command("uname", f"echo {platform}")
            if platform == "Darwin":
                self.command("say", 'echo "$2" > "$4"')
            result = self.run_script()
            self.assertEqual(result.returncode, 0, result.stderr)
            for name in ("in.raw", "out.raw"):
                self.assertEqual((self.audio / name).read_text().strip(), voice)

    def test_local_input_relative_to_caller_needs_no_synthesizer(self):
        clip = self.root / "my clip.wav"
        clip.write_bytes(b"speech")
        result = self.run_script(clip.name)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.audio / "out.raw").read_bytes(), clip.read_bytes())

    def test_fresh_ci_shows_missing_tools_before_building(self):
        result = self.run_script("--pipecat", ci=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("espeak-ng", result.stderr)
        self.assertIn("prepare.sh", result.stderr)
        (self.bin / "ffmpeg").unlink()
        result = self.run_script("--pipecat", ci=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ffmpeg", result.stderr)

    def test_prepared_ci_does_not_require_media_tools(self):
        self.audio.mkdir()
        for name in ("in.raw", "out.raw"):
            (self.audio / name).write_bytes(b"ready")
        (self.bin / "ffmpeg").unlink()
        self.command("cargo", "exit 42")
        self.assertEqual(self.run_script("--pipecat", ci=True).returncode, 42)

    def test_failed_conversion_keeps_existing_audio_pair(self):
        self.audio.mkdir()
        for name in ("in.raw", "out.raw"):
            (self.audio / name).write_bytes(b"old")
        self.command(
            "ffmpeg",
            'for f do :; done\necho new > "$f"\ncase "$f" in *out.raw) exit 1;; esac',
        )
        clip = self.root / "source.wav"
        clip.write_bytes(b"source")
        self.assertNotEqual(self.run_script(clip).returncode, 0)
        for name in ("in.raw", "out.raw"):
            self.assertEqual((self.audio / name).read_bytes(), b"old")
