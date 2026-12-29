"""Offline SDK integration check. No room, credentials or network calls."""

import asyncio
import math
import sys
from importlib.util import find_spec

from check_room import check_room
from frames import probabilities
from koetaba import VadPool
from livekit import rtc


async def events(pcm, size, rate=16000):
    for offset in range(0, len(pcm), size):
        chunk = pcm[offset : offset + size]
        frame = rtc.AudioFrame(chunk, rate, 1, len(chunk) // 2)
        yield rtc.AudioFrameEvent(frame)


async def compare(pool, pcm, size):
    actual = [p async for p in probabilities(pool, events(pcm, size))]
    direct = pool.stream()
    if len(actual) != len(pcm) // 1024:
        raise AssertionError("Wrong window count at disconnect")
    for offset, probability in enumerate(actual):
        start = offset * 1024
        expected = await direct.score(pcm[start : start + 1024])
        if not math.isclose(probability, expected, abs_tol=1e-6):
            raise AssertionError(f"Score mismatch at window {offset}")
    return len(actual)


async def check(runtime, model):
    if find_spec("pipecat"):
        raise AssertionError("Run this check without Pipecat")
    with VadPool(runtime_path=runtime, model_path=model, max_wait_us=1000) as pool:
        # Different call lengths leave different partial windows at disconnect.
        async with asyncio.timeout(10):
            counts = await asyncio.gather(
                compare(pool, bytes(320 * 37), 320),
                compare(pool, bytes(range(256)) * 53, 640),
                compare(pool, b"\xff\x7f" * 5000, 1920),
            )
            await compare(pool, bytes(1024), 320)
            try:
                await anext(probabilities(pool, events(bytes(640), 640, 48000)))
            except ValueError:
                pass
            else:
                raise AssertionError("48 kHz must not be interpreted as 16 kHz")
            await check_room(pool, cancel=False)
            await check_room(pool, cancel=True)
        print("LiveKit frames matched direct PCM, windows per track", counts)
        print("LiveKit track isolation, rejoin, disconnect and cancellation passed")


if __name__ == "__main__":
    asyncio.run(check(*sys.argv[1:]))
