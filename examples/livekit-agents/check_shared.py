"""Two independent AgentSession processes using a single local Silero worker."""

import asyncio
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from check import replay_session
from koetaba import StreamClosed, VadPool
from shared_pool import RemotePool, serve


async def child(socket, rate):
    # Only the parent has access to the model and runtime paths.
    env = os.environ.copy()
    for name in ("ORT_LIBRARY", "SILERO_MODEL"):
        del env[name]
    process = await asyncio.create_subprocess_exec(
        sys.executable, __file__, str(socket), str(rate), env=env
    )
    try:
        if await process.wait():
            raise RuntimeError(f"{rate} Hz agent exited with {process.returncode}")
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


async def check_shared():
    with (
        TemporaryDirectory(dir="/tmp") as tmp,
        VadPool(
            runtime_path=os.environ["ORT_LIBRARY"],
            model_path=os.environ["SILERO_MODEL"],
        ) as pool,
    ):
        socket = Path(tmp) / "vad.sock"
        async with (
            serve(socket, pool),
            asyncio.timeout(60),
            asyncio.TaskGroup() as group,
        ):
            for rate in (16000, 48000):
                group.create_task(child(socket, rate))
        try:
            await replay_session(RemotePool(socket), 16000)
        except StreamClosed:
            print("Agent closed after a failed connection to the stopped worker")
        else:
            raise AssertionError("Session succeeded without a running worker")
        stats = pool.stats()
        if stats.succeeded < 2 or stats.inference_errors or stats.inflight:
            raise AssertionError(f"Unexpected shared worker results {stats}")
        print(f"Shared worker delivered {stats.succeeded} scores to two agents")


if __name__ == "__main__":
    if len(sys.argv) == 1:
        asyncio.run(check_shared())
    else:
        rate = int(sys.argv[2])
        asyncio.run(replay_session(RemotePool(Path(sys.argv[1])), rate))
        print(f"{rate} Hz agent detected speech and returned to listening")
