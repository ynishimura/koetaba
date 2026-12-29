"""Run the benchmark command, break its children and stop it halfway.

Timings from this test mean nothing. It only checks behavior.
"""

import asyncio
import contextlib
import io
import itertools
import json
import os
import signal
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from koetaba import _benchmark
from koetaba.__main__ import main
from koetaba._doctor import installed, supported

CHILD = _benchmark.Child


def run(*arguments):
    output, errors = io.StringIO(), io.StringIO()
    with (
        patch.object(sys, "argv", ["koetaba", "benchmark", *arguments]),
        contextlib.redirect_stdout(output),
        contextlib.redirect_stderr(errors),
    ):
        try:
            status = main()
        except SystemExit as exc:
            status = exc.code
    return status, output.getvalue(), errors.getvalue()


SUPPORTED = supported(installed("pipecat-ai"), _benchmark.PIPECAT)


class EarlierPipecat(unittest.TestCase):
    def test_the_command_names_the_version_it_needs(self):
        with patch.object(_benchmark, "installed", lambda package: "1.15.2"):
            status, output, errors = run("--smoke")
        self.assertEqual((status, output), (1, ""))
        self.assertEqual(errors, "The benchmark needs Pipecat>=1.16, not 1.15.2\n")


@unittest.skipUnless(SUPPORTED, "needs a later Pipecat")
class Command(unittest.TestCase):
    def test_engines_agree_in_every_layout(self):
        status, output, errors = run(
            "--calls=1,3", "--processes=1,2", "--policies=wait1000us",
            "--seconds=1.6", "--rounds=1",
        )  # fmt: skip
        self.assertEqual((status, errors), (0, ""), output)
        # One call cannot use two processes. Both tables list the same trials.
        trials = [
            [calls, processes, mode]
            for calls, processes in (("1", "1"), ("3", "1"), ("3", "2"))
            for mode in ("stock", "wait1000us")
        ]
        rows = [line.split() for line in output.splitlines()]
        shown = [row[:3] for row in rows if "".join(row[:2]).isdigit()]
        self.assertEqual(shown, trials * 2)
        self.assertIn("needs at least 3 rounds", output)
        # Seven calls of 80 frames in three Koetaba trials.
        self.assertIn("OK  all 560 speech decisions match stock Pipecat", output)

    def test_saved_trials_show_the_same_report(self):
        with TemporaryDirectory() as folder:
            saved, page = Path(folder) / "result.json", Path(folder) / "report.html"
            status, output, errors = run(
                "--calls=2", "--seconds=0.64", "--rounds=1",
                f"--json={saved}", f"--html={page}",
            )  # fmt: skip
            self.assertEqual((status, errors), (0, ""), output)
            trials = json.loads(saved.read_text())["trials"]
            self.assertEqual([t["order"] for t in trials], [1, 2])
            self.assertNotIn(folder, saved.read_text() + page.read_text())
            first = page.read_text(encoding="utf-8")
            page.unlink()
            status, again, _ = run(f"--from={saved}", f"--html={page}")
            self.assertEqual(status, 0)
            self.assertTrue(output.endswith(again), again)
            self.assertEqual(page.read_text(encoding="utf-8"), first)
            saved.write_text(saved.read_text().replace('"schema": 1', '"schema": 9'))
            status, output, errors = run(f"--from={saved}")
            self.assertEqual((status, output), (2, ""))
            self.assertIn("schema 9", errors)

    def test_an_unwritable_report_is_found_before_the_trials(self):
        for option in ("--json", "--html"):
            status, output, errors = run("--smoke", f"{option}=/no/such/folder/file")
            self.assertEqual((status, output), (2, ""))
            self.assertIn("Cannot write", errors)

    def test_smoke_prints_no_timings(self):
        status, output, _ = run("--smoke")
        self.assertEqual(status, 0, output)
        self.assertIn("all 320 speech decisions match", output)
        self.assertNotIn("saved", output)
        # Its uploads would cost only the stock engine CPU time.
        self.assertEqual(os.environ["ORT_DISABLE_TELEMETRY"], "1")

    def test_changed_results_have_no_savings(self):
        def lose_window(role, engine, message):
            if engine == "koetaba":
                message["windows"] -= 1

        def change_decisions(role, engine, message):
            if engine == "koetaba":
                message["states"]["0"] = "03" * 50

        def lose_control(role, engine, message):
            if engine == "stock":
                message["windows"] -= 1

        def lose_reply(role, engine, message):
            if role == "traffic":
                message["replies"] -= 1

        def change_audio(role, engine, message):
            if role == "traffic":
                message["input_sha256"] = str(next(numbers))

        numbers = itertools.count()
        for change, expected in (
            (lose_window, "scored 61 of 62 windows"),
            (change_decisions, "of 100 speech decisions differ"),
            (lose_control, "stock Pipecat has no valid result"),
            (lose_reply, "99 of 100 replies arrived"),
            (change_audio, "received different audio"),
        ):

            class Altered(CHILD):
                async def start(self, role, config):
                    self.engine = config.get("engine")
                    return await super().start(role, config)

                async def receive(self, change=change):
                    message = await super().receive()
                    if "port" not in message:
                        change(self.role, self.engine, message)
                    return message

            with (
                self.subTest(expected=expected),
                patch.object(_benchmark, "Child", Altered),
            ):
                status, output, _ = run("--calls=2", "--seconds=1", "--rounds=1")
                self.assertEqual(status, 1)
                self.assertRegex(
                    output, f"No result for 2 calls, .* ready: .*{expected}"
                )
                self.assertNotRegex(output, r"\d%")
                self.assertNotIn("OK", output)

    def test_a_failed_child_is_explained(self):
        class Broken(CHILD):
            async def start(self, role, config):
                if config.get("engine") == "koetaba":
                    config = config | {"max_batch_size": 9}
                return await super().start(role, config)

        with patch.object(_benchmark, "Child", Broken):
            status, output, _ = run("--calls=1", "--seconds=1", "--rounds=1")
        self.assertEqual(status, 1)
        self.assertIn("the server process stopped: ValueError: max_batch_size", output)

    def test_a_trial_that_does_not_finish_is_an_error(self):
        with patch.object(_benchmark, "STARTUP_SECONDS", 0.5):
            status, output, _ = run("--calls=1", "--seconds=0.1", "--rounds=1")
        self.assertEqual(status, 1)
        self.assertIn("did not finish", output)

    def test_invalid_loads(self):
        for arguments in (("--calls=0",), ("--calls=1", "--processes=2")):
            with self.subTest(arguments=arguments):
                status, _, errors = run(*arguments)
                self.assertEqual(status, 2)
                self.assertTrue(errors)


