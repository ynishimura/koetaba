"""Check the shared worker's protocol, isolation, limits and shutdown.

Set ORT_LIBRARY and SILERO_MODEL when Pipecat and onnxruntime are missing.
"""

import asyncio
import json
import os
import random
import struct
import sys
import unittest
from contextlib import aclosing
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory

from koetaba import (
    InferenceError,
    PoolClosed,
    PoolStats,
    QueueFull,
    StreamClosed,
    VadPool,
    shared,
)
from koetaba.shared import IncompatibleWorker, RemotePool, serve

SILENCE, LOUD = bytes(1024), b"\xff\x7f" * 512
ASSETS = {
    "runtime_path": os.environ.get("ORT_LIBRARY"),
    "model_path": os.environ.get("SILERO_MODEL"),
}
HELLO = shared._HELLO.pack(shared._MAGIC, 1, 16000, 512)

# A client in a process of its own. It neither loads a model nor finds one.
CLIENT = """
import asyncio, json, random, sys
from koetaba.shared import RemotePool

async def main(path, seed):
    noise = random.Random(seed)
    stream = RemotePool(path).stream()
    scores = []
    for _ in range(40):
        scores.append(await stream.score(noise.randbytes(1024)))
        await asyncio.sleep(0.002)
    await stream.aclose()
    assert "koetaba._native" not in sys.modules
    print(json.dumps(scores))

asyncio.run(main(sys.argv[1], int(sys.argv[2])))
"""


class Fake:
    """A pool whose streams wait on b"x" windows and count the others."""

    sample_rate = 16000

    def __init__(self, outcomes=()):
        self.opened = self.held = 0
        self.outcomes = iter(outcomes)
        self.release = asyncio.Event()

    def stream(self):
        self.opened += 1
        return FakeStream(self)

    def stats(self):
        return PoolStats(False, True, self.held, *[0] * 7)


class FakeStream:
    def __init__(self, pool):
        self.pool = pool
        self.windows = 0

    async def score(self, pcm):
        failure = next(self.pool.outcomes, None)
        if failure:
            raise failure()
        if pcm[0] == ord("x"):
            self.pool.held += 1
            await self.pool.release.wait()
        self.windows += 1
        return self.windows / 1000


