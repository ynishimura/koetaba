"""Screen the VAD path on identical 50 ms packets, without pacing or WebRTC.

Keep one process per call across rounds. The timed section starts after
every job has warmed up its stream and ends before hashing or teardown.
Use linux_rooms.py to check the same workers under real-time load.
"""

import argparse
import asyncio
import hashlib
import json
import multiprocessing as mp
import os
from contextlib import AsyncExitStack, aclosing
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic_ns, process_time_ns

from linux_rooms import identity, timing, worker_socket

# 16 warm-up packets, then 416 measured. Every 16 give 25 windows in
# 7 single and 9 paired requests. No incomplete packets at the boundary.
WARM, PACKETS = 16, 416
WINDOWS, PAIRS = PACKETS // 16 * 25, PACKETS // 16 * 9


def thread_count(arm, worker_threads):
    return worker_threads if arm == "M" else int(arm == "T")


def orders(calls, rounds, *, inline=False):
    # An initial silent prefix alone does not exercise speech transitions
    # or long-lived SDK allocations. Keep a whole practice pass in the log.
    arms = "DTM" if calls > 1 else "DT"
    if inline:
        arms += "I"
    yield -1, arms
    for number in range(rounds):
        yield number, arms[::-1] if number % 2 else arms


def verify(arm, cpus, expected, jobs, threads, *, worker_threads=2):
    if (
        len(jobs) != len(cpus)
        or any(len(row["ms"]) != WINDOWS for row in jobs)
        or [row["hash"] for row in jobs] != expected
    ):
        raise ValueError(f"{arm} lost windows or changed an event")
    if len(threads) != thread_count(arm, worker_threads):
        raise ValueError(f"{arm} missing worker counters")
    for i, row in enumerate(threads):
        count = len(cpus[i :: len(threads)])
        if (
            row["cpus"] != [cpus[i]]
            or row["succeeded"] != count * WINDOWS
            or row["paired"] != count * PAIRS
            or row["errors"]
        ):
            raise ValueError(f"{arm} worker {i} got unexpected work: {row}")


def digest(events):
    h = hashlib.sha256()
    for e in events:
        fields = (
            e.type.name,
            e.samples_index,
            e.speaking,
            e.probability,
            round(e.speech_duration, 6),
            round(e.silence_duration, 6),
            round(e.raw_accumulated_speech, 6),
            round(e.raw_accumulated_silence, 6),
        )
        h.update(repr(fields).encode())
        for frame in e.frames:
            h.update(frame.data)
    return h.hexdigest()


def job(conn, slot, cpu, folder):
    os.sched_setaffinity(0, {cpu})
    import uvloop
    from checks import replay_blocks
    from livekit import rtc
    from livekit.agents import inference, vad
    from livekit.plugins.koetaba import KoetabaVAD

    pcm = b"".join(
        replay_blocks((folder / "16000.raw").read_bytes(), 16000, slot, 5, 5)
    )
    frames = [
        rtc.AudioFrame(pcm[i : i + 1600], 16000, 1, 800)
        for i in range(0, len(pcm), 1600)
    ]

    def failed(exc):
        raise exc

    async def run():
        while plan := conn.recv():
            if plan["arm"] == "D":
                detector = inference.VAD()
            elif plan["arm"] == "I":
                detector = KoetabaVAD.inline(on_error=failed)
            else:
                detector = KoetabaVAD.shared(
                    worker_socket(plan, slot),
                    policy="builtin",
                    paired=True,
                    on_error=failed,
                )
            seen, ms, count = [], [], 0
            async with aclosing(detector.stream()) as stream:
                for i, frame in enumerate(frames):
                    if i == WARM:
                        conn.send("ready")
                        conn.recv()
                        begin = process_time_ns()
                    started = monotonic_ns()
                    stream.push_frame(frame)
                    while count < (i + 1) * 25 // 16:
                        event = await anext(stream)
                        seen.append(event)
                        if event.type == vad.VADEventType.INFERENCE_DONE:
                            count += 1
                            if i >= WARM:
                                ms.append((monotonic_ns() - started) / 1e6)
                conn.send(process_time_ns() - begin)
                conn.recv()
                stream.end_input()
                seen.extend([event async for event in stream])
            conn.send({"hash": digest(seen), "ms": ms})

    uvloop.run(run())


