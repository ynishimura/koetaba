"""Random calls on a shared model must match stock Pipecat, one call at a time.

Usage: random_calls.py [FIRST_SEED [ROUNDS]]

Calls send uneven chunks, hang up, reconnect, cancel and overflow the queue. Some
rounds close the pool under load. A seed repeats the plan, not the exact timing.
"""

import asyncio
import json
import subprocess
import sys
from contextlib import suppress
from pathlib import Path
from typing import NamedTuple

import numpy as np
from compatibility import stream

PARTS = 6
# React to short sounds, so that brief calls still change state often.
SETTINGS = {"confidence": 0.5, "start_secs": 0.06, "stop_secs": 0.1, "min_volume": 0.0}


class Session(NamedTuple):
    """One connection. It ends at chunk `stop` by hangup or cancellation."""

    chunks: list
    stop: int
    cancel: bool


def audio(random, speech):
    """Two to six seconds that mix speech, silence and noise at random levels."""
    parts = []
    for _ in range(random.integers(4, 8)):
        size = int(random.integers(4000, 16000))
        start = int(random.integers(0, len(speech) - size))
        kind = random.integers(4)
        part = np.zeros(size) if kind == 0 else speech[start : start + size]
        if kind == 1:
            part = random.standard_normal(size) * 500
        parts.append(part * random.choice([0.05, 0.5, 1, 4]))
    return np.clip(np.concatenate(parts), -32768, 32767).astype("<i2").tobytes()


def session(random, speech):
    data = audio(random, speech)
    fixed = int(random.choice([0, 320, 640, 1920]))
    chunks = []
    while data:
        size = fixed or int(random.integers(1, 5000))
        chunks.append(data[:size])
        data = data[size:]
    return Session(
        chunks, int(random.integers(1, len(chunks))), bool(random.integers(2))
    )


