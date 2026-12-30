"""Check independent SDK histories, v1 and v2 framing and worker lifecycle."""

import asyncio
import os
import random
import signal
import sys
import threading
from collections import Counter
from contextlib import aclosing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import koetaba
import numpy as np
from koetaba import StreamClosed, shared
from livekit import rtc
from livekit.local_inference import VAD, init_vad
from livekit.plugins.koetaba import KoetabaVAD
from livekit.plugins.koetaba.worker import (
    _TIMEOUT,
    LoopSileroWorker,
    SharedSileroWorker,
    _Call,
)

SILENCE = bytes(1024)


async def wire(path, version=1, *, full=False):
    reader, writer = await asyncio.open_unix_connection(path)
    try:
        hello = shared._HELLO.pack(shared._MAGIC, version, 16000, 512)
        writer.write(hello[:3])
        await asyncio.sleep(0.01)
        writer.write(hello[3:])
        welcome = await reader.readexactly(shared._WELCOME.size)
        if full:
            assert shared._WELCOME.unpack(welcome) == (
                shared._MAGIC,
                version,
                shared._FULL,
            )
            assert not await reader.read()
            return
        assert shared._WELCOME.unpack(welcome) == (shared._MAGIC, version, 0)
        lengths = (1, 1, 1) if version == 1 else (2, 1, 2)
        rng = random.Random(17)
        seq = 0
        with VAD() as model:
            for windows, fresh in zip(lengths, (1, 0, 1), strict=True):
                if fresh:
                    model.reset()
                pcms = [rng.randbytes(1024) for _ in range(windows)]
                request = shared._REQUEST.pack(seq, fresh, windows * 1024) + b"".join(
                    pcms
                )
                for piece in (request[:1], request[1:8], request[8:-1], request[-1:]):
                    writer.write(piece)
                    await asyncio.sleep(0.01)
                for pcm in pcms:
                    reply = await reader.readexactly(shared._REPLY.size)
                    score = model.predict(np.frombuffer(pcm, dtype=np.int16))
                    assert shared._REPLY.unpack(reply) == (seq, 0, score)
                    seq += 1
        # Only v2 handles two windows. The sequence counts windows, not requests.
        invalid = seq if version == 1 else seq + 1
        writer.write(shared._REQUEST.pack(invalid, 0, 2048))
        reply = await reader.readexactly(shared._REPLY.size)
        assert shared._REPLY.unpack(reply) == (invalid, shared._UNSUPPORTED, 0)
        assert not await reader.read()
    finally:
        writer.close()
        await writer.wait_closed()


def pair_boundary():
    """One write per pair, including across a sequence wrap. Never send half."""
    writes = []

    class Socket:
        def recv_into(self, buf):
            buf[: len(self.piece)] = self.piece
            return len(self.piece)

        def send(self, data):
            writes.append(bytes(data))
            return len(data)

    class Model:
        def predict(self, pcm):
            assert pcm.flags.aligned and pcm.size == 512
            if pcm[0] < 0:
                raise RuntimeError("second prediction failed")
            return float(pcm[0]) / 4

    sock = Socket()
    stats = Counter()
    # A stalled handshake needs no PCM buffers. Allocate once the version is known.
    call = _Call(sock, 0, True)
    assert len(call.buf) < len(SILENCE)
    sock.piece = shared._HELLO.pack(shared._MAGIC, 1, 16000, 512)
    assert call.read(1, Model, stats)
    assert writes.pop() == shared._WELCOME.pack(shared._MAGIC, 1, shared._OK)
    assert call.pcm.flags.aligned and call.pcm.size == 512
    call.buf[shared._REQUEST.size :] = bytes.fromhex("3412") * 512
    assert np.all(call.pcm == 0x1234)

    call = _Call(sock, 0, True)
    sock.piece = shared._HELLO.pack(shared._MAGIC, 2, 16000, 512)
    assert call.read(1, Model, stats)
    assert writes.pop() == shared._WELCOME.pack(shared._MAGIC, 2, shared._OK)
    call.seq = 2**32 - 1
    sock.piece = shared._REQUEST.pack(call.seq, 1, 2048) + b"\x01\0" * 512
    assert call.read(2, Model, stats)
    assert call.deadline == 2 + _TIMEOUT and not writes and call.model is None
    sock.piece = b"\x02\0" * 512
    assert call.read(3, Model, stats) and call.seq == 1
    assert writes == [
        shared._REPLY.pack(2**32 - 1, 0, 0.25) + shared._REPLY.pack(0, 0, 0.5)
    ]
    writes.clear()
    sock.piece = shared._REQUEST.pack(1, 0, 2048) + SILENCE + b"\xff" * 1024
    assert not call.read(4, Model, stats) and not writes
    assert stats["succeeded"] == 2 and stats["paired"] == 1 and stats["errors"] == 1


