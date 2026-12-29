"""Score generated audio in the shared worker and print the scores.

Pass --local MODEL to score the same audio with a model of one's own instead.
"""

import asyncio
import json
import random
import sys

from koetaba import VadPool
from koetaba.shared import RemotePool


async def score(pool, seed, windows=60):
    noise = random.Random(seed)
    stream = pool.stream()
    scores = []
    for i in range(windows):
        loud = noise.randbytes(1024) if i // 15 % 2 else bytes(1024)
        scores.append(await stream.score(loud))
        await asyncio.sleep(0.005)
    return scores


async def main(seed, model=None):
    if model:
        with VadPool(model_path=model) as pool:
            return await score(pool, seed)
    return await score(RemotePool("/run/koetaba/vad.sock"), seed)


if __name__ == "__main__":
    seed, *local = sys.argv[1:]
    print(json.dumps(asyncio.run(main(int(seed), *local[1:]))))