def plan(seed):
    raw = np.fromfile(Path(__file__).parent / ".audio" / "out.raw", dtype="<i2")
    speech = raw[np.arange(len(raw) * 2 // 3) * 3 // 2]
    random = np.random.default_rng(seed)
    return [
        [session(random, speech) for _ in range(random.integers(1, 4))]
        for _ in range(random.integers(6, 16))
    ]


async def reference(seeds):
    from pipecat.audio.vad.silero import SileroVADAnalyzer
    from pipecat.audio.vad.vad_analyzer import VADParams

    return [
        [
            [
                await stream(SileroVADAnalyzer(params=VADParams(**SETTINGS)), s.chunks)
                for s in call
            ]
            for call in plan(seed)
        ]
        for seed in seeds
    ]


async def connect(analyzer, session, random, counts):
    """Return the scores and states of the chunks that the analyzer completed."""
    from koetaba import QueueFull, StreamClosed

    scores, states = [], []
    original = analyzer.voice_confidence

    def observe(buffer):
        scores.append(float(original(buffer)))
        return scores[-1]

    analyzer.voice_confidence = observe
    try:
        for chunk in session.chunks[: session.stop]:
            while True:
                try:
                    states.append((await analyzer.analyze_audio(chunk)).value)
                    break
                except QueueFull:
                    counts["queue full"] += 1
                    if analyzer.closed:
                        counts["chunk lost"] += 1
                        return scores, states
                    await asyncio.sleep(0.002)
            if random.integers(8) == 0:
                await asyncio.sleep(random.random() / 500)
        last = asyncio.create_task(analyzer.analyze_audio(session.chunks[session.stop]))
        await asyncio.sleep(random.choice([0, 0.0003, 0.001]))
        if session.cancel:
            # The chunk may still complete, so do not compare it.
            counts["cancelled"] += last.cancel()
            with suppress(asyncio.CancelledError, QueueFull, StreamClosed):
                await last
        else:
            await analyzer.cleanup()
            with suppress(QueueFull):
                states.append((await last).value)
            counts["hung up"] += 1
            if not analyzer.closed:
                raise AssertionError("The analyzer is open after cleanup")
        return scores, states
    except RuntimeError as error:
        # The caller checks that the pool was really closed.
        error.partial = scores, states
        raise
    finally:
        await analyzer.cleanup()


async def overload(pool, counts):
    """Fill the queue again and again. New streams with equal audio agree."""
    from koetaba import PoolClosed, QueueFull

    while True:
        results = await asyncio.gather(
            *(pool.stream().score(bytes(1024)) for _ in range(400)),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, PoolClosed):
                raise result
        scores = [r for r in results if not isinstance(r, QueueFull)]
        if len({round(float(score), 5) for score in scores}) != 1:
            raise AssertionError("Equal streams have different scores")
        counts["bursts"] += 1
        await asyncio.sleep(0.02)


async def play(seed, calls, counts):
    from koetaba import PoolClosed, VadPool
    from pipecat.audio.vad.vad_analyzer import VADParams

    random = np.random.default_rng([seed, 1])
    waits = {"max_wait_us": 300}, {"max_wait_us": 3000}, {"latency_budget_ms": 5}, {}
    pool = VadPool(
        max_batch_size=int(random.integers(1, 9)),
        **waits[random.integers(len(waits))],
        use_reader=bool(random.integers(2)),
        backend=("onnxruntime", "native")[seed % 2],
    )
    closes = seed % 3 == 0
    observed = [[] for _ in calls]

    async def call(index):
        for session in calls[index]:
            if pool.stats().closed:
                return  # It closed between two connections.
            analyzer = pool.analyzer(params=VADParams(**SETTINGS))
            try:
                result = await connect(analyzer, session, random, counts)
            except PoolClosed as error:
                if not closes:
                    raise
                counts["pool closed"] += 1
                observed[index].append(error.partial)
                return
            observed[index].append(result)

    background = asyncio.create_task(overload(pool, counts))
    active = asyncio.gather(*(call(i) for i in range(len(calls))))
    if closes:
        await asyncio.sleep(0.1 + random.random() / 2)
        pool.close()
    await active
    background.cancel()
    try:
        await background
    except asyncio.CancelledError:
        pass
    except PoolClosed:
        if not closes:
            raise
    if not closes:
        # Cancelled bursts can still be in the queue.
        while pool.stats().inflight:
            await asyncio.sleep(0.001)
        pool.close()
    stats = pool.stats()
    if stats.inflight or stats.queued or stats.inference_errors:
        raise AssertionError(f"Work left behind: {stats}")
    if not closes and stats.windows != stats.succeeded + stats.cancelled:
        raise AssertionError(f"Windows are missing: {stats}")
    return observed


def compare(calls, observed, expected, atol):
    """Compare each connection up to the last chunk that completed."""
    windows = 0
    for index, results in enumerate(observed):
        for number, (scores, states) in enumerate(results):
            chunks, reference = calls[index][number].chunks, expected[index][number]
            count = sum(map(len, chunks[: len(states)])) // 1024
            where = f"call {index}, connection {number}"
            if states != reference["states"][: len(states)]:
                raise AssertionError(f"{where}: different states")
            if len(scores) < count or not np.allclose(
                scores[:count], reference["scores"][:count], rtol=0, atol=atol
            ):
                raise AssertionError(f"{where}: different scores")
            windows += count
    return windows


def main():
    if sys.argv[1:2] == ["--reference"]:
        print(json.dumps(asyncio.run(reference(map(int, sys.argv[2:])))))
        return
    first = int(sys.argv[1]) if sys.argv[1:] else 1
    rounds = int(sys.argv[2]) if sys.argv[2:] else 6
    seeds = range(first, first + rounds)
    parts = [
        subprocess.Popen(
            [sys.executable, __file__, "--reference", *map(str, seeds[part::PARTS])],
            stdout=subprocess.PIPE,
        )
        for part in range(PARTS)
    ]
    counts = dict.fromkeys(
        ("hung up", "cancelled", "queue full", "chunk lost", "pool closed", "bursts"), 0
    )
    played = []
    for seed in seeds:
        calls = plan(seed)
        try:
            played.append(asyncio.run(asyncio.wait_for(play(seed, calls, counts), 60)))
        except Exception as error:
            raise AssertionError(f"seed {seed}") from error
    expected = [json.loads(part.communicate()[0]) for part in parts]
    windows = 0
    for i, seed in enumerate(seeds):
        try:
            windows += compare(
                plan(seed),
                played[i],
                expected[i % PARTS][i // PARTS],
                # The native backend rounds differently from ONNX Runtime.
                atol=(1e-5, 3e-5)[seed % 2],
            )
        except AssertionError as error:
            raise AssertionError(f"seed {seed}") from error
    print(json.dumps({"rounds": rounds, "windows compared": windows, **counts}))
    if rounds >= 6 and not all(counts.values()):
        raise AssertionError("The plan did not exercise every event")


if __name__ == "__main__":
    main()
