"""Differential Silero checks. The reference runs in an isolated interpreter."""

import asyncio
import itertools
import json
import os
import subprocess
import sys
from pathlib import Path

os.environ.setdefault("LOGURU_LEVEL", "WARNING")
import numpy as np


def chunks(i, rate=16000):
    # Identical PCM in both processes. Interleave different offsets, levels,
    # silence, odd byte splits and chunks spanning several model windows.
    raw = np.fromfile(Path(__file__).parent / ".audio" / "out.raw", dtype="<i2")
    speech = raw[np.arange(len(raw) * rate // 24000) * 24000 // rate]
    utterance = (
        (speech.astype(np.float32) * (0 if i == 0 else 1 / (1 + i % 4)))
        .astype("<i2")
        .tobytes()
    )
    second = rate * 2
    silence = bytes(3 * second)
    data = silence[: second // 20 * i] + utterance + silence
    data += utterance[: second // 2] + silence[: second * 3 // 4]
    sizes = [(640,), (1024,), (1, 237, 640, 80, 1023), (1920, 128, 3200, 640)][i % 4]
    start = 0
    for n in itertools.cycle(sizes):
        if start == len(data):
            break
        end = min(len(data), start + n)
        yield data[start:end]
        start = end


async def stream(analyzer, packets, rate=16000):
    analyzer.set_sample_rate(rate)
    scores = []
    resets = []
    states = []
    original = analyzer.voice_confidence

    def observe(buffer):
        result = original(buffer)
        scores.append(float(np.asarray(result).item()))
        if analyzer._windows_since_reset == 0:
            resets.append(len(scores))
        return result

    analyzer.voice_confidence = observe
    try:
        for audio in packets:
            states.append((await analyzer.analyze_audio(audio)).value)
        return {"scores": scores, "states": states, "resets": resets}
    finally:
        await analyzer.cleanup()


async def reference(rate):
    from pipecat.audio.vad.silero import SileroVADAnalyzer

    return [await stream(SileroVADAnalyzer(), chunks(i, rate), rate) for i in range(10)]


async def check(baseline, *, model_path=None, rate=16000):
    from koetaba import VadPool

    waits = {}, {"max_wait_us": 1000}, {"latency_budget_ms": 10}
    for backend, wait in itertools.product(("onnxruntime", "native"), waits):
        if backend == "native" and model_path is not None:
            continue  # It reads only the original model.
        with VadPool(
            **wait, model_path=model_path, sample_rate=rate, backend=backend
        ) as pool:
            # A fresh analyzer in the second group can reuse an application ID.
            observed = await asyncio.gather(
                *(stream(pool.analyzer(), chunks(i, rate), rate) for i in range(10))
            )
            reopened = await stream(pool.analyzer(), chunks(1, rate), rate)
            observed.append(reopened)
            max_error = 0.0
            for i, (actual, expected) in enumerate(
                zip(observed, [*baseline, baseline[1]], strict=True)
            ):
                if (
                    actual["states"] != expected["states"]
                    or actual["resets"] != expected["resets"]
                ):
                    raise AssertionError(f"stream {i}: state or reset mismatch")
                # Each engine is within 1e-5 of the exact result. Two can add up.
                atol = 3e-5 if backend == "native" else 1e-5
                np.testing.assert_allclose(
                    actual["scores"], expected["scores"], rtol=0, atol=atol
                )
                max_error = max(
                    max_error,
                    max(
                        abs(x - y)
                        for x, y in zip(
                            actual["scores"], expected["scores"], strict=True
                        )
                    ),
                )
            if (
                not any(c["resets"] for c in observed)
                or len({s for c in observed for s in c["states"]}) < 4
            ):
                raise AssertionError("Fixture must exercise silence, speech and resets")
            if "max_wait_us" in wait and pool.batches >= pool.windows:
                raise AssertionError("No batching exercised")
            print(
                json.dumps(
                    {
                        "sample_rate": rate,
                        "backend": backend,
                        "options": wait,
                        "windows": pool.windows,
                        "batches": pool.batches,
                        "max_score_error": max_error,
                        "decisions": sum(len(c["states"]) for c in observed),
                        "resets": sum(len(c["resets"]) for c in observed),
                    }
                )
            )


if __name__ == "__main__":
    if sys.argv[1:2] == ["--reference"]:
        rate = int(sys.argv[2]) if sys.argv[2:] else 16000
        print(json.dumps(asyncio.run(reference(rate))))
    else:
        for rate in (16000, 8000):
            command = [sys.executable, __file__, "--reference", str(rate)]
            baseline = json.loads(subprocess.check_output(command))
            asyncio.run(asyncio.wait_for(check(baseline, rate=rate), 90))
