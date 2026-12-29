"""Real Pipecat pipelines, local WebSockets and the bundled ONNX model."""

import asyncio
import gc
import json
import subprocess
import sys
import threading
import unittest
import weakref
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

from compare import stock
from compatibility import chunks
from measure import trial
from report import summarize
from split import split_trial


def replay(enabled):
    return asyncio.run(asyncio.wait_for(trial(2, enabled, 80), 60))


class LocalCalls(unittest.TestCase):
    def test_hangup_releases_stock_session_before_cyclic_gc(self):
        from koetaba._benchmark.server import Call
        from koetaba._benchmark.traffic import media
        from pipecat.audio.vad.silero import SileroVADAnalyzer

        async def exercise():
            call = Call(0, SileroVADAnalyzer(), direct_vad=True, turn_tracking=False)
            released = threading.Event()
            session = weakref.ref(call.meter._model.session, lambda _: released.set())
            await call.setup()
            try:
                for _ in range(3):
                    await call.handle(media(0, b"\xff" * 160), [bytes(960)], 0)
            finally:
                await call.close()
            del call
            # Stock VAD shuts down its executor with wait=False. The last work
            # item can still hold the analyzer after delivering its result.
            # Keep cyclic GC off until the session itself is released.
            self.assertTrue(await asyncio.to_thread(released.wait, 5))
            self.assertIsNone(session())

        if gc.isenabled():
            gc.disable()
            self.addCleanup(gc.enable)
        asyncio.run(exercise())

    def test_migration_example_preserves_speech_events(self):
        example = Path(__file__).resolve().parents[2] / "examples/pipecat/calls.py"
        with TemporaryDirectory() as directory:
            clip = Path(directory) / "voice.raw"
            clip.write_bytes(b"".join(chunks(4)))
            events = [
                json.loads(
                    subprocess.check_output(
                        [sys.executable, example, "--engine", engine, clip], timeout=30
                    )
                )
                for engine in ("stock", "koetaba")
            ]
        self.assertEqual(events[0], events[1])
        self.assertEqual(events[0]["silence"], [])
        self.assertEqual(events[0]["voice"][0], "start")
        self.assertEqual(events[0]["voice"][-1], "stop")

    def test_direct_vad_matches_queued_processing(self):
        async def run():
            async with asyncio.timeout(60):
                return await asyncio.gather(
                    stock(4, 120, 0),
                    stock(4, 120, 0, direct_vad=True),
                    stock(4, 120, 0, direct_vad=True, turn_tracking=False),
                )

        queued, direct, untracked = asyncio.run(run())
        self.assertEqual(queued["windows"], 300)
        for key in ("calls", "frames_per_call", "windows", "states_sha256"):
            self.assertEqual(direct[key], queued[key])
            self.assertEqual(untracked[key], queued[key])

    def test_two_servers_reproduce_one_reference_trace(self):
        async def run():
            async with asyncio.timeout(90):
                return await asyncio.gather(
                    stock(4, 80, 0), split_trial(4, 80, 0, "asyncio")
                )

        reference, result = asyncio.run(run())
        for key in ("calls", "frames_per_call", "windows", "states_sha256"):
            self.assertEqual(result[key], reference[key])
        self.assertEqual(result["windows"], 200)
        self.assertGreater(result["slowest_1pct"]["total_ms"], 0)

    def test_two_calls_with_matching_control(self):
        # Each replay measures the CPU time of its whole process.
        with ProcessPoolExecutor(2) as pool:
            on, off = pool.map(replay, (True, False))
        # Each stream has 1.6 s of audio measured after the warmup.
        self.assertEqual(on["windows"], 2 * 50)
        self.assertGreater(on["score_ns"], 0)
        self.assertGreater(on["vad_ns"], on["score_ns"])
        self.assertGreater(on["cpu_ns"], on["vad_ns"])
        self.assertEqual(off["vad_ns"], 0)
        self.assertEqual(off["windows"], 0)
        rows = summarize([dict(r, pair=1) for r in (on, off)])
        self.assertEqual(rows[0]["calls"], 2)


def main():
    """Replays mostly wait for the clock, so give each test its own process."""
    tests = unittest.defaultTestLoader.getTestCaseNames(LocalCalls)
    runs = [
        subprocess.Popen([sys.executable, __file__, f"LocalCalls.{test}"])
        for test in tests
    ]
    codes = [run.wait() for run in runs]
    return int(any(codes))


if __name__ == "__main__":
    if len(sys.argv) > 1:
        unittest.main()
    raise SystemExit(main())
