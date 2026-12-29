"""Replay paced bidirectional calls from a separate process on loopback."""

import asyncio
import json
import sys
from pathlib import Path
from time import monotonic

from koetaba._benchmark.traffic import (
    INTERVAL,
    WARMUP,
    barrier,
    media,
    packets,
    replay,
)
from latency import client_report
from websockets.asyncio.client import connect

AUDIO = Path(__file__).parent / ".audio"


async def main(calls, frames, *ports):
    per_server = calls // len(ports)
    cycle = packets((AUDIO / "in.raw").read_bytes(), 160, b"\xff")
    messages = [
        [media(i, cycle[(j + 17 * i) % len(cycle)]) for j in range(frames)]
        for i in range(calls)
    ]
    sockets = await asyncio.gather(
        *(
            connect(
                f"ws://127.0.0.1:{ports[i // per_server]}/{i}",
                proxy=None,
                compression=None,
                ping_interval=None,
            )
            for i in range(calls)
        )
    )
    try:
        start = monotonic() + 0.02
        await asyncio.gather(
            *(
                replay(
                    ws, [media(i, b"\xff" * 160)] * WARMUP, start + i * INTERVAL / calls
                )
                for i, ws in enumerate(sockets)
            )
        )
        controls = sockets[::per_server]
        await asyncio.gather(*(barrier(ws, "start", "ready") for ws in controls))
        start = monotonic() + 0.005
        measurements = await asyncio.gather(
            *(
                replay(ws, messages[i], start + i * INTERVAL / calls)
                for i, ws in enumerate(sockets)
            )
        )
        await asyncio.gather(*(barrier(ws, "stop", "done") for ws in controls))
        print(json.dumps(client_report(measurements, start, INTERVAL)))
    finally:
        await asyncio.gather(*(ws.close() for ws in sockets))


if __name__ == "__main__":
    asyncio.run(main(*map(int, sys.argv[1:])))