async def metrics(path):
    reports, errors = [], []
    vad = KoetabaVAD.shared(path, policy="builtin", on_error=errors.append)
    vad.on("metrics_collected", reports.append)
    async with aclosing(vad.stream()) as stream:
        for n in range(64):
            if n == 15:
                stream.flush()
            stream.push_frame(rtc.AudioFrame(SILENCE, 16000, 1, 512))
        stream.end_input()
        events = [event async for event in stream]
    assert not errors and len(events) == 64 and len(reports) == 2
    assert events[15].samples_index == 512 and events[15].timestamp == 0.032
    assert events[15].probability == events[0].probability
    for i, report in enumerate(reports):
        assert report.inference_count == 32 and report.label == vad._label
        assert report.metadata.model_name == vad.model
        assert report.metadata.model_provider == vad.provider
        assert report.timestamp > 0 and report.idle_time >= 0
        elapsed = [e.inference_duration for e in events[i * 32 : (i + 1) * 32]]
        assert abs(report.inference_duration_total - sum(elapsed)) < 1e-10


async def fill(pool):
    clients = [pool.stream() for _ in range(64)]
    scores = await asyncio.gather(*(c.score(SILENCE) for c in clients))
    assert len(set(scores)) == 1
    await wire(pool.path, 2, full=True)
    async with aclosing(pool.stream()) as extra:
        try:
            await extra.score(SILENCE)
        except koetaba.QueueFull:
            pass
        else:
            raise AssertionError("Unexpected admission beyond 64 calls")
    return clients


async def affinity(path):
    if not hasattr(os, "sched_getaffinity"):
        async with aclosing(SharedSileroWorker(path, cpu=0)) as worker:
            try:
                await worker.start()
            except NotImplementedError:
                return
            raise AssertionError("CPU pinning requires Linux")
    original = os.sched_getaffinity(0)
    cpu = min(original)
    for threaded in (True, False):
        async with aclosing(
            SharedSileroWorker(path, in_process=threaded, cpu=cpu)
        ) as worker:
            await worker.start()
            assert worker.stats()["cpus"] == [cpu]
            assert os.sched_getaffinity(0) == original
        assert not path.exists()
    async with aclosing(SharedSileroWorker(path, cpu=max(original) + 1)) as worker:
        try:
            await worker.start()
        except ValueError:
            pass
        else:
            raise AssertionError("Affinity escaped the parent's CPU mask")
    assert os.sched_getaffinity(0) == original and not path.exists()


