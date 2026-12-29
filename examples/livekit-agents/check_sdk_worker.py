"""Check independent SDK histories, v1 framing and one worker's lifecycle."""

import asyncio
import os
import random
import signal
import sys
import threading
from contextlib import aclosing
from pathlib import Path
from tempfile import TemporaryDirectory

import koetaba
import numpy as np
from koetaba import StreamClosed, shared
from livekit import rtc
from livekit.local_inference import VAD
from livekit.plugins.koetaba import KoetabaVAD
from livekit.plugins.koetaba.worker import LoopSileroWorker, SharedSileroWorker, _Call

SILENCE = bytes(1024)


async def wire(path):
    reader, writer = await asyncio.open_unix_connection(path)
    try:
        hello = shared._HELLO.pack(shared._MAGIC, 1, 16000, 512)
        writer.write(hello[:3])
        await asyncio.sleep(0.01)
        writer.write(hello[3:])
        welcome = await reader.readexactly(shared._WELCOME.size)
        assert shared._WELCOME.unpack(welcome) == (shared._MAGIC, 1, 0)
        with VAD() as model:
            for seq, fresh in enumerate((1, 0, 1)):
                if fresh:
                    model.reset()
                request = shared._REQUEST.pack(seq, fresh, 1024) + SILENCE
                for piece in (request[:1], request[1:8], request[8:]):
                    writer.write(piece)
                    await asyncio.sleep(0.01)
                reply = await reader.readexactly(shared._REPLY.size)
                score = model.predict(np.frombuffer(SILENCE, dtype=np.int16))
                assert shared._REPLY.unpack(reply) == (seq, 0, score)
        writer.write(shared._REQUEST.pack(4, 0, 1024))
        reply = await reader.readexactly(shared._REPLY.size)
        assert shared._REPLY.unpack(reply) == (4, 3, 0)
        assert not await reader.read()
    finally:
        writer.close()
        await writer.wait_closed()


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
    async with aclosing(pool.stream()) as extra:
        try:
            await extra.score(SILENCE)
        except koetaba.QueueFull:
            pass
        else:
            raise AssertionError("Unexpected admission beyond 64 calls")
    return clients


async def check(path):
    pool = shared.RemotePool(path)

    async def compare(seed):
        rng = random.Random(seed)
        async with aclosing(pool.stream()) as stream:
            with VAD() as model:
                for _ in range(30):
                    pcm = rng.randbytes(1024)
                    score = model.predict(np.frombuffer(pcm, dtype=np.int16))
                    assert await stream.score(pcm) == score

    threads = threading.enumerate()
    async with aclosing(LoopSileroWorker(path)) as worker:
        assert await worker.start() == await worker.start() == os.getpid()
        await wire(path)
        await asyncio.gather(*(compare(i) for i in range(16)))
        before = worker.stats()
        await metrics(path)
        after = worker.stats()
        assert after["resets"] == before["resets"] + 1
        assert after["connections"] == before["connections"] + 1
        assert worker.stats()["succeeded"] == 3 + 16 * 30 + 64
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
        owners = await asyncio.gather(*(worker.start() for _ in range(3)))
        assert set(owners) == {os.getpid()}
        thread = worker._runner
        await wire(path)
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

    async with aclosing(SharedSileroWorker(path)) as worker:
        pids = await asyncio.gather(*(worker.start() for _ in range(3)))
        assert len(set(pids)) == 1 and pids[0] != os.getpid()
        await wire(path)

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


async def main():
    call = _Call(None, 0, True)
    assert call.pcm.flags.aligned and call.pcm.size == 512
    call.buf[shared._REQUEST.size :] = bytes.fromhex("3412") * 512
    assert np.all(call.pcm == 0x1234)
    with TemporaryDirectory(dir="/tmp") as root:
        async with asyncio.timeout(40):
            await check(Path(root) / "vad.sock")
    print("SDK worker histories, metrics, fragments, capacity, crash and restart OK")


if __name__ == "__main__":
    asyncio.run(main())
