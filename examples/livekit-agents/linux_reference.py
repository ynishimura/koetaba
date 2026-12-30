"""Check timed matrix scores against isolated original-model streams off the clock."""

import argparse
import asyncio
import hashlib
import json
import sys
from pathlib import Path

from compare_silero import replay
from koetaba import VadPool
from livekit import rtc
from livekit.plugins.koetaba import KoetabaVAD

sys.path.insert(0, str(Path(__file__).parent / "src/livekit/plugins/koetaba/_replay"))
from jobs import MODEL, digest, track
from series import summarize


async def reference(pool, pcm, warm):
    # Bypass the job's 10 ms input framing. Score one full window at a time.
    frames = (
        rtc.AudioFrame(pcm[i : i + 1024], 16000, 1, 512)
        for i in range(0, len(pcm), 1024)
    )
    events = await replay(KoetabaVAD.silero_defaults(pool, policy="builtin"), frames)
    durations = hashlib.sha256()
    for fields in events["durations"]:
        durations.update(str(tuple(fields)).encode())
    steps = events["steps"][warm:]
    return {
        "scores": [p for p, _ in steps],
        "flags": "".join("1" if speaking else "0" for _, speaking in steps),
        "transitions": events["transitions"],
        "durations": durations.hexdigest(),
    }


async def verify(folder, data):
    summary = summarize(folder)
    plan = summary["plan"]
    source = digest(MODEL.read_bytes())
    if (
        not plan.get("matrix_sha256")
        or plan["rate"] != 16000
        or summary["environment"]["model"] != source
    ):
        raise ValueError("Expected a matching 16 kHz matrix series")
    cache = {}
    arm = "N" if plan.get("native_sha256") else "X"
    checked = 0
    error = 0
    with VadPool(model_path=MODEL, max_batch_size=1) as pool:
        for group in summary["rounds"]:
            raw = (
                folder / f"{group['calls']}-{group['round']}-{arm}.json"
            ).read_bytes()
            if digest(raw) != group["rows"][arm]["sha256"]:
                raise ValueError("Trial changed after validation")
            for slot, job in enumerate(json.loads(raw)["jobs"]):
                pcm = track(argparse.Namespace(data=data, **plan), slot)
                key = digest(pcm)
                if key != job["input"]:
                    raise ValueError("Input differs from the measured track")
                if key not in cache:
                    cache[key] = await reference(pool, pcm, plan["warm"] * 5)
                expected = cache[key]
                if any(
                    job[k] != expected[k] for k in ("flags", "transitions", "durations")
                ):
                    raise ValueError(f"Different decisions for slot {slot}")
                for a, b in zip(job["scores"], expected["scores"], strict=True):
                    error = max(error, abs(a - b))
                    checked += 1
    if error > 1e-6 or not checked:
        raise ValueError(f"Invalid comparison: {checked} scores, max error {error}")
    return {
        "source_sha256": source,
        "matrix_sha256": plan["matrix_sha256"],
        "tracks": len(cache),
        "windows_checked": checked,
        "max_score_delta": error,
        "decisions_match": True,
        "preload": "0" if plan.get("deployment") else plan["preload"],
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--data", type=Path, default=Path("/data"))
    args = parser.parse_args()
    print(json.dumps(asyncio.run(verify(args.folder, args.data)), indent=2))
