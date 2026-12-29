"""Compare the stock and migrated Pipecat apps in separate interpreters."""

import asyncio
import json
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from compatibility import chunks

EXAMPLES = Path(__file__).resolve().parents[2] / "examples/pipecat"


class AnalyzerRetry(unittest.IsolatedAsyncioTestCase):
    async def test_retry_first_window_includes_buffered_prefix_exactly_once(self):
        from koetaba import InferenceError, QueueFull, VadPool

        prefix = b"\x01\x00" * 320
        chunk = b"\x02\x00" * 704
        with VadPool() as pool:
            for error in (QueueFull, InferenceError):
                with self.subTest(error=error):
                    call = pool.analyzer()
                    self.addAsyncCleanup(call.cleanup)
                    await call.analyze_audio(prefix)
                    with (
                        patch.object(pool, "_score", side_effect=error("first window")),
                        self.assertRaises(error),
                    ):
                        await call.analyze_audio(chunk)
                    with patch.object(pool, "_score", wraps=pool._score) as score:
                        await call.analyze_audio(chunk)
                    self.assertFalse(call.closed)
                    submitted = b"".join(args[1] for args, _ in score.await_args_list)
                    self.assertEqual(submitted, prefix + chunk)

    async def test_partial_chunk_failure_retires_analyzer(self):
        from koetaba import InferenceError, QueueFull, StreamClosed, VadPool

        with VadPool() as pool:
            for error in (QueueFull, InferenceError):
                with self.subTest(error=error):
                    call = pool.analyzer()
                    self.addAsyncCleanup(call.cleanup)
                    scores = [0.0, error("second window")]
                    with (
                        patch.object(pool, "_score", side_effect=scores),
                        self.assertRaises(error),
                    ):
                        await call.analyze_audio(bytes(2048))
                    self.assertTrue(call.closed)
                    with self.assertRaises(StreamClosed):
                        await call.analyze_audio(bytes(2048))

    async def test_closed_after_cancellation_cleanup_or_pool_shutdown(self):
        from koetaba import VadPool

        with VadPool() as pool:
            cancelled, cleaned, active = (pool.analyzer() for _ in range(3))
            self.addAsyncCleanup(cancelled.cleanup)
            self.addAsyncCleanup(active.cleanup)
            with (
                patch.object(pool, "_score", side_effect=asyncio.CancelledError),
                self.assertRaises(asyncio.CancelledError),
            ):
                await cancelled.analyze_audio(bytes(1024))
            await cleaned.cleanup()
            self.assertTrue(cancelled.closed)
            self.assertTrue(cleaned.closed)
            self.assertFalse(active.closed)
        self.assertTrue(active.closed)


class Migration(unittest.TestCase):
    def test_custom_thresholds_and_speech_boundaries(self):
        with TemporaryDirectory() as directory:
            clips = []
            for i in (1, 4):
                clip = Path(directory) / f"call-{i}.raw"
                clip.write_bytes(b"".join(chunks(i)))
                clips.append(clip)

            def run(app):
                return json.loads(
                    subprocess.check_output(
                        [sys.executable, EXAMPLES / app, *clips], timeout=30
                    )
                )

            reference = run("before.py")
            self.assertEqual(run("after.py"), reference)
            for result, clip in zip(reference, clips, strict=True):
                self.assertEqual(result["samples"], clip.stat().st_size // 2)
                events = result["events"]
                self.assertTrue(events)
                self.assertEqual(events[0]["event"], "start")
                self.assertEqual(events[-1]["event"], "stop")
                previous = 0
                for event in events:
                    self.assertLess(previous, event["sample"])
                    self.assertLessEqual(event["sample"], result["samples"])
                    previous = event["sample"]
                    expected = {"start": 0.16, "stop": 0.32}[event["event"]]
                    self.assertEqual(event["seconds"], expected)


if __name__ == "__main__":
    unittest.main()
