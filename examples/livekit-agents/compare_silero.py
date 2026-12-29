"""Compare decision events against LiveKit's optional Silero plugin locally."""

import asyncio
import hashlib
import json
import subprocess
import sys
from contextlib import aclosing
from importlib.metadata import distribution, version
from pathlib import Path

from koetaba import VadPool
from livekit import rtc
from livekit.agents.vad import VADEventType as Event
from livekit.plugins.koetaba import KoetabaVAD

FIXTURE = Path(__file__).resolve().parents[2] / "benchmarks/pipecat/.audio/out.raw"
SCORE_TOLERANCE = 1e-5


async def replay(detector, packets):
    steps, transitions, durations = [], [], []
    async with aclosing(detector.stream()) as stream:
        for packet in packets:
            stream.push_frame(packet)
        stream.end_input()
        async for event in stream:
            # Silero adds 32 ms per window while Koetaba counts windows.
            # Compare the published and raw durations to the microsecond.
            durations.append(
                [
                    event.type.name,
                    event.samples_index,
                    round(event.speech_duration, 6),
                    round(event.silence_duration, 6),
                    round(event.raw_accumulated_speech, 6),
                    round(event.raw_accumulated_silence, 6),
                ]
            )
            if event.type == Event.INFERENCE_DONE:
                if event.samples_index != (len(steps) + 1) * 512:
                    raise AssertionError("Missing or reordered inference")
                if not 0 <= event.probability <= 1:
                    raise AssertionError("Invalid speech probability")
                steps.append([event.probability, event.speaking])
            else:
                transitions.append([event.type.name, event.samples_index])
    return {"steps": steps, "transitions": transitions, "durations": durations}


def cases():
    for rate in (16000, 48000):
        # Independent RTC resamplers can produce different PCM. Generate
        # deterministic input before either detector resamples it.
        pcm = subprocess.check_output(
            [
                "ffmpeg",
                "-nostdin",
                "-loglevel",
                "error",
                "-f",
                "s16le",
                "-ar",
                "24000",
                "-ac",
                "1",
                "-i",
                FIXTURE,
                "-ar",
                str(rate),
                "-f",
                "s16le",
                "pipe:1",
            ]
        ) + bytes(2 * rate)
        size = rate // 50
        chunks = (pcm[offset : offset + size] for offset in range(0, len(pcm), size))
        yield (
            f"speech_{rate}",
            [rtc.AudioFrame(c, rate, 1, len(c) // 2) for c in chunks],
        )
        yield f"silence_{rate}", [rtc.AudioFrame.create(rate, 1, rate // 100)] * 100


def digest(packets):
    return hashlib.sha256(b"".join(bytes(p.data) for p in packets)).hexdigest()


async def reference():
    from livekit.plugins import silero

    detector = silero.VAD.load()
    return {
        name: {"pcm_sha256": digest(packets), **await replay(detector, packets)}
        for name, packets in cases()
    }


def compare(stock, candidate):
    pairs = list(zip(stock["steps"], candidate["steps"], strict=True))
    maximum = max(abs(a[0] - b[0]) for a, b in pairs)
    return {
        "max_score_difference": maximum,
        "scores_within_tolerance": maximum <= SCORE_TOLERANCE,
        "state_disagreements": sum(a[1] != b[1] for a, b in pairs),
        "transitions": candidate["transitions"],
        "same_transitions": candidate["transitions"] == stock["transitions"],
        "same_durations": candidate["durations"] == stock["durations"],
    }


async def check(stock):
    model = distribution("livekit-plugins-silero").locate_file(
        "livekit/plugins/silero/resources/silero_vad.onnx"
    )
    capi = distribution("onnxruntime").locate_file("onnxruntime/capi")
    (runtime,) = capi.glob("libonnxruntime.*")
    results = {}
    with VadPool(runtime_path=runtime, model_path=model) as pool:
        regular = KoetabaVAD(pool)
        matched = KoetabaVAD.silero_defaults(pool)
        for name, packets in cases():
            expected = stock[name]
            if expected["pcm_sha256"] != digest(packets):
                raise AssertionError(f"{name} compared different PCM")
            changes = expected["transitions"]
            if name.startswith("speech"):
                if (
                    not changes
                    or changes[0][0] != "START_OF_SPEECH"
                    or changes[-1][0] != "END_OF_SPEECH"
                ):
                    raise AssertionError(f"{name} lacks a complete reference utterance")
            elif changes:
                raise AssertionError(f"{name} triggered reference speech")
            results[name] = {
                "windows": len(expected["steps"]),
                "official_transitions": changes,
                "defaults": compare(expected, await replay(regular, packets)),
                "silero_defaults": compare(expected, await replay(matched, packets)),
            }
    return {
        "versions": {
            package: version(package)
            for package in (
                "livekit-agents",
                "livekit-plugins-silero",
                "livekit",
                "onnxruntime",
            )
        },
        "model_sha256": hashlib.sha256(model.read_bytes()).hexdigest(),
        "cases": results,
        "score_tolerance": SCORE_TOLERANCE,
        "profile_decisions_match": all(
            row["silero_defaults"]["same_transitions"]
            and not row["silero_defaults"]["state_disagreements"]
            for row in results.values()
        ),
        "profile_durations_match": all(
            row["silero_defaults"]["same_durations"] for row in results.values()
        ),
        "profile_direct_scores_match": all(
            row["silero_defaults"]["scores_within_tolerance"]
            for case, row in results.items()
            if case.endswith("_16000")
        ),
    }


if __name__ == "__main__":
    # Keep the stock Python ONNX extension and Koetaba's runtime in separate
    # processes. On macOS both can register the same Objective-C classes.
    if sys.argv[1:] == ["--reference"]:
        print(json.dumps(asyncio.run(reference())))
    else:
        output = subprocess.check_output([sys.executable, __file__, "--reference"])
        report = asyncio.run(check(json.loads(output)))
        print(json.dumps(report, indent=2))
        # Two independent RTC resamplers can produce different model inputs
        # at 48 kHz. Report both score checks, gate only the direct 16 kHz PCM.
        if not (
            report["profile_decisions_match"]
            and report["profile_durations_match"]
            and report["profile_direct_scores_match"]
        ):
            raise SystemExit(1)