class SharedWorker(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # macOS limits a socket's path to 103 bytes.
        folder = TemporaryDirectory(dir="/tmp")
        self.addCleanup(folder.cleanup)
        self.socket = Path(folder.name) / "vad.sock"
        self.remote = RemotePool(self.socket)

    async def held(self, pool, count=1):
        async with asyncio.timeout(3):
            while pool.held < count:
                await asyncio.sleep(0.001)

    async def exchange(self, *messages, eof=False):
        """Send raw bytes and return everything that the worker answers."""
        reader, writer = await asyncio.open_unix_connection(self.socket)
        try:
            for message in messages:
                writer.write(message)
                await asyncio.sleep(0.005)
            if eof:
                writer.write_eof()
            async with asyncio.timeout(3):
                return await reader.read()
        except ConnectionError:
            return b""
        finally:
            writer.close()

    async def test_two_processes_share_one_session(self):
        with VadPool(**ASSETS) as pool, VadPool(**ASSETS, max_batch_size=1) as alone:
            async with serve(self.socket, pool):
                clients = [
                    await asyncio.create_subprocess_exec(
                        sys.executable, "-c", CLIENT, self.socket, str(seed),
                        stdout=asyncio.subprocess.PIPE,
                    )
                    for seed in (1, 2)
                ]  # fmt: skip
                outputs = [(await c.communicate())[0] for c in clients]
            for seed, output in zip((1, 2), outputs, strict=True):
                scores = json.loads(output)
                noise, stream = random.Random(seed), alone.stream()
                self.assertEqual(len(scores), 40)
                for score in scores:
                    expected = await stream.score(noise.randbytes(1024))
                    self.assertAlmostEqual(score, expected, delta=1e-6)
            self.assertEqual(pool.stats().succeeded, 80)

    async def test_reconnect_starts_fresh_and_keeps_the_other_call(self):
        with VadPool(**ASSETS) as pool, VadPool(**ASSETS, max_batch_size=1) as alone:
            async with serve(self.socket, pool):
                a, b = self.remote.stream(), self.remote.stream()
                x, y = alone.stream(), alone.stream()
                for i in range(6):
                    if i == 3:
                        # Vanish in the middle of a window.
                        await asyncio.get_running_loop().sock_sendall(
                            a._socket, shared._REQUEST.pack(3, 0, 1024) + LOUD[:500]
                        )
                        await a.aclose()
                        with self.assertRaises(StreamClosed):
                            await a.score(SILENCE)
                        a, x = self.remote.stream(), alone.stream()
                    pairs = (a, x, LOUD if i < 3 else SILENCE), (b, y, LOUD)
                    scores = await asyncio.gather(*(r.score(p) for r, _, p in pairs))
                    for score, (_, reference, pcm) in zip(scores, pairs, strict=True):
                        expected = await reference.score(pcm)
                        self.assertAlmostEqual(score, expected, delta=1e-6)
                self.assertEqual(pool.stats().succeeded, 12)
                await a.aclose()
            with self.assertRaises(StreamClosed):
                await b.score(LOUD)

    async def test_the_client_checks_the_window(self):
        async with serve(self.socket, Fake()), aclosing(self.remote.stream()) as stream:
            # len() counts the elements of a typed view, not its bytes.
            for pcm in (b"short", memoryview(bytes(2048)).cast("h")):
                with self.assertRaises(ValueError):
                    await stream.score(pcm)
            view = memoryview(bytes(1024)).cast("h")
            self.assertAlmostEqual(await stream.score(view), 0.001)

    async def test_remote_releases_input_while_waiting_for_a_reply(self):
        pool = Fake()
        async with serve(self.socket, pool), aclosing(self.remote.stream()) as stream:
            pcm = bytearray(b"x" * 1024)
            task = asyncio.create_task(stream.score(pcm))
            await self.held(pool)
            try:
                pcm.clear()  # A view retained by the client would pin the buffer.
            finally:
                pool.release.set()
                self.assertAlmostEqual(await task, 0.001)

    async def test_requests_can_arrive_in_pieces(self):
        request = shared._REQUEST.pack(0, 1, 1024) + SILENCE
        pieces = HELLO[:3], HELLO[3:], request[:5], request[5:600], request[600:]
        async with serve(self.socket, Fake()):
            answer = await self.exchange(*pieces, eof=True)
        welcome, reply = answer[: shared._WELCOME.size], answer[shared._WELCOME.size :]
        self.assertEqual(shared._WELCOME.unpack(welcome), (shared._MAGIC, 1, 0))
        sequence, status, score = shared._REPLY.unpack(reply)
        self.assertEqual((sequence, status), (0, 0))
        self.assertAlmostEqual(score, 0.001)

    async def test_fragmented_welcome_and_replies_then_short_read(self):
        async def answer(reader, writer):
            async def split(data):
                writer.write(data[:2])
                await asyncio.sleep(0.005)
                writer.write(data[2:])

            await reader.readexactly(len(HELLO))
            await split(shared._WELCOME.pack(shared._MAGIC, 1, 0))
            for seq in range(3):
                await reader.readexactly(shared._REQUEST.size + 1024)
                data = shared._REPLY.pack(seq, 0, seq / 4)
                await split(data[:-1] if seq == 2 else data)
            writer.close()

        server = await asyncio.start_unix_server(answer, path=self.socket)
        async with server, aclosing(self.remote.stream()) as stream:
            self.assertEqual(await stream.score(SILENCE), 0)
            self.assertEqual(await stream.score(SILENCE), 0.25)
            with self.assertRaises(StreamClosed):
                await stream.score(SILENCE)
            with self.assertRaises(StreamClosed):
                await stream.score(SILENCE)

    async def test_a_reply_to_another_window_ends_the_stream(self):
        for wrong in (0, 2):  # repeated, and one ahead

            async def answer(reader, writer, wrong=wrong):
                await reader.readexactly(len(HELLO))
                writer.write(shared._WELCOME.pack(shared._MAGIC, 1, 0))
                for sequence in (0, wrong):
                    await reader.readexactly(shared._REQUEST.size + 1024)
                    writer.write(shared._REPLY.pack(sequence, 0, 0.5))
                writer.close()

            with self.subTest(wrong=wrong):
                server = await asyncio.start_unix_server(answer, path=self.socket)
                async with server, aclosing(self.remote.stream()) as stream:
                    self.assertEqual(await stream.score(SILENCE), 0.5)
                    with self.assertRaises(StreamClosed):
                        await stream.score(SILENCE)
                self.socket.unlink(missing_ok=True)

    async def test_invalid_requests_never_reach_the_model(self):
        requests = {
            "short window": (0, 1, 1022),
            "long window": (0, 1, 2048),
            "skipped": (1, 1, 1024),
            "unknown flag": (0, 2, 1024),
            "no history": (0, 0, 1024),
        }
        pool = Fake()
        async with serve(self.socket, pool):
            for name, fields in requests.items():
                with self.subTest(name=name):
                    answer = await self.exchange(HELLO, shared._REQUEST.pack(*fields))
                    reply = shared._REPLY.unpack(answer[shared._WELCOME.size :])
                    self.assertEqual(reply, (fields[0], 3, 0))
            for name, hello in {
                "version": struct.pack("!8sHIH", shared._MAGIC, 2, 16000, 512),
                "rate": struct.pack("!8sHIH", shared._MAGIC, 1, 8000, 256),
                "protocol": b"GET / HTTP/1.1\r\n",
            }.items():
                with self.subTest(name=name):
                    answer = await self.exchange(hello)
                    self.assertEqual(shared._WELCOME.unpack(answer)[1:], (1, 3))
        self.assertEqual(pool.held, 0)

    async def test_the_client_names_an_incompatible_worker(self):
        async def answer(reader, writer):
            await reader.readexactly(len(HELLO))
            writer.write(welcome)
            writer.close()

        server = await asyncio.start_unix_server(answer, path=self.socket)
        try:
            for welcome, message in (
                (shared._WELCOME.pack(shared._MAGIC, 2, 3), "protocol 2"),
                (shared._WELCOME.pack(b"another.", 1, 0), "not a Koetaba"),
            ):
                with self.assertRaisesRegex(IncompatibleWorker, message):
                    await self.remote.stream().score(SILENCE)
        finally:
            server.close()

    async def test_rejected_windows_can_be_sent_again(self):
        pool = Fake([QueueFull, InferenceError, None, QueueFull])
        async with serve(self.socket, pool), aclosing(self.remote.stream()) as stream:
            for error in (QueueFull, InferenceError):
                with self.assertRaises(error):
                    await stream.score(SILENCE)
            self.assertAlmostEqual(await stream.score(SILENCE), 0.001)
            with self.assertRaises(QueueFull):
                await stream.score(SILENCE)
            # The same history continues after a rejection.
            self.assertAlmostEqual(await stream.score(SILENCE), 0.002)

    async def test_remote_reset_keeps_the_socket_and_the_deadline(self):
        pool = Fake()
        async with (
            serve(self.socket, pool),
            aclosing(self.remote.stream()) as stream,
        ):
            self.assertAlmostEqual(await stream.score(SILENCE), 0.001)
            connection, timer = stream._socket, stream._timer
            self.assertIsNotNone(timer)
            self.assertAlmostEqual(await stream.score(SILENCE), 0.002)
            await stream.reset()
            self.assertAlmostEqual(await stream.score(SILENCE), 0.001)
            self.assertIs(stream._socket, connection)
            self.assertIs(stream._timer, timer)
            self.assertEqual(pool.opened, 2)
        self.assertTrue(timer.cancelled())
        with self.assertRaises(StreamClosed):
            await stream.reset()

    async def test_remote_partial_write_keeps_the_sequence(self):
        class ShortWrite:
            def __init__(self, sock):
                self.sock = sock
                self.first = True

            def __getattr__(self, name):
                return getattr(self.sock, name)

            def send(self, data):
                if self.first:
                    self.first = False
                    return self.sock.send(data[:5])
                return self.sock.send(data)

        async with serve(self.socket, Fake()), aclosing(self.remote.stream()) as stream:
            await stream.score(SILENCE)
            old = stream._timer
            stream._socket = ShortWrite(stream._socket)
            self.assertAlmostEqual(await stream.score(SILENCE), 0.002)
            self.assertTrue(old.cancelled())
            self.assertAlmostEqual(await stream.score(SILENCE), 0.003)
            self.assertIsNotNone(stream._timer)

    async def test_remote_timeout_tracks_the_current_request(self):
        pool = Fake()
        async with (
            serve(self.socket, pool),
            aclosing(self.remote.stream()) as stream,
        ):
            await stream.score(SILENCE)
            task = asyncio.create_task(stream.score(b"x" * 1024))
            await self.held(pool)
            # Simulate the old timer firing while a newer request is pending.
            stream._timer.cancel()
            stream._expire()
            self.assertFalse(stream._timer.cancelled())
            pool.release.set()
            self.assertAlmostEqual(await task, 0.002)

    async def test_cancellation_ends_one_stream(self):
        pool = Fake()
        async with (
            serve(self.socket, pool),
            aclosing(self.remote.stream()) as stream,
            aclosing(self.remote.stream()) as other,
        ):
            task = asyncio.create_task(stream.score(b"x" * 1024))
            await self.held(pool)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            with self.assertRaises(StreamClosed):
                await stream.score(SILENCE)
            self.assertAlmostEqual(await other.score(SILENCE), 0.001)

    async def test_slow_calls_end_alone(self):
        for client, worker in ((5, 0.1), (0.1, 5)):
            pool = Fake()
            async with (
                asyncio.timeout(4),
                serve(self.socket, pool, timeout=worker),
                aclosing(RemotePool(self.socket, timeout=client).stream()) as slow,
                aclosing(self.remote.stream()) as healthy,
            ):
                stalled = asyncio.create_task(slow.score(b"x" * 1024))
                await self.held(pool)
                self.assertAlmostEqual(await healthy.score(SILENCE), 0.001)
                with self.assertRaises(StreamClosed):
                    await stalled
                self.assertAlmostEqual(await healthy.score(SILENCE), 0.002)
                pool.release.set()

    async def test_excess_clients_can_try_again(self):
        async with (
            asyncio.timeout(3),
            serve(self.socket, Fake(), max_clients=1),
            aclosing(self.remote.stream()) as excess,
        ):
            async with aclosing(self.remote.stream()) as active:
                self.assertAlmostEqual(await active.score(SILENCE), 0.001)
                with self.assertRaises(QueueFull):
                    await excess.score(SILENCE)
                self.assertAlmostEqual(await active.score(SILENCE), 0.002)
            while True:
                try:
                    score = await excess.score(SILENCE)
                    break
                except QueueFull:
                    await asyncio.sleep(0.01)
            self.assertAlmostEqual(score, 0.001)

    async def test_admission_at_the_limit(self):
        async with (
            asyncio.timeout(5),
            serve(self.socket, Fake(), max_clients=3) as worker,
        ):
            calls = [self.remote.stream() for _ in range(4)]
            for i, call in enumerate(calls[:3]):
                await call.score(SILENCE)
                self.assertEqual(worker.stats().clients, i + 1)
            for refused in (1, 2):
                with self.assertRaises(QueueFull):
                    await calls[3].score(SILENCE)
                self.assertEqual(worker.stats()[:3], (3, 3, refused))
            # The admitted calls never notice.
            for call in calls[:3]:
                self.assertAlmostEqual(await call.score(SILENCE), 0.002)
            await calls[0].aclose()
            while worker.stats().clients == 3:
                await asyncio.sleep(0.001)
            self.assertAlmostEqual(await calls[3].score(SILENCE), 0.001)
            for call in calls:
                await call.aclose()

    async def test_silent_connections_take_no_place(self):
        limits = {"max_clients": 2, "timeout": 1}
        async with asyncio.timeout(5), serve(self.socket, Fake(), **limits) as worker:
            silent = [await asyncio.open_unix_connection(self.socket) for _ in range(3)]
            async with aclosing(self.remote.stream()) as stream:
                self.assertAlmostEqual(await stream.score(SILENCE), 0.001)
                # Connections are bounded too, whether or not they say hello.
                with self.assertRaises(PoolClosed):
                    await self.remote.stream().score(SILENCE)
                self.assertEqual(worker.stats()[:3], (1, 2, 1))
            for _, writer in silent:
                writer.close()

    async def test_the_worker_counts_why_calls_ended(self):
        request = shared._REQUEST.pack(0, 1, 1024)
        limits = {"idle_timeout": 0.1, "timeout": 0.1}
        async with serve(self.socket, Fake(), **limits) as worker:
            for message, field in (
                (HELLO, "idle"),
                (HELLO + request + bytes(7), "stalled"),
                (HELLO[:5], "stalled"),
                (HELLO + shared._REQUEST.pack(0, 2, 1024), "rejected"),
                (b"GET / HTTP/1.1\r\n", "rejected"),
            ):
                with self.subTest(message=message[:20], field=field):
                    before = worker.stats()
                    await self.exchange(message)
                    after = worker.stats()
                    expected = before._replace(**{field: getattr(before, field) + 1})
                    self.assertEqual(after, expected)
            # A client that leaves is not a fault.
            before = worker.stats()
            await self.exchange(HELLO + request + bytes(7), eof=True)
            self.assertEqual(worker.stats(), before)

    async def test_other_processes_can_read_the_load(self):
        async with asyncio.timeout(5):
            with self.assertRaises(PoolClosed):
                await self.remote.stats()
            pool = Fake()
            async with (
                serve(self.socket, pool, max_clients=1) as worker,
                aclosing(self.remote.stream()) as stream,
            ):
                self.assertEqual((await self.remote.stats()).clients, 0)
                task = asyncio.create_task(stream.score(b"x" * 1024))
                await self.held(pool)
                # A full worker still answers, and the question takes no place.
                stats = await self.remote.stats()
                self.assertEqual(stats, worker.stats())
                self.assertEqual((stats.clients, stats.pool.inflight), (1, 1))
                self.assertEqual(stats.refused, 0)
                pool.release.set()
                await task

    async def test_idle_and_partial_clients_make_room(self):
        limits = {"max_clients": 1, "idle_timeout": 0.1, "timeout": 0.1}
        start = HELLO + shared._REQUEST.pack(0, 1, 1024)
        async with serve(self.socket, Fake(), **limits):
            for message in (b"", HELLO[:7], HELLO, start[:-1], start + bytes(1023)):
                with self.subTest(size=len(message)):
                    await self.exchange(message)
            async with aclosing(self.remote.stream()) as stream:
                self.assertAlmostEqual(await stream.score(SILENCE), 0.001)

    async def test_shutdown_finishes_accepted_windows(self):
        pool = Fake()
        idle, busy = self.remote.stream(), self.remote.stream()
        async with asyncio.timeout(3):
            async with serve(self.socket, pool):
                await idle.score(SILENCE)
                task = asyncio.create_task(busy.score(b"x" * 1024))
                await self.held(pool)
                asyncio.get_running_loop().call_later(0.05, pool.release.set)
            self.assertAlmostEqual(await task, 0.001)
            self.assertFalse(self.socket.exists())
            for stream in (idle, busy):
                with self.assertRaises(StreamClosed):
                    await stream.score(SILENCE)
            with self.assertRaises(PoolClosed):
                await self.remote.stream().score(SILENCE)

    async def test_shutdown_is_bounded(self):
        pool = Fake()
        async with asyncio.timeout(2), aclosing(self.remote.stream()) as stream:
            async with serve(self.socket, pool, timeout=0.2):
                task = asyncio.create_task(stream.score(b"x" * 1024))
                await self.held(pool)
            with self.assertRaises(StreamClosed):
                await task

    async def test_a_failed_pool_stops_the_worker(self):
        with self.assertRaises(ExceptionGroup) as caught:
            async with asyncio.timeout(3), serve(self.socket, Fake([PoolClosed])):
                with self.assertRaises(StreamClosed):
                    await self.remote.stream().score(SILENCE)
                await asyncio.Event().wait()
        self.assertIsInstance(caught.exception.exceptions[0], PoolClosed)
        self.assertFalse(self.socket.exists())

    async def test_one_worker_per_socket(self):
        async with serve(self.socket, Fake()), aclosing(self.remote.stream()) as stream:
            with self.assertRaises(FileExistsError):
                async with serve(self.socket, Fake()):
                    self.fail("replaced a running worker")
            self.assertAlmostEqual(await stream.score(SILENCE), 0.001)

    async def test_only_sockets_are_replaced(self):
        self.socket.write_text("notes")
        for path in (self.socket, self.socket.with_name("link")):
            if path != self.socket:
                path.symlink_to("missing")
            with self.assertRaises(FileExistsError):
                async with serve(path, Fake()):
                    self.fail("replaced another file")
        self.assertEqual(self.socket.read_text(), "notes")

    async def test_the_directory_is_private(self):
        folder = self.socket.parent
        alias = folder / "alias"
        alias.symlink_to(folder)
        with self.assertRaises(OSError):
            async with serve(alias / "vad.sock", Fake()):
                self.fail("followed a symbolic link")
        async with serve(self.socket, Fake()):
            link = folder / "link"
            link.symlink_to(self.socket)
            for path in (link, alias / "vad.sock"):
                with self.assertRaises(PoolClosed):
                    await RemotePool(path).stream().score(SILENCE)
            folder.chmod(0o750)
            with self.assertRaises(PoolClosed) as caught:
                await self.remote.stream().score(SILENCE)
            self.assertIsInstance(caught.exception.__cause__, PermissionError)
            with self.assertRaises(PermissionError):
                async with serve(folder / "other.sock", Fake()):
                    self.fail("accepted a directory that others can read")
            folder.chmod(0o700)

    async def test_limits_are_checked(self):
        for limits in ({"max_clients": 0}, {"timeout": 0}, {"idle_timeout": -1}):
            with self.subTest(limits=limits), self.assertRaises(ValueError):
                async with serve(self.socket, Fake(), **limits):
                    self.fail("accepted invalid limits")
        with self.assertRaises(ValueError):
            RemotePool(self.socket, timeout=float("inf"))


@unittest.skipUnless(find_spec("pipecat"), "needs Pipecat")
class Pipecat(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = TemporaryDirectory(dir="/tmp")
        self.addCleanup(folder.cleanup)
        self.socket = Path(folder.name) / "vad.sock"

    async def test_analyzers_match_the_local_pool(self):
        from compatibility import chunks

        async def replay(pool, i):
            call = pool.analyzer()
            states = [await call.analyze_audio(chunk) for chunk in chunks(i)]
            await call.cleanup()
            self.assertTrue(call.closed)
            return states

        for backend in ("onnxruntime", "native"):
            with self.subTest(backend=backend), VadPool(backend=backend) as pool:
                async with asyncio.timeout(60):
                    await self.compare(pool, replay)

    async def compare(self, pool, replay):
        with VadPool() as local:
            async with serve(self.socket, pool):
                remote = RemotePool(self.socket)
                calls = [replay(p, i) for p in (remote, local) for i in range(4)]
                states = await asyncio.gather(*calls)
            for i in range(4):
                self.assertEqual(states[i], states[i + 4])
                names = {state.name for state in states[i]}
                self.assertEqual("SPEAKING" in names, i > 0)
            stats = local.stats()
            self.assertGreater(stats.resets, 0)
            self.assertEqual(pool.stats().succeeded, stats.succeeded)
            self.assertEqual(pool.stats().active_streams, 0)

    async def test_the_documented_client(self):
        page = Path(__file__).resolve().parents[2] / "docs/shared-worker.md"
        code = page.read_text().split("```python\n")[1].split("```")[0]
        path = 'Path.home() / ".koetaba/vad.sock"'
        self.assertIn(path, code)
        with VadPool() as pool:
            async with asyncio.timeout(30), serve(self.socket, pool):
                process = await asyncio.create_subprocess_exec(
                    sys.executable, "-c", code.replace(path, repr(str(self.socket))),
                    stdout=asyncio.subprocess.PIPE,
                )  # fmt: skip
                output, _ = await process.communicate()
        self.assertEqual(process.returncode, 0)
        state, score = output.decode().split()[-2:]
        self.assertEqual(state, "VADState.QUIET")
        self.assertTrue(0 <= float(score) < 0.5)

    async def test_an_analyzer_closes_with_its_connection(self):
        analyzer = RemotePool(self.socket).analyzer()
        for size in (1024, 4096):
            # Nothing was accepted, so the same analyzer can try again.
            with self.assertRaises(PoolClosed):
                await analyzer.analyze_audio(bytes(size))
            self.assertFalse(analyzer.closed)
        async with serve(self.socket, Fake()):
            await analyzer.analyze_audio(bytes(4096))
            self.assertFalse(analyzer.closed)
        for size, call in (
            (1024, analyzer),
            (4096, RemotePool(self.socket).analyzer()),
        ):
            with self.subTest(size=size):
                if call is not analyzer:
                    async with serve(self.socket, Fake()):
                        await call.analyze_audio(bytes(1024))
                with self.assertRaises(StreamClosed):
                    await call.analyze_audio(bytes(size))
                self.assertTrue(call.closed)
                await call.cleanup()


class Command(unittest.IsolatedAsyncioTestCase):
    async def start(self, path, *options):
        for option, value in (
            ("--runtime", ASSETS["runtime_path"]),
            ("--model", ASSETS["model_path"]),
        ):
            if value and not (option == "--runtime" and "native" in options):
                options += (option, value)
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "koetaba", "serve", path, *options,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )  # fmt: skip
        self.addAsyncCleanup(self.kill, process)
        return process

    async def kill(self, process):
        if process.returncode is None:
            process.kill()
        await process.communicate()

    async def test_serve_restarts_after_a_crash_and_stops_on_sigterm(self):
        with TemporaryDirectory(dir="/tmp") as folder:
            path = Path(folder) / "vad.sock"
            async with asyncio.timeout(60):
                crashed = await self.start(path)
                self.assertIn(b"Listening", await crashed.stdout.readline())
                stream = RemotePool(path).stream()
                first = await stream.score(LOUD)
                crashed.kill()
                await crashed.wait()
                self.assertTrue(path.exists())
                with self.assertRaisesRegex(StreamClosed, "lost the connection"):
                    await stream.score(LOUD)
                with self.assertRaises(PoolClosed):
                    await RemotePool(path).stream().score(LOUD)

                worker = await self.start(path)
                self.assertIn(b"Listening", await worker.stdout.readline())
                stream = RemotePool(path).stream()
                self.assertAlmostEqual(await stream.score(LOUD), first, delta=1e-6)
                worker.terminate()
                output, errors = await worker.communicate()
                self.assertEqual((worker.returncode, output), (0, b"Stopped\n"))
                self.assertNotIn(b"Traceback", errors)
                self.assertFalse(path.exists())
                await stream.aclose()

    async def test_optional_worker_loop(self):
        with TemporaryDirectory(dir="/tmp") as folder:
            path = Path(folder) / "vad.sock"
            async with asyncio.timeout(30):
                worker = await self.start(path, "--uvloop")
                if find_spec("uvloop") is None:
                    _, errors = await worker.communicate()
                    self.assertEqual(worker.returncode, 1)
                    self.assertIn(b"Install uvloop", errors)
                    return
                self.assertIn(b"Listening", await worker.stdout.readline())
                async with aclosing(RemotePool(path).stream()) as stream:
                    self.assertLess(await stream.score(SILENCE), 0.5)
                worker.terminate()
                output, _ = await worker.communicate()
                self.assertEqual((worker.returncode, output), (0, b"Stopped\n"))
                self.assertFalse(path.exists())

    async def test_serve_with_the_native_backend(self):
        with TemporaryDirectory(dir="/tmp") as folder:
            path = Path(folder) / "vad.sock"
            async with asyncio.timeout(30):
                worker = await self.start(path, "--backend", "native")
                self.assertIn(b"Listening", await worker.stdout.readline())
                async with aclosing(RemotePool(path).stream()) as stream:
                    self.assertLess(await stream.score(SILENCE), 0.5)

    async def test_status_tells_whether_the_worker_is_ready(self):
        async def status(path, *options):
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "koetaba", "status", path, *options,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )  # fmt: skip
            output, errors = await process.communicate()
            return process.returncode, output.decode(), errors.decode()

        with TemporaryDirectory(dir="/tmp") as folder:
            path = Path(folder) / "vad.sock"
            async with asyncio.timeout(60):
                code, output, errors = await status(path)
                self.assertEqual((code, output), (1, ""))
                self.assertRegex(errors, r"^no shared worker at .*vad.sock: No such")
                worker = await self.start(path, "--max-clients", "3")
                await worker.stdout.readline()
                async with aclosing(RemotePool(path).stream()) as stream:
                    await stream.score(SILENCE)
                    code, output, errors = await status(path)
                    self.assertEqual((code, errors), (0, ""))
                    self.assertIn("1 of 3 calls", output)
                    code, output, _ = await status(path, "--json")
                stats = json.loads(output)
                self.assertEqual((code, stats["max_clients"]), (0, 3))
                # The worker scored one window itself before it listened.
                self.assertEqual(stats["pool"]["succeeded"], 2)

    async def test_serve_ends_when_its_model_stops(self):
        # The pool detects a stuck model itself, which takes five seconds.
        code = """
import sys
from koetaba import PoolClosed, shared

class Pool(shared.VadPool):
    def stream(self):
        return Stream()

class Stream:
    async def score(self, pcm):
        if any(pcm):
            raise PoolClosed("the model is stuck")
        return 0

shared.VadPool = Pool
options = dict(zip(("runtime", "model"), sys.argv[2:]))
options = {name: value or None for name, value in options.items()}
options |= {"sample_rate": 16000, "max_batch_size": 8, "max_wait_us": 0}
sys.exit(shared.main(sys.argv[1], **options))
"""
        with TemporaryDirectory(dir="/tmp") as folder:
            path = Path(folder) / "vad.sock"
            assets = [value or "" for value in ASSETS.values()]
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-c", code, path, *assets,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )  # fmt: skip
            self.addAsyncCleanup(self.kill, process)
            async with asyncio.timeout(30):
                await process.stdout.readline()
                with self.assertRaises(StreamClosed):
                    await RemotePool(path).stream().score(LOUD)
                _, errors = await process.communicate()
            self.assertEqual(process.returncode, 1)
            self.assertIn(b"worker failed: the model is stuck", errors)
            self.assertNotIn(b"Traceback", errors)
            self.assertFalse(path.exists())

    async def test_serve_explains_a_failed_start(self):
        with TemporaryDirectory(dir="/tmp") as folder:
            path = Path(folder) / "vad.sock"
            Path(folder).chmod(0o755)
            for options, expected in (
                ((), b"mode 0700"),
                (("--max-batch-size", "9"), b"max_batch_size"),
            ):
                process = await self.start(path, *options)
                _, errors = await process.communicate()
                self.assertEqual(process.returncode, 1)
                self.assertIn(expected, errors)
                self.assertNotIn(b"Traceback", errors)


if __name__ == "__main__":
    unittest.main()