async def trial(arm, folder, cpus, pipes, expected, worker_threads):
    from livekit.plugins.koetaba.worker import SharedSileroWorker

    def collect(message):
        for pipe in pipes:
            pipe.send(message)
        rows = []
        for pipe in pipes:
            if not pipe.poll(30):
                raise TimeoutError(f"{arm} job did not answer")
            rows.append(pipe.recv())
        return rows

    plan = {
        "arm": arm,
        "socket": str(folder / "vad.sock"),
        "worker_cpus": cpus[: thread_count(arm, worker_threads)],
    }
    async with AsyncExitStack() as stack:
        workers = []
        for i, cpu in enumerate(plan["worker_cpus"]):
            worker = SharedSileroWorker(
                worker_socket(plan, i), in_process=True, cpu=cpu
            )
            await worker.start()
            stack.push_async_callback(worker.aclose)
            workers.append(worker)
        if collect(plan) != ["ready"] * len(cpus):
            raise ValueError("Incomplete warm-up")
        base = [worker.stats() for worker in workers]
        started = process_time_ns()
        children = collect("go")
        parent = process_time_ns() - started
        threads = []
        for worker, before in zip(workers, base, strict=True):
            after = worker.stats()
            counters = {
                k: after[k] - before[k] for k in ("succeeded", "paired", "model_cpu_ns")
            }
            threads.append(
                counters | {"cpus": after["cpus"], "errors": after["errors"]}
            )
        rows = collect("finish")
    hashes = [r["hash"] for r in rows]
    verify(
        arm,
        cpus,
        hashes if expected is None else expected,
        rows,
        threads,
        worker_threads=worker_threads,
    )
    return {
        "arm": arm,
        "hashes": hashes,
        "threads": threads,
        "child_cpu_ns": children,
        "parent_cpu_ns": parent,
        "cpu_ns": parent + sum(children),
        "events_ms": timing([ms for r in rows for ms in r["ms"]]),
    }


async def run(cpus, rounds, folder, *, worker_threads, inline):
    from capacity import fingerprint
    from livekit.plugins.koetaba._replay import fixture

    fixture(folder)
    ctx = mp.get_context("spawn")
    children, pipes, results, warmup = [], [], [], []
    expected = None
    try:
        for i, cpu in enumerate(cpus):
            parent, child = ctx.Pipe()
            p = ctx.Process(target=job, args=(child, i, cpu, folder))
            p.start()
            child.close()
            children.append(p)
            pipes.append(parent)
        for number, arms in orders(len(cpus), rounds, inline=inline):
            for arm in arms:
                row = await trial(arm, folder, cpus, pipes, expected, worker_threads)
                if expected is None:
                    expected = row["hashes"]
                if number < 0:
                    warmup.append(row)
                    continue
                results.append({"round": number} | row)
                print(
                    f"{number + 1} {arm}  {row['cpu_ns'] / 1e6:.2f} CPU ms  "
                    f"{row['events_ms']['p99']} ms p99",
                    flush=True,
                )
        for pipe in pipes:
            pipe.send(None)
    finally:
        for pipe in pipes:
            pipe.close()
        for child in children:
            child.join(2)
            if child.is_alive():
                child.kill()
                child.join()
    return {
        "fingerprint": fingerprint(),
        "environment": identity(),
        "cpus": cpus,
        "worker_threads": worker_threads if len(cpus) > 1 else None,
        "warmup": warmup,
        "runs": results,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--calls", type=int, default=8)
    parser.add_argument("--rounds", type=int, default=2)
    parser.add_argument(
        "--worker-threads", type=int, help="number of shared threads in M (default 2)"
    )
    parser.add_argument(
        "--inline", action="store_true", help="also compare job-local inline VAD"
    )
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    allowed = sorted(os.sched_getaffinity(0))
    if not 1 <= args.calls <= min(64, len(allowed)) or args.rounds < 1:
        parser.error(
            "Use 1–64 calls with one available CPU each and at least one round"
        )
    if args.worker_threads is not None and not 2 <= args.worker_threads <= args.calls:
        parser.error("--worker-threads must be between 2 and --calls")
    selected = allowed[: args.calls]
    os.sched_setaffinity(0, selected)
    with TemporaryDirectory(dir="/tmp") as tmp:
        result = asyncio.run(
            run(
                selected,
                args.rounds,
                Path(tmp),
                worker_threads=args.worker_threads or 2,
                inline=args.inline,
            )
        )
    args.output.write_text(json.dumps(result, indent=1) + "\n")