async def check(path):
    pool = shared.RemotePool(path)
    paired = shared.RemotePool(path, paired=True)

    async def compare(seed):
        rng = random.Random(seed)
        client = paired if seed % 2 else pool
        async with aclosing(client.stream()) as stream:
            with VAD() as model:
                for _ in range(15):
                    frames = (rng.randbytes(1024), rng.randbytes(1024))
                    expected = tuple(
                        model.predict(np.frombuffer(pcm, dtype=np.int16))
                        for pcm in frames
                    )
                    if client is paired:
                        assert await stream.score_pair(*frames) == expected
                    else:
                        for pcm, score in zip(frames, expected, strict=True):
                            assert await stream.score(pcm) == score

    threads = threading.enumerate()
    async with aclosing(LoopSileroWorker(path)) as worker:
        assert await worker.start() == await worker.start() == os.getpid()
        await wire(path)
        await wire(path, 2)
        assert worker.stats()["paired"] == 2 and worker.stats()["succeeded"] == 8
        await asyncio.gather(*(compare(i) for i in range(16)))
        before = worker.stats()
        assert before["paired"] == 2 + 8 * 15
        await metrics(path)
        after = worker.stats()
        assert after["resets"] == before["resets"] + 1
        assert after["connections"] == before["connections"] + 1
        assert worker.stats()["succeeded"] == 8 + 16 * 30 + 64
        assert threading.enumerate() == threads
        errors = []
        detector = KoetabaVAD.shared(path, policy="builtin", on_error=errors.append)
        frame = rtc.AudioFrame(SILENCE, 16000, 1, 512)
        async with aclosing(detector.stream()) as stream:
            stream.push_frame(frame)
            assert (await anext(stream)).samples_index == 512
            await worker.aclose()
            assert not path.exists()
            await worker.start()
            stream.push_frame(frame)
            try:
                await anext(stream)
            except StreamClosed as exc:
                assert errors == [exc]
            else:
                raise AssertionError("Restart did not invalidate the old stream")
            assert worker.stats()["succeeded"] == 0
        async with aclosing(detector.stream()) as fresh:
            fresh.push_frame(frame)
            assert (await anext(fresh)).samples_index == 512
        assert worker.stats()["succeeded"] == 1
    assert not path.exists()

    async with aclosing(SharedSileroWorker(path, in_process=True)) as worker:
        # First audio from simultaneous jobs must not pay for loading the model.
        with patch("livekit.local_inference.init_vad", wraps=init_vad) as load:
            owners = await asyncio.gather(*(worker.start() for _ in range(3)))
            load.assert_called_once_with()
        assert set(owners) == {os.getpid()}
        thread = worker._runner
        # Listening for startup on the control fd needs no executor thread.
        assert set(threading.enumerate()) == {*threads, thread}
        assert "cpus" not in worker.stats()
        await wire(path)
        await wire(path, 2)
        await asyncio.gather(*(compare(i) for i in range(16)))
        async with aclosing(pool.stream()) as stream:
            await stream.score(SILENCE)
            worker._control.send("stop")
            await asyncio.to_thread(thread.join, 5)
            assert not thread.is_alive()
            assert await worker.start() == os.getpid() and worker._runner is not thread
            try:
                await stream.score(SILENCE)
            except StreamClosed:
                pass
            else:
                raise AssertionError("Lost thread did not invalidate its old stream")
            await compare(888)
        assert "koetaba._native" not in sys.modules
    assert not path.exists()

    async with aclosing(SharedSileroWorker(path, in_process=True)) as worker:
        with patch(
            "livekit.local_inference.init_vad", side_effect=RuntimeError("load")
        ):
            try:
                await worker.start()
            except RuntimeError as exc:
                assert str(exc) == "load" and not path.exists()
            else:
                raise AssertionError("Worker reported ready without a model")

    async with aclosing(SharedSileroWorker(path)) as worker:
        pids = await asyncio.gather(*(worker.start() for _ in range(3)))
        assert len(set(pids)) == 1 and pids[0] != os.getpid()
        await wire(path)
        await wire(path, 2)

        # A stalled peer must not block the other calls.
        _, stalled = await asyncio.open_unix_connection(path)
        stalled.write(b"KOE")
        await asyncio.gather(*(compare(i) for i in range(12)))
        stalled.close()
        await stalled.wait_closed()
        await worker.aclose()
        assert not path.exists()

        pid = await worker.start()
        clients = await fill(pool)
        os.kill(pid, signal.SIGKILL)
        await asyncio.to_thread(worker._runner.join, 5)
        assert await worker.start() != pid
        try:
            await clients[0].score(SILENCE)
        except StreamClosed:
            pass
        else:
            raise AssertionError("Lost worker did not invalidate its old stream")
        await asyncio.gather(*(c.aclose() for c in clients))
        await compare(777)
    assert not path.exists()

    async with aclosing(LoopSileroWorker(path)) as worker:
        await worker.start()
        clients = await fill(pool)
        assert worker.stats()["active_streams"] == 64
        await asyncio.gather(*(c.aclose() for c in clients))
        async with asyncio.timeout(2):
            while worker.stats()["active_streams"]:
                await asyncio.sleep(0.01)
        reader, stalled = await asyncio.open_unix_connection(path)
        try:
            stalled.write(b"KOE")
            await compare(666)
            # The loop's idle sweep must eventually remove a partial hello.
            assert not await asyncio.wait_for(reader.read(), 8)
        finally:
            stalled.close()
            await stalled.wait_closed()
    assert not path.exists()


async def siblings(root):
    """Two selectors in one process keep separate counters and histories."""
    left, right = root / "left.sock", root / "right.sock"
    rng = random.Random(2026)

    async def compare(stream, model):
        frames = rng.randbytes(1024), rng.randbytes(1024)
        expected = tuple(model.predict(np.frombuffer(p, dtype="<i2")) for p in frames)
        assert await stream.score_pair(*frames) == expected

    async with (
        aclosing(SharedSileroWorker(left, in_process=True)) as a,
        aclosing(SharedSileroWorker(right, in_process=True)) as b,
    ):
        assert await asyncio.gather(a.start(), b.start()) == [os.getpid()] * 2
        async with (
            aclosing(shared.RemotePool(left, paired=True).stream()) as first,
            aclosing(shared.RemotePool(right, paired=True).stream()) as second,
        ):
            with VAD() as one, VAD() as two:
                await asyncio.gather(compare(first, one), compare(second, two))
                assert a.stats()["paired"] == b.stats()["paired"] == 1
                await a.aclose()
                assert not left.exists() and right.exists()
                await compare(second, two)
                await a.start()
                assert a.stats()["connections"] == 0
                await compare(second, two)
        counters = b.stats()
        assert counters["succeeded"] == 6 and counters["paired"] == 3
        assert counters["connections"] == 1 and counters["active_streams"] == 0
    assert not left.exists() and not right.exists()


async def main():
    pair_boundary()
    with TemporaryDirectory(dir="/tmp") as root:
        async with asyncio.timeout(40):
            await check(Path(root) / "vad.sock")
            await affinity(Path(root) / "affinity.sock")
            await siblings(Path(root))
    print("SDK worker histories, metrics, fragments, capacity, crash and restart OK")


if __name__ == "__main__":
    asyncio.run(main())
