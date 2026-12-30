"""Check that clients that misbehave do not hold up the others.

One process runs the shared worker, one runs healthy calls at the pace of live
audio, and one misbehaves until it is killed. The limits below are fixed before
a run. These are fault tests. They say nothing about capacity.

Set ORT_LIBRARY and SILERO_MODEL when Pipecat and onnxruntime are missing.
"""

import argparse
import asyncio
import json
import os
import random
import subprocess
import sys
import threading
import time
from pathlib import Path
from tempfile import TemporaryDirectory

from koetaba import QueueFull, StreamClosed, VadPool, shared
from koetaba.shared import RemotePool, serve

OTHERS = 16  # places in the worker besides those of the healthy calls
STALL_SECONDS = 0.5  # after which the worker drops a client
EFFECT_SECONDS = 60  # for a fault to show before the healthy calls start
SETTLE_SECONDS = 3  # to forget the clients that are gone
GROWTH_MIB = 16  # of the worker's memory between the first cycle and the last
WINDOW = 0.032
HELLO = shared._HELLO.pack(shared._MAGIC, shared._VERSION, 16000, 512)


async def healthy(path, healthy_calls, windows):
    """Score live audio. Measure from when each window is due."""
    pool = RemotePool(path, timeout=30)
    streams = [pool.stream() for _ in range(healthy_calls)]
    for stream in streams:
        await stream.score(bytes(1024))
    print("ready", flush=True)
    await asyncio.to_thread(sys.stdin.readline)
    start = time.monotonic() + 0.05

    async def call(i, stream):
        noise = random.Random(i)
        waits, last, gap = [], start, 0
        for n in range(windows):
            due = start + (n + i / healthy_calls) * WINDOW
            await asyncio.sleep(max(0, due - time.monotonic()))
            try:
                await stream.score(noise.randbytes(1024))
            except (QueueFull, StreamClosed):
                continue
            now = time.monotonic()
            waits.append((now - due) * 1000)
            gap, last = max(gap, (now - last) * 1000), now
        await stream.aclose()
        return {"waits": waits, "gap": gap}

    calls = await asyncio.gather(*(call(*pair) for pair in enumerate(streams)))
    print(json.dumps(calls), flush=True)


def request(sequence):
    flags = shared._FRESH if sequence == 0 else 0
    return shared._REQUEST.pack(sequence, flags, 1024) + bytes(1024)


async def flood(reader, writer):
    """Send windows as fast as the worker takes them."""

    async def send():
        sequence = 0
        while True:
            writer.write(request(sequence))
            await writer.drain()
            sequence += 1

    sender = asyncio.create_task(send())
    try:
        while await reader.read(65536):
            pass
    finally:
        sender.cancel()


async def never_read(reader, writer):
    """Send windows and leave every score in the socket."""
    writer.transport.pause_reading()
    sequence = 0
    while not writer.transport.is_closing():
        writer.write(request(sequence))
        await writer.drain()
        sequence += 1


async def stop_halfway(reader, writer):
    """Start a window and never finish it."""
    writer.write(request(0)[:500])
    await reader.read()


async def reconnect(reader, writer):
    """Leave after one window, with another one on the way."""
    writer.write(request(0) + request(1))
    await reader.readexactly(shared._WELCOME.size + shared._REPLY.size)


FAULTS = {f.__name__: f for f in (flood, never_read, stop_halfway, reconnect)}


def follow_parent():
    os.read(0, 1)  # The parent writes nothing here, but the pipe closes with it.
    os._exit(1)


async def misbehave(path, fault, connections):
    threading.Thread(target=follow_parent, daemon=True).start()

    async def client():
        while True:
            try:
                reader, writer = await asyncio.open_unix_connection(path)
            except OSError:
                await asyncio.sleep(0.001)
                continue
            try:
                writer.write(HELLO)
                await FAULTS[fault](reader, writer)
            except (OSError, asyncio.IncompleteReadError):
                pass
            finally:
                writer.transport.abort()

    async with asyncio.TaskGroup() as group:
        for _ in range(connections):
            group.create_task(client())


def spawn(path, *arguments):
    return asyncio.create_subprocess_exec(
        sys.executable, __file__, "--child", path, *map(str, arguments),
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, limit=2**26,
    )  # fmt: skip


async def settle(worker, descriptors):
    """Wait until nothing of the clients is left, or say what remains."""
    deadline = time.monotonic() + SETTLE_SECONDS
    while True:
        stats = worker.stats()
        pool = stats.pool
        ended = pool.succeeded + pool.inference_errors + pool.cancelled
        left = {
            "clients": stats.clients,
            "streams": pool.active_streams,
            "waiting windows": pool.queued + pool.inflight,
            "windows without an outcome": pool.accepted - ended,
            "open files": len(os.listdir("/dev/fd")) - descriptors,
        }
        left = {name: count for name, count in left.items() if count}
        if not left or time.monotonic() > deadline:
            return left
        await asyncio.sleep(0.01)