@unittest.skipUnless(SUPPORTED, "needs a later Pipecat")
@unittest.skipIf(sys.platform == "win32", "uses POSIX signals")
class Interruption(unittest.TestCase):
    def children(self, marker):
        listing = subprocess.check_output(["ps", "-axo", "pid=,command="], text=True)
        return [
            line for line in listing.splitlines()
            if "koetaba._benchmark" in line and marker in line
        ]  # fmt: skip

    def test_no_process_survives(self):
        # An odd number of frames marks the processes of this test.
        for number, frames in ((signal.SIGINT, 1237), (signal.SIGKILL, 1239)):
            with self.subTest(signal=number), TemporaryDirectory() as directory:
                marker = f'"frames": {frames}'
                log = Path(directory) / "log"
                with log.open("wb") as output:
                    process = subprocess.Popen(
                        [
                            sys.executable, "-m", "koetaba", "benchmark",
                            "--calls=2", f"--seconds={frames / 50}",
                        ],
                        stdout=output, stderr=output,
                    )  # fmt: skip
                    try:
                        self.wait(lambda m=marker: len(self.children(m)) == 2)
                        process.send_signal(number)
                        status = process.wait(20)
                        self.wait(lambda m=marker: not self.children(m))
                    finally:
                        process.kill()
                        process.wait()
                if number == signal.SIGINT:
                    self.assertEqual(status, 130)
                    self.assertNotIn(b"Traceback", log.read_bytes())

    def wait(self, condition):
        async def poll():
            async with asyncio.timeout(30):
                while not condition():
                    await asyncio.sleep(0.1)

        asyncio.run(poll())


if __name__ == "__main__":
    os.environ.setdefault("LOGURU_LEVEL", "WARNING")
    unittest.main()
