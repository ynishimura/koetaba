"""Compare installed versions of Koetaba in turn, with the same server and calls."""

import argparse
import asyncio
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

SERVER = (
    Path(__file__).resolve().parents[2] / "bindings/python/python/koetaba/_benchmark"
)


async def trial(calls, frames, wait):
    import measure
    from koetaba import SharedVADAnalyzer, VadPool
    from koetaba._benchmark.server import Trace

    class SharedTrace(Trace, SharedVADAnalyzer):
        pass

    with VadPool(max_wait_us=wait) as pool:
        before = 0

        def snapshot():
            nonlocal before
            before = pool.batches

        record = await measure.trial(
            calls, True, frames, factory=lambda: SharedTrace(pool), on_start=snapshot
        )
        return record | {"batches": pool.batches - before}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "folders", nargs="+", help="each made by uv pip install --target"
    )
    parser.add_argument("--calls", type=int, nargs="+", default=[8, 32])
    parser.add_argument("--frames", type=int, default=500)
    parser.add_argument("--rounds", type=int, default=6)
    parser.add_argument("--wait", type=int, default=0, help="microseconds")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    # Version 0.1.0 has no benchmark server. Give every version the same one.
    for folder in args.folders:
        target = Path(folder, "koetaba/_benchmark")
        target.mkdir(exist_ok=True)
        for name in ("audio.py", "server.py", "traffic.py"):
            shutil.copy(SERVER / name, target)
    with args.out.open("x") as out:
        for number in range(args.rounds):
            for calls in args.calls:
                for folder in args.folders[:: -1 if number % 2 else 1]:
                    done = subprocess.run(
                        [sys.executable, __file__, "--trial",
                         *map(str, (calls, args.frames, args.wait))],
                        env=os.environ | {"PYTHONPATH": folder},
                        stdout=subprocess.PIPE, check=True,
                    )  # fmt: skip
                    row = json.loads(done.stdout)
                    row |= {"mode": Path(folder).name, "pair": number + 1}
                    print(json.dumps(row), file=out, flush=True)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--trial"]:
        print(json.dumps(asyncio.run(trial(*map(int, sys.argv[2:])))))
    else:
        main()
