"""Keep one shared worker running, and replace it when it stops scoring.

    python supervise.py PATH [options of koetaba serve]

A service manager restarts a process that ended. This also replaces a process
that is alive but does not answer, waits longer after every failed start and
gives up after a few. Each line of its output is one event in JSON.
"""

import argparse
import asyncio
import json
import random
import signal
import sys
import time
from contextlib import suppress

from koetaba import InferenceError, PoolClosed, QueueFull, StreamClosed
from koetaba.shared import IncompatibleWorker, RemotePool

UNAVAILABLE = PoolClosed, StreamClosed, InferenceError


def report(event, **fields):
    print(json.dumps({"time": time.time(), "event": event, **fields}), flush=True)


async def probe(pool):
    """Say why the worker cannot score a window, or return None."""
    stream = pool.stream()
    try:
        await stream.score(bytes(pool.sample_rate * 64 // 1000))
    except QueueFull:
        pass  # Busy, but alive.
    except UNAVAILABLE as exc:
        return str(exc)
    finally:
        await stream.aclose()
    return None


async def stop(process, grace):
    """Let accepted windows finish, then end the process in any case."""
    with suppress(ProcessLookupError):
        process.terminate()
        try:
            async with asyncio.timeout(grace):
                await process.wait()
        except TimeoutError:
            process.kill()  # This works on a stopped process, too.
    await process.wait()


async def watch(process, pool, args):
    """Follow one worker until it has to be replaced. Return why and its life."""
    started, ready, misses = time.monotonic(), None, 0
    while True:
        with suppress(TimeoutError):
            async with asyncio.timeout(args.interval if ready else 0.05):
                code = await process.wait()
                return f"exited with status {code}", ready
        if (reason := await probe(pool)) is None:
            misses = 0
            if ready is None:
                ready = time.monotonic()
                report("ready", pid=process.pid, seconds=round(ready - started, 3))
            continue
        misses += 1
        if ready is None and time.monotonic() - started > args.warmup:
            return f"not ready after {args.warmup:g} seconds: {reason}", None
        # One lost probe can be bad luck. Two in a row are not.
        if ready is not None and misses == 2:
            return f"stopped scoring: {reason}", ready


async def supervise(args, options):
    pool = RemotePool(args.path, sample_rate=args.sample_rate, timeout=args.timeout)
    command = [sys.executable, "-m", "koetaba", "serve", args.path, *options]
    command += ["--sample-rate", str(args.sample_rate)]
    failures = 0
    while True:
        if await probe(pool) is None:
            report("refused", reason="another worker already serves this socket")
            return 1
        process = await asyncio.create_subprocess_exec(*command, stdout=sys.stderr)
        report("started", pid=process.pid)
        try:
            reason, ready = await watch(process, pool, args)
            lived = time.monotonic() - ready if ready else 0
            failures = 0 if lived >= args.steady else failures + 1
            report("lost", pid=process.pid, reason=reason, failures=failures)
        finally:
            await stop(process, args.grace)
        if failures >= args.attempts:
            report("gave up", failures=failures)
            return 1
        delay = min(args.backoff * 2 ** max(0, failures - 1), args.max_backoff)
        delay *= random.uniform(0.5, 1)
        report("waiting", seconds=round(delay, 3))
        await asyncio.sleep(delay)


async def main(args, options):
    task = asyncio.ensure_future(supervise(args, options))
    for number in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(number, task.cancel)
    try:
        return await task
    except asyncio.CancelledError:
        report("stopped")
        return 0
    except IncompatibleWorker as exc:
        # Starting the same version again cannot help.
        report("gave up", reason=str(exc))
        return 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("path")
    parser.add_argument("--sample-rate", type=int, default=16000)
    for name, seconds, text in (
        ("interval", 1, "between two probes"),
        ("timeout", 1, "for one probe"),
        ("warmup", 30, "until a new worker must score its first window"),
        ("grace", 5, "for accepted windows after SIGTERM"),
        ("steady", 60, "after which a worker counts as recovered"),
        ("backoff", 0.5, "before the second start, doubled for each failure"),
        ("max-backoff", 10, "at most between two starts"),
    ):
        parser.add_argument(
            f"--{name}", type=float, default=seconds, help=f"seconds {text}"
        )
    parser.add_argument("--attempts", type=int, default=5, help="failures in a row")
    sys.exit(asyncio.run(main(*parser.parse_known_args())))
