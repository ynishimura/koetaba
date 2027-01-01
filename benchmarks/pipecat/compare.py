"""Interleave stock Pipecat with Rust workers. Each runtime has its own process."""

import argparse
import asyncio
import gc
import json
import sys
from pathlib import Path

from koetaba._benchmark.server import Trace
from measure import trial
from traffic import WARMUP


async def stock(n, frames, burst_us, *, direct_vad=False, turn_tracking=True):
    from pipecat.audio.vad.silero import SileroVADAnalyzer

    class StockTrace(Trace, SileroVADAnalyzer):
        pass

    return await trial(
        n, True, frames, factory=StockTrace, burst_us=burst_us,
        direct_vad=direct_vad, turn_tracking=turn_tracking,
    )


async def native(
    n, frames, burst_us, limit, wait, use_reader=True, budget_ms=None,
    backend="onnxruntime", *, offset=0, port_pipe=None,
):
    from koetaba import SharedVADAnalyzer, VadPool

    class SharedTrace(Trace, SharedVADAnalyzer):
        pass

    with VadPool(
        max_batch_size=limit, max_wait_us=wait, latency_budget_ms=budget_ms,
        use_reader=use_reader, backend=backend,
    ) as pool:

        def factory():
            return SharedTrace(pool)

        # Record the batch counter at the same barrier as the per-call traces.
        before = 0

        def snapshot():
            nonlocal before
            before = pool.batches

        record = await trial(
            n,
            True,
            frames,
            factory=factory,
            on_start=snapshot,
            burst_us=burst_us,
            offset=offset,
            port_pipe=port_pipe,
        )
        record["delivery"] = "reader" if pool._reader is not None else "callback"
        if pool.windows != n * (WARMUP * 20 // 32) + record["windows"]:
            raise ValueError("Unexpected number of native completions")
        record["batches"] = pool.batches - before
        return record


async def run(args):
    variants = {
        "stock": None,
        "single": (1, 0),
        "ready": (8, 0),
        "wait1": (8, 1000),
        "wait3": (8, 3000),
        "budget5": (8, 0, True, 5),
        "budget10": (8, 0, True, 10),
        "callback": (8, 1000, False),
        "native": (8, 0, True, None, "native"),
        "native-wait1": (8, 1000, True, None, "native"),
    }
    with args.out.open("x") as out:
        for rep in range(args.rounds):
            for n in args.calls if rep % 2 == 0 else reversed(args.calls):
                names = list(args.modes)
                i = rep % len(names)
                for name in names[i:] + names[:i]:
                    gc.collect()
                    if name == "stock":
                        proc = await asyncio.create_subprocess_exec(
                            sys.executable,
                            __file__,
                            "--stock",
                            str(n),
                            str(args.frames),
                            str(args.burst_us),
                            args.loop,
                            stdout=asyncio.subprocess.PIPE,
                        )
                        data, _ = await proc.communicate()
                        if proc.returncode:
                            raise RuntimeError("Pipecat reference failed")
                        record = json.loads(data)
                    elif name == "split2":
                        from split import split_trial

                        record = await split_trial(
                            n, args.frames, args.burst_us, args.loop
                        )
                    else:
                        record = await native(
                            n, args.frames, args.burst_us, *variants[name]
                        )
                    record.update(
                        mode=name, pair=rep + 1, burst_us=args.burst_us, loop=args.loop
                    )
                    print(json.dumps(record), file=out, flush=True)
                    print(
                        n,
                        name,
                        record["cpu_ns"] / 1e9,
                        record["round_trip_p99_ms"],
                        record.get("batches"),
                        record["states_sha256"][:10],
                        flush=True,
                    )


def run_server(loop, coro):
    if loop == "uvloop":
        import uvloop

        return uvloop.run(coro)
    return asyncio.run(coro)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--stock"]:
        print(json.dumps(run_server(sys.argv[5], stock(*map(int, sys.argv[2:5])))))
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--rounds", type=int, default=4)
        parser.add_argument("--calls", type=int, nargs="+", default=[32, 64])
        parser.add_argument(
            "--modes", nargs="+", default=["stock", "single", "ready", "wait1"]
        )
        parser.add_argument("--frames", type=int, default=240)
        parser.add_argument("--out", type=Path, required=True)
        parser.add_argument("--loop", choices=["asyncio", "uvloop"], default="asyncio")
        parser.add_argument(
            "--burst-us",
            type=int,
            default=0,
            help="Extra CPU per server frame for frames 100 through 199 of each call",
        )
        args = parser.parse_args()
        if args.burst_us < 0 or (args.burst_us and args.frames < 200):
            parser.error("A positive burst needs at least 200 frames")
        run_server(args.loop, run(args))
