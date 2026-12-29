"""Replay paced bidirectional calls from a separate process on loopback."""

import asyncio
import base64
import json
import sys
from pathlib import Path
from time import monotonic

from latency import client_report
from websockets.asyncio.client import connect

INTERVAL = 0.020
WARMUP = 40
AUDIO = Path(__file__).parent / ".audio"


def packets(raw, size, pad):
    # Leave silence on both sides of an utterance, then repeat the cycle.
    silence = pad * size
    parts = [raw[i : i + size].ljust(size, pad) for i in range(0, len(raw), size)]
    return [silence] * 25 + parts + [silence] * 25


def media(stream, chunk):
    return json.dumps(
        {
            "event": "media",
            "streamSid": str(stream),
            "media": {"payload": base64.b64encode(chunk).decode("ascii")},
        }
    )


async def replay(ws, messages, start):
    # Don't wait for a response before sending the next frame. Under overload
    # frames queue up, and we account for the time it takes to drain them.
    send_lag = []
    completion = []

    async def send():
        for i, data in enumerate(messages):
            due = start + i * INTERVAL
            await asyncio.sleep(max(0, due - monotonic()))
            send_lag.append((monotonic() - due) * 1000)
            await ws.send(data)

    async def receive():
        for i in range(len(messages)):
            reply = await ws.recv()
            completion.append((monotonic() - (start + i * INTERVAL)) * 1000)
            if not json.loads(reply)["media"]["payload"]:
                raise ValueError("Empty reply")

    await asyncio.gather(send(), receive())
    return send_lag, completion


async def barrier(ws, command, expected):
    await ws.send(command)
    if await ws.recv() != expected:
        raise RuntimeError(f"{command} barrier failed")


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
