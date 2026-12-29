"""Server CPU attribution for multiple concurrent Pipecat calls."""

import argparse
import asyncio
import gc
import json
import os
import sys
import time
from pathlib import Path

os.environ.setdefault("LOGURU_LEVEL", "WARNING")

from koetaba._benchmark.server import Call
from latency import tail_breakdown
from traffic import AUDIO, INTERVAL, WARMUP, packets
from websockets.asyncio.server import serve


async def drive(n, frames, ports):
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        str(Path(__file__).with_name("traffic.py")),
        str(n),
        str(frames),
        *map(str, ports),
        stdout=asyncio.subprocess.PIPE,
    )
    try:
        data, _ = await asyncio.wait_for(
            proc.communicate(), timeout=45 + frames * INTERVAL * 4
        )
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    if proc.returncode:
        raise RuntimeError("Traffic generator failed")
    return json.loads(data)


async def trial(
    n,
    enabled,
    frames,
    *,
    factory=None,
    direct_vad=False,
    turn_tracking=True,
    on_start=None,
    burst_us=0,
    offset=0,
    port_pipe=None,
):
    stopped = asyncio.Event()
    burst_start = []
    burst_end = []
    instrumented = factory is None
    if instrumented:
        from meter import MeteredSilero

        factory = MeteredSilero
    calls = [
        Call(
            offset + i,
            factory() if enabled else None,
            direct_vad=direct_vad,
            turn_tracking=turn_tracking,
        )
        for i in range(n)
    ]
    meters = [c.meter for c in calls if c.meter]
    outgoing = packets((AUDIO / "out.raw").read_bytes(), 960, bytes(1))
    report = {"calls": n, "vad": enabled, "frames_per_call": frames}
    await asyncio.gather(*(c.setup() for c in calls))

    async def handler(ws):
        call = calls[int(ws.request.path[1:]) - offset]
        async for msg in ws:
            if msg == "start":
                if any(c.count != WARMUP for c in calls):
                    raise ValueError("Incomplete warmup")
                for m in meters:
                    m.reset_counters()
                if on_start is not None:
                    on_start()
                start = time.monotonic_ns()
                cpu = time.process_time_ns()
                await ws.send("ready")
            elif msg == "stop":
                report["cpu_ns"] = time.process_time_ns() - cpu
                report["elapsed_ns"] = time.monotonic_ns() - start
                if port_pipe is not None:
                    report["started_ns"] = start
                await ws.send("done")
                stopped.set()
                # Long runs can spend seconds sorting a million timestamps
                # in the client. Retire the pipelines before idle timers fire.
                await asyncio.gather(*(c.close() for c in calls))
            else:
                if burst_us and call.count == WARMUP + 100:
                    burst_start.append((time.monotonic_ns(), time.thread_time_ns()))
                await ws.send(await call.handle(msg, outgoing, burst_us))
                if burst_us and call.count == WARMUP + 200:
                    burst_end.append((time.monotonic_ns(), time.thread_time_ns()))

    try:
        async with serve(
            handler, "127.0.0.1", 0, compression=None, ping_interval=None
        ) as server:
            port = server.sockets[0].getsockname()[1]
            if port_pipe is None:
                report.update(await drive(n, frames, [port]))
            else:
                port_pipe.send(port)
                await stopped.wait()
        if any(c.count != frames + WARMUP for c in calls):
            raise RuntimeError("Incomplete replay")
        if burst_us:
            start, cpu = min(burst_start)
            stop, end_cpu = max(burst_end)
            report["burst_threads"] = [
                {"elapsed_ns": stop - start, "cpu_ns": end_cpu - cpu}
            ]
        if enabled and any(m.windows == 0 for m in meters):
            raise RuntimeError("No model windows")
        report["windows"] = sum(m.windows for m in meters)
        if instrumented:
            for key in ("vad_ns", "score_ns", "speaking"):
                report[key] = sum(getattr(m, key) for m in meters)
        else:
            import hashlib

            if any(len(m.states) != frames for m in meters):
                raise RuntimeError("Missing state decisions")
            states = b"".join(m.states for m in meters)
            if port_pipe is not None:
                report.update(
                    states=states,
                    arrival=[c.arrival for c in calls],
                    finished=[c.finished for c in calls],
                    delays=[c.delays for c in calls],
                )
                return report
            report["states_sha256"] = hashlib.sha256(states).hexdigest()
        report["slowest_1pct"] = tail_breakdown(
            report.pop("tail"),
            [c.arrival for c in calls],
            [c.finished for c in calls],
            [c.delays for c in calls],
        )
        delays = sorted(delay for c in calls for delay in c.delays)
        report["pipeline_p99_ms"] = round(
            delays[(99 * len(delays) - 1) // 100] / 1e6, 3
        )
        return report
    finally:
        await asyncio.gather(*(c.close() for c in calls))


async def main(args):
    with args.out.open("x") as output:
        for rep in range(args.pairs):
            for n in args.calls if rep % 2 == 0 else reversed(args.calls):
                for enabled in [True, False] if rep % 2 == 0 else [False, True]:
                    gc.collect()
                    async with asyncio.timeout(120 + args.frames * INTERVAL * 4):
                        record = await trial(n, enabled, args.frames)
                    record["pair"] = rep + 1
                    print(json.dumps(record), file=output, flush=True)
                    print(record, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--calls", type=int, nargs="+", default=[1, 8, 32, 64])
    parser.add_argument("--pairs", type=int, default=4)
    parser.add_argument("--frames", type=int, default=240)
    parser.add_argument("--out", type=Path, required=True)
    asyncio.run(main(parser.parse_args()))
