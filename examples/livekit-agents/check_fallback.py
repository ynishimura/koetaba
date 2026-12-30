"""Take the shared worker away from a detector and let the job go on without it."""

import asyncio
import os
import signal
import sys
from collections import Counter
from contextlib import aclosing, asynccontextmanager, closing
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import numpy as np
from check import frames
from koetaba.shared import RemotePool
from livekit import rtc
from livekit.agents.vad import VADEventType as Event
from livekit.local_inference import VAD
from livekit.plugins.koetaba import KoetabaVAD
from livekit.plugins.koetaba import vad as plugin
from livekit.plugins.koetaba.worker import SharedSileroWorker

SPEECH = b"".join(bytes(frame.data) for frame in frames(16000))
UTTERANCE = [SPEECH[i : i + 1024] for i in range(0, len(SPEECH) - 1023, 1024)]
WINDOWS = 2 * UTTERANCE
# While the first utterance sounds, in the pause, and in the second utterance.
MOMENTS = 20, len(UTTERANCE) - 5, len(UTTERANCE) + 20


@asynccontextmanager
async def worker(path, *options):
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "koetaba", "serve", path, "--livekit", *options,
        stdout=asyncio.subprocess.PIPE,
    )  # fmt: skip
    try:
        if not (await process.stdout.readline()).startswith(b"Listening"):
            raise AssertionError("The shared worker did not start")
        yield process
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


