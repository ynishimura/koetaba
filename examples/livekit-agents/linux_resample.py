"""Compare independent RTC resampling with identical post-resample PCM."""

import argparse
import asyncio
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from compare_silero import compare, digest, replay
from koetaba import VadPool
from koetaba.shared import serve
from livekit import rtc
from livekit.plugins.koetaba import KoetabaVAD

sys.path.insert(0, str(Path(__file__).parent / "src/livekit/plugins/koetaba/_replay"))
from jobs import MODEL, track


async def check(plan, slot, pool, path):
    # Retain one set of 16 kHz windows in memory only. Feed those exact
    # samples to the remote detector, bypassing its own RTC resampler.
    pcm = track(plan, slot)
    packets = [
        rtc.AudioFrame(pcm[i : i + 960], 48000, 1, 480) for i in range(0, len(pcm), 960)
    ]
    windows = []

    class Capture:
        def stream(self):
            self.local = pool.stream()
            return self

        async def score(self, data):
            windows.append(rtc.AudioFrame(data, 16000, 1, 512))
            return await self.local.score(data)

    local = await replay(KoetabaVAD.silero_defaults(Capture()), packets)
    shared = KoetabaVAD.shared(path, on_error=None)
    independent = compare(local, await replay(shared, packets))
    matched = compare(local, await replay(shared, windows))
    if (
        len(windows) != 170
        or matched["max_score_difference"] > 1e-6
        or matched["state_disagreements"]
        or not matched["same_transitions"]
        or not matched["same_durations"]
    ):
        raise AssertionError(f"Identical model input diverged: {matched}")
    return {
        "input": digest(packets),
        "model_input": digest(windows),
        "windows": len(windows),
        "separate_resamplers": independent,
        "same_pcm": matched,
    }


async def main(data):
    plan = argparse.Namespace(data=data, rate=48000, warm=8, loops=1)
    with TemporaryDirectory(dir="/tmp") as folder, VadPool(model_path=MODEL) as pool:
        path = Path(folder) / "worker.sock"
        async with serve(path, pool):
            return [await check(plan, i, pool, path) for i in range(2)]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=Path("/data"))
    print(json.dumps(asyncio.run(main(parser.parse_args().data)), indent=2))