def happened(fault, connections, before, now):
    if connections > OTHERS and now.refused == before.refused:
        return False
    if fault in ("never_read", "stop_halfway"):
        return now.stalled > before.stalled
    # The healthy calls have not started yet.
    return now.pool.succeeded > before.pool.succeeded


def memory_mib():
    command = ["ps", "-o", "rss=", "-p", str(os.getpid())]
    return round(int(subprocess.check_output(command)) / 1024, 1)


async def trial(worker, path, healthy_calls, fault, connections, windows, descriptors):
    calls = await spawn(path, "healthy", healthy_calls, windows)
    noise = None
    try:
        await calls.stdout.readline()
        before = worker.stats()
        if fault:
            noise = await spawn(path, fault, connections)
            # A fault that does not happen proves nothing.
            async with asyncio.timeout(EFFECT_SECONDS):
                while not happened(fault, connections, before, worker.stats()):
                    await asyncio.sleep(0.01)
        during = worker.stats()
        output, _ = await calls.communicate(b"go\n")
        after = worker.stats()
    finally:
        for process in (calls, noise):
            if process and process.returncode is None:
                process.kill()
                await process.communicate()
    left = await settle(worker, descriptors)
    results = json.loads(output)
    waits = sorted(wait for call in results for wait in call["waits"])
    done = sum(len(call["waits"]) for call in results)
    return {
        "fault": fault or "none",
        "connections": connections if fault else 0,
        "calls": healthy_calls,
        "healthy": done,
        "expected": healthy_calls * windows,
        "least": min(len(call["waits"]) for call in results),
        "p50_ms": round(waits[len(waits) // 2], 2),
        "p99_ms": round(waits[-(-99 * len(waits) // 100) - 1], 2),
        "gap_ms": round(max(call["gap"] for call in results), 2),
        "others": after.pool.succeeded - during.pool.succeeded - done,
        "refused": after.refused - before.refused,
        "stalled": after.stalled - before.stalled,
        "left": left,
        "rss_mib": memory_mib(),
    }


def problems(row, budget_ms):
    if row["healthy"] != row["expected"]:
        yield f"{row['expected'] - row['healthy']} healthy windows got no score"
    if row["gap_ms"] > budget_ms:
        yield f"a healthy call waited {row['gap_ms']} ms for its next score"
    if row["left"]:
        yield f"left behind {row['left']}"


async def main(args):
    # Its uploads open files at a random moment.
    os.environ.setdefault("ORT_DISABLE_TELEMETRY", "1")
    windows = round(args.seconds / WINDOW)
    failed = False
    limit = args.calls + OTHERS
    cases = [(None, 0)]
    # Fill the free places first, then ask for more than there are.
    cases += [(fault, OTHERS) for fault in FAULTS]
    cases += [(fault, 2 * limit) for fault in FAULTS]
    cases.append((None, 0))
    with TemporaryDirectory(dir="/tmp") as folder:
        path = Path(folder) / "vad.sock"
        assets = {
            "runtime_path": os.environ.get("ORT_LIBRARY"),
            "model_path": os.environ.get("SILERO_MODEL"),
        }
        with VadPool(**assets) as pool:
            limits = {"max_clients": limit, "timeout": STALL_SECONDS}
            async with serve(path, pool, **limits) as worker:
                descriptors = len(os.listdir("/dev/fd"))
                memory = []
                for cycle in range(args.cycles):
                    for fault, connections in cases:
                        row = await trial(
                            worker,
                            path,
                            args.calls,
                            fault,
                            connections,
                            windows,
                            descriptors,
                        )
                        row["cycle"] = cycle + 1
                        row["problems"] = list(problems(row, args.budget_ms))
                        failed |= bool(row["problems"])
                        print(json.dumps(row), flush=True)
                    memory.append(row["rss_mib"])
                if memory[-1] - memory[0] > GROWTH_MIB:
                    print(f"The worker grew from {memory[0]} to {memory[-1]} MiB")
                    failed = True
    return int(failed)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--child"]:
        _, _, path, role, *numbers = sys.argv
        numbers = list(map(int, numbers))
        if role == "healthy":
            asyncio.run(healthy(path, *numbers))
        else:
            asyncio.run(misbehave(path, role, *numbers))
        sys.exit()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--calls", type=int, default=8, help="that must not notice")
    parser.add_argument("--seconds", type=float, default=2, help="of healthy audio")
    parser.add_argument("--cycles", type=int, default=1, help="repeats of every fault")
    parser.add_argument(
        "--budget-ms",
        type=float,
        default=1000,
        help="longest time between two scores of a healthy call",
    )
    sys.exit(asyncio.run(main(parser.parse_args())))
