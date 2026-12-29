"""Check a converted Silero model through the Rust worker on this machine."""

import argparse
import asyncio
import filecmp
import json
import random
import subprocess
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "benchmarks/pipecat"), str(ROOT / "bindings/python/python")]

import compatibility
from koetaba import VadPool


async def check_widths(source, candidate):
    # Keep recurrent state across changes of batch width. Allow enough time
    # for each whole group to reach the worker, then check the actual count.
    random_pcm = random.Random(42)
    with (
        VadPool(model_path=source, max_batch_size=1) as reference,
        VadPool(model_path=candidate, max_wait_us=50_000) as pool,
    ):
        calls = [(reference.stream(), pool.stream()) for _ in range(8)]
        for width in range(1, 9):
            group = [(a, b, random_pcm.randbytes(1024)) for a, b in calls[:width]]
            expected = [await a.score(pcm) for a, _, pcm in group]
            before = pool.batches
            actual = await asyncio.gather(*(b.score(pcm) for _, b, pcm in group))
            if pool.batches != before + 1:
                raise AssertionError(f"Worker split the group of {width} windows")
            np.testing.assert_allclose(
                actual, expected, rtol=0, atol=1e-5, err_msg=f"batch width {width}"
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("candidate", type=Path)
    args = parser.parse_args()
    if filecmp.cmp(args.source, args.candidate, shallow=False):
        parser.error("The candidate is identical to the source model")
    asyncio.run(check_widths(args.source, args.candidate))
    # Keep Pipecat's Python ONNX Runtime separate from the Rust worker's library.
    baseline = json.loads(
        subprocess.check_output(
            [sys.executable, "-I", compatibility.__file__, "--reference"]
        )
    )
    asyncio.run(
        asyncio.wait_for(compatibility.check(baseline, model_path=args.candidate), 90)
    )
