"""Local socket protocol, state isolation and shutdown checks."""

import asyncio
import os
import sys
import unittest
from contextlib import aclosing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock

import shared_pool
from koetaba import InferenceError, QueueFull, StreamClosed, VadPool
from shared_pool import RemotePool, serve


class Echo:
    def stream(self):
        return self

    async def score(self, pcm):
        return 0.25


class SharedWorker(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # Keep below macOS's Unix socket path limit.
        folder = TemporaryDirectory(dir="/tmp")
        self.addCleanup(folder.cleanup)
        self.socket = Path(folder.name) / "vad.sock"
        self.remote = RemotePool(self.socket)

    async def test_terminate_releases_socket_for_restart(self):
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            Path(__file__).with_name("shared_pool.py"),
            self.socket,
            stdout=asyncio.subprocess.PIPE,
        )
        try:
            async with asyncio.timeout(15):
                self.assertTrue(await process.stdout.readline())
                process.terminate()
                self.assertEqual(await process.wait(), 0)
                self.assertFalse(self.socket.exists())
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()

    async def test_interleaved_history_and_reconnect(self):
        options = {
            "runtime_path": os.environ["ORT_LIBRARY"],
            "model_path": os.environ["SILERO_MODEL"],
        }
        with (
            VadPool(**options) as pool,
            VadPool(**options, max_batch_size=1) as reference,
        ):
            async with serve(self.socket, pool):
                a, b = self.remote.stream(), self.remote.stream()
                x, y = reference.stream(), reference.stream()
                silence, loud = bytes(1024), b"\xff\x7f" * 512
                with self.assertRaises(ValueError):
                    await a.score(b"short")
                # len() counts elements for typed views. Sending 2,048 bytes
                # here would leave a second reply queued for the next call.
                with self.assertRaises(ValueError):
                    await a.score(memoryview(bytes(2048)).cast("h"))
                for i in range(5):
                    if i == 2:
                        await a.aclose()
                        with self.assertRaises(StreamClosed):
                            await a.score(silence)
                        a, x = self.remote.stream(), reference.stream()
                    scores = await asyncio.gather(
                        a.score(memoryview(silence).cast("h")), b.score(loud)
                    )
                    self.assertAlmostEqual(
                        scores[0], await x.score(silence), delta=1e-6
                    )
                    self.assertAlmostEqual(scores[1], await y.score(loud), delta=1e-6)
                self.assertEqual(pool.stats().succeeded, 10)
                await a.aclose()
            with self.assertRaises(StreamClosed):
                await b.score(loud)
            await b.aclose()
        self.assertFalse(self.socket.exists())

    async def test_rejection_is_retryable_and_cancelled_stream_is_retired(self):
        started = asyncio.Event()
        release = asyncio.Event()

        class Fake:
            outcomes = iter([QueueFull, InferenceError, None, None])

            def stream(self):
                return self

            async def score(self, pcm):
                failure = next(self.outcomes)
                if failure:
                    raise failure()
                if pcm[0]:
                    started.set()
                    await release.wait()
                return 0.25

        async with serve(self.socket, Fake()), aclosing(self.remote.stream()) as stream:
            for error in (QueueFull, InferenceError):
                with self.assertRaises(error):
                    await stream.score(bytes(1024))
            self.assertEqual(await stream.score(bytes(1024)), 0.25)
            task = asyncio.create_task(stream.score(b"x" * 1024))
            try:
                await asyncio.wait_for(started.wait(), 3)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                with self.assertRaises(StreamClosed):
                    await stream.score(bytes(1024))
            finally:
                release.set()

    async def test_no_takeover_of_an_existing_socket(self):
        async with serve(self.socket, None):
            with self.assertRaises(FileExistsError):
                async with serve(self.socket, None):
                    self.fail("replaced a running server")

    async def test_refuse_shared_socket_directory(self):
        self.socket.parent.chmod(0o750)
        with self.assertRaises(PermissionError):
            async with serve(self.socket, None):
                self.fail("accepted a group-readable directory")

    async def test_refuse_symlinked_directory_and_socket(self):
        alias = self.socket.parent / "alias"
        alias.symlink_to(self.socket.parent)
        with self.assertRaises(PermissionError):
            async with serve(alias / "vad.sock", Echo()):
                self.fail("accepted a symlinked socket directory")
        async with serve(self.socket, Echo()):
            link = self.socket.parent / "link"
            link.symlink_to(self.socket)
            for address in (link, alias / "vad.sock"):
                async with aclosing(RemotePool(address).stream()) as stream:
                    with self.assertRaises(StreamClosed) as caught:
                        await stream.score(bytes(1024))
                    self.assertIsInstance(caught.exception.__cause__, PermissionError)
        self.assertFalse(self.socket.exists())
        self.socket.symlink_to(self.socket.parent / "missing")
        with self.assertRaises(FileExistsError):
            async with serve(self.socket, Echo()):
                self.fail("overwrote a dangling symlink")

    async def test_excess_client_does_not_disrupt_active_stream(self):
        async with (
            asyncio.timeout(3),
            serve(self.socket, Echo(), max_clients=1),
            aclosing(self.remote.stream()) as active,
            aclosing(self.remote.stream()) as excess,
        ):
            self.assertEqual(await active.score(bytes(1024)), 0.25)
            with self.assertRaises(StreamClosed):
                await excess.score(bytes(1024))
            self.assertEqual(await active.score(bytes(1024)), 0.25)

    async def test_idle_and_partial_frames_release_slots(self):
        async with (
            asyncio.timeout(3),
            serve(self.socket, Echo(), max_clients=1, read_timeout=0.1),
        ):
            for fragment in (b"", bytes(1023)):
                reader, writer = await asyncio.open_unix_connection(self.socket)
                try:
                    writer.write(fragment)
                    self.assertEqual(await reader.read(), b"")
                finally:
                    writer.close()
                    await writer.wait_closed()
            async with aclosing(self.remote.stream()) as fresh:
                self.assertEqual(await fresh.score(bytes(1024)), 0.25)

    async def test_blocked_drain_aborts_transport(self):
        reader = asyncio.StreamReader()
        reader.feed_data(bytes(1024))
        writer = Mock()
        writer.drain = AsyncMock(side_effect=asyncio.Event().wait)
        async with asyncio.timeout(2):
            await shared_pool._handle(Echo(), reader, writer, 1, 0.05)
        writer.drain.assert_awaited_once()
        writer.transport.abort.assert_called_once()

    async def test_shutdown_cancels_stalled_inference(self):
        started = asyncio.Event()

        class Stalled(Echo):
            async def score(self, pcm):
                started.set()
                await asyncio.Event().wait()

        async with asyncio.timeout(2), aclosing(self.remote.stream()) as client:
            async with serve(self.socket, Stalled()):
                task = asyncio.create_task(client.score(bytes(1024)))
                await started.wait()
            with self.assertRaises(StreamClosed):
                await task

    async def test_client_and_server_deadlines_retire_only_stalled_stream(self):
        class Slow(Echo):
            blocked = 0

            async def score(self, pcm):
                if pcm[0]:
                    self.blocked += 1
                    await asyncio.Event().wait()
                return 0.25

        for client_limit, server_limit in ((5, 0.1), (0.1, 5)):
            pool = Slow()
            async with (
                asyncio.timeout(3),
                serve(self.socket, pool, reply_timeout=server_limit),
                aclosing(
                    RemotePool(self.socket, timeout=client_limit).stream()
                ) as slow,
                aclosing(self.remote.stream()) as healthy,
            ):
                stalled = asyncio.create_task(slow.score(b"x" * 1024))
                self.assertEqual(await healthy.score(bytes(1024)), 0.25)
                with self.assertRaises(StreamClosed):
                    await stalled
                with self.assertRaises(StreamClosed):
                    await slow.score(b"x" * 1024)
                self.assertEqual(pool.blocked, 1)
                self.assertEqual(await healthy.score(bytes(1024)), 0.25)

    async def test_invalid_limits(self):
        for limits in (
            {"max_clients": 0},
            {"reply_timeout": float("inf")},
            {"read_timeout": -1},
        ):
            with self.subTest(limits=limits), self.assertRaises(ValueError):
                async with serve(self.socket, Echo(), **limits):
                    self.fail("accepted invalid limits")
        with self.assertRaises(ValueError):
            RemotePool(self.socket, timeout=0)


if __name__ == "__main__":
    unittest.main()
