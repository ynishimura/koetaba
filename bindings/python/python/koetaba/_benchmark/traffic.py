"""Replay paced bidirectional calls from a process of its own on loopback."""

import asyncio
import base64
import hashlib
import json
from time import monotonic

from websockets.asyncio.client import connect

INTERVAL = 0.020
WARMUP = 40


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


async def run(ports, calls, frames):
    """Send the same audio as every other trial with this many calls and frames."""
    from .audio import mulaw, speech
    from .summary import percentile

    cycle = packets(mulaw(speech()), 160, b"\xff")
    messages = [
        [media(i, cycle[(j + 17 * i) % len(cycle)]) for j in range(frames)]
        for i in range(calls)
    ]
    digest = hashlib.sha256()
    for call in messages:
        for message in call:
            digest.update(message.encode())
    sockets = await asyncio.gather(
        *(
            connect(
                f"ws://127.0.0.1:{ports[i % len(ports)]}/{i}",
                proxy=None,
                compression=None,
                ping_interval=None,
            )
            for i in range(calls)
        )
    )

    async def play(messages):
        start = monotonic() + 0.02
        return await asyncio.gather(
            *(
                replay(ws, messages[i], start + i * INTERVAL / calls)
                for i, ws in enumerate(sockets)
            )
        )

    async def all_servers(command, expected):
        controls = sockets[: len(ports)]
        await asyncio.gather(*(barrier(ws, command, expected) for ws in controls))

    try:
        await play([[media(i, b"\xff" * 160)] * WARMUP for i in range(calls)])
        await all_servers("start", "ready")
        measured = await play(messages)
        await all_servers("stop", "done")
    finally:
        await asyncio.gather(*(ws.close() for ws in sockets))
    lags = sorted(x for lags, _ in measured for x in lags)
    replies = sorted(x for _, times in measured for x in times)
    return {
        "input_sha256": digest.hexdigest(),
        "replies": len(replies),
        "send_lag_p99_ms": percentile(lags, 99),
        "reply_p50_ms": percentile(replies, 50),
        "reply_p95_ms": percentile(replies, 95),
        "reply_p99_ms": percentile(replies, 99),
        "reply_max_ms": round(replies[-1], 3),
        "replies_over_20ms": sum(x > 20 for x in replies),
    }
