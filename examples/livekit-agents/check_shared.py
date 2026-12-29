"""Interrupt one AgentSession process while another shares the same model."""

import asyncio
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from check import replay_session
from koetaba import PoolClosed, StreamClosed, VadPool
from koetaba.shared import RemotePool, serve
from livekit import rtc
from livekit.agents.vad import VADEventType as Event
from livekit.plugins.koetaba import KoetabaVAD


async def check_cli(client):
    # Use two installations. Only the worker has the Silero extra.
    with TemporaryDirectory(dir="/tmp") as tmp:
        path = Path(tmp) / "vad.sock"
        check = (client, "-I", "-m", "livekit.plugins.koetaba", "--socket", path)
        server = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            "-m",
            "koetaba",
            "serve",
            path,
            "--livekit",
            stdout=asyncio.subprocess.PIPE,
        )
        try:
            async with asyncio.timeout(60):
                if await server.stdout.readline() != f"Listening on {path}\n".encode():
                    raise AssertionError("Shared LiveKit worker did not start")
                probe = await asyncio.create_subprocess_exec(*check)
                if await probe.wait():
                    raise AssertionError("Model-free client failed its socket check")
                server.terminate()
                if await server.wait():
                    raise AssertionError("Shared LiveKit worker failed to stop")
                offline = await asyncio.create_subprocess_exec(
                    *check, stderr=asyncio.subprocess.PIPE
                )
                _, error = await offline.communicate()
                if not offline.returncode or b"no shared worker" not in error:
                    raise AssertionError("Socket check missed a stopped worker")
        finally:
            if server.returncode is None:
                server.kill()
                await server.wait()


@asynccontextmanager
async def speaking_job(socket, rate, silence):
    env = os.environ.copy()
    for name in ("ORT_LIBRARY", "SILERO_MODEL"):
        del env[name]
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        __file__,
        str(socket),
        str(rate),
        str(silence),
        env=env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    try:
        if await process.stdout.readline() != b"speaking\n":
            raise AssertionError(f"{rate} Hz agent never started speaking")
        yield process
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


async def finish(process):
    # A successful exit requires the speaking -> listening transition.
    output, _ = await process.communicate(b"resume\n")
    if process.returncode or output != b"listening\n":
        raise AssertionError(f"Agent failed to finish: {process.returncode}")


async def restart(socket, pool):
    # Interrupt an established stream after the first inference. A new
    # listener on the same path must never inherit the interrupted window.
    errors = []
    detector = KoetabaVAD.shared(socket, on_error=errors.append)
    stream = detector.stream()
    frame = rtc.AudioFrame.create(16000, 1, 512)
    try:
        async with serve(socket, pool):
            stream.push_frame(frame)
            if (await anext(stream)).type != Event.INFERENCE_DONE:
                raise AssertionError("Missing first inference")
        before = pool.stats().succeeded
        async with serve(socket, pool):
            stream.push_frame(frame)
            try:
                await anext(stream)
            except StreamClosed as exc:
                if errors != [exc] or pool.stats().succeeded != before:
                    raise AssertionError("Lost failure notification or retried audio")
            else:
                raise AssertionError("A stale stream survived a worker restart")
            await replay_session(RemotePool(socket), 16000)
    finally:
        await stream.aclose()
    print("Interrupted stream failed once and a new session used the restarted worker")


async def check_shared():
    with (
        TemporaryDirectory(dir="/tmp") as tmp,
        VadPool(
            runtime_path=os.environ["ORT_LIBRARY"],
            model_path=os.environ["SILERO_MODEL"],
        ) as pool,
    ):
        socket = Path(tmp) / "vad.sock"
        silence = await pool.stream().score(bytes(1024))
        async with (
            serve(socket, pool),
            asyncio.timeout(90),
            speaking_job(socket, 48000, silence) as survivor,
            speaking_job(socket, 16000, silence) as interrupted,
        ):
            interrupted.kill()
            await interrupted.wait()
            async with speaking_job(socket, 16000, silence) as replacement:
                await asyncio.gather(finish(survivor), finish(replacement))
        try:
            await replay_session(RemotePool(socket), 16000)
        except PoolClosed:
            print("Agent closed after a failed connection to the stopped worker")
        else:
            raise AssertionError("Session succeeded without a running worker")
        async with asyncio.timeout(30):
            await restart(socket, pool)
        stats = pool.stats()
        if stats.succeeded < 4 or stats.inference_errors or stats.inflight:
            raise AssertionError(f"Unexpected shared worker results {stats}")
        print("Surviving and replacement agents both returned to listening")


async def job(socket, rate, silence):
    # Probe the very connection used by this session before it receives speech.
    # pause() stops this event loop until the replacement job has started.
    stream = RemotePool(socket, timeout=60).stream()
    if abs(await stream.score(bytes(1024)) - silence) > 1e-6:
        raise AssertionError("New job inherited a previous job's detector state")

    class SingleStream:
        def stream(self):
            return stream

    def pause():
        # Stop just this test process at speech onset, with a live connection.
        print("speaking", flush=True)
        if sys.stdin.readline() != "resume\n":
            raise AssertionError("Parent closed the control pipe")

    await replay_session(SingleStream(), rate, on_speaking=pause)
    print("listening", flush=True)


if __name__ == "__main__":
    if len(sys.argv) <= 2:
        if len(sys.argv) == 2:
            asyncio.run(check_cli(sys.argv[1]))
        asyncio.run(check_shared())
    else:
        asyncio.run(job(Path(sys.argv[1]), int(sys.argv[2]), float(sys.argv[3])))