async def replay(detector, *, at=None, fault=None, size=1):
    """Push packets of some windows. Return the scores and the speech events."""
    stream, scores, speech = detector.stream(), [], []
    try:
        for number in range(0, len(WINDOWS), size):
            if number == at:
                await fault()
            packet = b"".join(WINDOWS[number : number + size])
            stream.push_frame(rtc.AudioFrame(packet, 16000, 1, len(packet) // 2))
            while len(scores) * 1024 < number * 1024 + len(packet):
                async with asyncio.timeout(10):
                    event = await anext(stream)
                if event.type == Event.INFERENCE_DONE:
                    scores.append(event.probability)
                    if event.samples_index != 512 * len(scores):
                        raise AssertionError(f"Gap at window {number}: {event}")
                else:
                    speech.append(event.type)
    finally:
        await stream.aclose()
    return scores, speech


async def welcome(answer, reader, writer):
    """A worker of another version."""
    await reader.readexactly(16)
    writer.write(answer)
    writer.close()


async def check(policy, path):
    def shared(**options):
        errors = []
        detector = KoetabaVAD.shared(
            path, on_error=errors.append, policy=policy, **options
        )
        return detector, errors

    async def survive(detector, errors, **fault):
        scores, speech = await replay(detector, **fault)
        if errors or not detector.fallback_reason or speech != expected[1]:
            raise AssertionError(f"{policy} {fault}: {errors} {speech}")
        return scores

    async with worker(path):
        detector, errors = shared(fallback=True)
        expected = await replay(detector)
        kinds = [Event.START_OF_SPEECH, Event.END_OF_SPEECH] * 2
        if errors or detector.fallback_reason or expected[1] != kinds:
            raise AssertionError(f"Unexpected events with a worker: {expected[1]}")
        if policy == "plugin" and "koetaba._native" in sys.modules:
            raise AssertionError("A job loaded the native module for a healthy worker")

    # Without a worker, a call scores all of its audio in the job.
    local = KoetabaVAD.silero_defaults(plugin._InlinePool(), policy=policy)
    alone, _ = await replay(local)
    if await survive(*shared(fallback=True)) != alone:
        raise AssertionError("The first audio of a call was lost")

    for number in signal.SIGKILL, signal.SIGSTOP:
        for at in MOMENTS:
            async with worker(path) as process:

                async def fault(process=process, number=number):
                    process.send_signal(number)

                detector, errors = shared(fallback=True, timeout=0.5)
                scores = await survive(detector, errors, at=at, fault=fault)
                # The next detector has heard the last second, so its first
                # score continues where the worker stopped.
                off = [abs(a - b) for a, b in zip(scores, expected[0], strict=True)]
                if any(off[:at]) or off[at] > 0.05:
                    raise AssertionError(f"{policy} {at}: scores differ by {off[at]}")

    # One client fits. Its neighbour must neither wait nor disturb it.
    async with worker(path, "--max-clients", "1"):
        first = RemotePool(path).stream()
        await first.score(bytes(1024))
        detector, errors = shared(fallback=True)
        if await survive(detector, errors) != alone:
            raise AssertionError("A full worker cost the first audio")
        await first.score(bytes(1024))
        await first.aclose()
        # The next call uses the worker again. An earlier one stays where it is.
        again, errors = shared(fallback=True)
        if await replay(again) != expected or again.fallback_reason or errors:
            raise AssertionError("A new call did not return to the worker")
        if (await replay(detector))[0] != alone:
            raise AssertionError("A call changed its detector twice")

    answers = b"KOETABA\0" + b"\0\2\3", b"another." + b"\0\1\0"
    for answer in answers:
        server = await asyncio.start_unix_server(partial(welcome, answer), path)
        async with server:
            await survive(*shared(fallback=True))
        path.unlink(missing_ok=True)

    # Without a model in the job, the owner hears of it once.
    detector, errors = shared(fallback=True)
    with patch.object(plugin, "_InlineStream", side_effect=RuntimeError("no model")):
        try:
            await replay(detector)
        except RuntimeError as exc:
            if errors != [exc] or "no model" not in str(exc):
                raise
        else:
            raise AssertionError("A call went on without any detector")
    print(f"{policy}: calls go on after {len(MOMENTS)} kills, {len(MOMENTS)} hangs,")
    print("  no worker, a full one and two of another version")


def follow(at):
    """Scores of a model that hears one second, then all windows from here on."""
    with closing(VAD()) as model:
        heard = [
            model.predict(np.frombuffer(window, dtype="<i2"))
            for window in WINDOWS[max(0, at - 31) :]
        ]
    return heard[min(at, 31) :]


async def check_pairs(path):
    """Lose an SDK worker that answers two windows at once."""
    for number in signal.SIGKILL, signal.SIGSTOP:
        for at in MOMENTS:
            at -= at % 2
            errors = []
            async with aclosing(SharedSileroWorker(path)) as model:
                pid = await model.start()
                detector = KoetabaVAD.shared(
                    path, on_error=errors.append, policy="builtin", timeout=0.5,
                    fallback=True, paired=True,
                )  # fmt: skip
                expected = await replay(detector, size=2)
                if detector.fallback_reason or len(expected[1]) != 4:
                    raise AssertionError(f"Unexpected events in pairs: {expected[1]}")

                async def fault(pid=pid, number=number):
                    os.kill(pid, number)

                scores, speech = await replay(detector, at=at, fault=fault, size=2)
                if number == signal.SIGSTOP:
                    os.kill(pid, signal.SIGKILL)
            if errors or not detector.fallback_reason or speech != expected[1]:
                raise AssertionError(f"Pairs, {number} at {at}: {errors} {speech}")
            if scores != expected[0][:at] + follow(at):
                raise AssertionError(f"Pairs, {number} at {at}: scores differ")
    print("pairs of windows: calls go on after 3 kills and 3 hangs")


async def check_segments(path):
    """A flush after the change starts a new segment without earlier audio."""
    async with worker(path) as process:
        detector = KoetabaVAD.shared(
            path, on_error=lambda exc: None, policy="builtin", fallback=True
        )
        stream, counts = detector.stream(), Counter()
        try:
            for step in range(4):
                if step == 1:  # Idle when the worker ends, and flushed after it.
                    process.kill()
                    await process.wait()
                stream.push_frame(rtc.AudioFrame(UTTERANCE[0], 16000, 1, 512))
                event = await anext(stream)
                counts[event.samples_index, round(event.probability, 3)] += 1
                stream.flush()
        finally:
            await stream.aclose()
    if len(counts) != 1 or not detector.fallback_reason:
        raise AssertionError(f"Segments differ: {counts}")


async def main():
    with TemporaryDirectory(dir="/tmp") as folder:
        path = Path(folder) / "vad.sock"
        for policy in "plugin", "builtin":
            await check(policy, path)
        await check_pairs(path)
        await check_segments(path)


if __name__ == "__main__":
    asyncio.run(main())
