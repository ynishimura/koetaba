"""Run against a Linux shared_worker with ORT_LIBRARY and SILERO_MODEL set."""

import asyncio
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from koetaba import QueueFull, StreamClosed
from koetaba.shared import RemotePool


@asynccontextmanager
async def running(binary, path):
    worker = await asyncio.create_subprocess_exec(
        binary, path, stdout=asyncio.subprocess.PIPE
    )
    try:
        if await worker.stdout.readline() != f"Listening on {path}\n".encode():
            raise AssertionError("Native worker did not start")
        yield
    finally:
        if worker.returncode is None:
            worker.kill()
        await worker.wait()


async def check(binary, path):
    pool = RemotePool(path)
    silence = bytes(1024)
    calls = [pool.stream() for _ in range(64)]
    async with running(binary, path):
        first = await asyncio.gather(*(call.score(silence) for call in calls))
        if len(set(first)) != 1:
            raise AssertionError("Different initial scores for identical inputs")
        overflow = pool.stream()
        try:
            await overflow.score(silence)
        except QueueFull:
            pass
        else:
            raise AssertionError("The 65th connection should be refused")
        finally:
            await overflow.aclose()
        await asyncio.gather(*(call.aclose() for call in calls[1:]))
        await calls[0].score(silence)

    # Kill the process with a live client. The new worker must reclaim the
    # stale path without resuming or replaying that client's stream.
    async with running(binary, path):
        try:
            await calls[0].score(silence)
        except StreamClosed:
            pass
        else:
            raise AssertionError("An interrupted stream survived a restart")
        finally:
            await calls[0].aclose()
        fresh = pool.stream()
        try:
            if await fresh.score(silence) != first[0]:
                raise AssertionError("Replacement stream inherited old state")
        finally:
            await fresh.aclose()


async def main(binary):
    with TemporaryDirectory(dir="/tmp") as folder:
        async with asyncio.timeout(30):
            await check(binary, Path(folder) / "vad.sock")
    print("64 streams, overload, interrupted client and fresh state after restart OK")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1]))
