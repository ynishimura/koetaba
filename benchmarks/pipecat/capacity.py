"""Paced Linux capacity trial with dedicated client CPUs and live call replacement."""

import argparse
import asyncio
import base64
import hashlib
import json
import math
import multiprocessing
import os
import time
from bisect import bisect_left
from contextlib import nullcontext
from pathlib import Path

FPS = 50
SECOND_NS = 1_000_000_000
PERIOD_NS = SECOND_NS // FPS
BACKLOG_NS = 5 * SECOND_NS


def slot_offset_ns(slot, calls):
    return slot * PERIOD_NS // calls


def server_masks(cpus, workers, affinity):
    """Partition only the server CPUs. A worker's native thread inherits its mask."""
    if affinity == "pinned":
        return [cpus[i::workers] for i in range(workers)]
    return [cpus] * workers


def fixture_hashes(directory):
    return [
        hashlib.sha256((directory / name).read_bytes()).hexdigest()
        for name in ("in.raw", "out.raw")
    ]


def fingerprint():
    """Reject old performance results after changing the benchmark or runtime."""
    root = Path(__file__).resolve().parents[2]
    digest = hashlib.sha256()
    for pattern in (
        "Cargo.lock",
        "Cargo.toml",
        "src/*.rs",
        "bindings/python/Cargo.toml",
        "bindings/python/src/*.rs",
        "bindings/python/python/koetaba/*.py",
        "bindings/python/python/koetaba/_benchmark/*.py",
        "benchmarks/pipecat/uv.lock",
        "benchmarks/pipecat/capacity.py",
        "benchmarks/pipecat/measure.py",
        "benchmarks/pipecat/compare.py",
        "benchmarks/pipecat/traffic.py",
    ):
        for path in sorted(root.glob(pattern)):
            digest.update(path.relative_to(root).as_posix().encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()


def segments(slot, seconds, turnover):
    """Half-open frame ranges. The next call inherits the slot's deadline."""
    stop = seconds * FPS
    first = (1 + (17 * slot) % turnover) * FPS if turnover else stop
    start = 0
    for end in range(first, stop, max(1, turnover * FPS)):
        yield start, end
        start = end
    yield start, stop


def owner(slot, count, turnover):
    """Spread slots with the same reconnect second across processes."""
    # Rotate round-robin once the schedule and process index both repeat.
    # Whole blocks (and even a partial last block) keep load balanced.
    shift = slot // math.lcm(count, turnover) if turnover else 0
    return (slot + shift) % count


def verify(rows, calls, seconds, turnover):
    expected = sorted(
        (generation * calls + slot, end - start, (end - start) * 20 // 32)
        for slot in range(calls)
        for generation, (start, end) in enumerate(segments(slot, seconds, turnover))
    )
    if sorted(row[:3] for row in rows) != expected:
        raise ValueError(
            "Session identities, frames or independent window counts differ"
        )
    return hashlib.sha256("".join(row[3] for row in sorted(rows)).encode()).hexdigest()


def evaluate(rows):
    """Classify a recording only after checking completeness and CPU separation."""
    if not rows or rows[0]["event"] != "start" or rows[-1]["event"] != "complete":
        return {"pass": False, "reason": "incomplete"}
    start, *intervals, total = rows
    calls, seconds = start["calls"], start["seconds"]
    server_cpus, clients = set(start["server_cpus"]), set(start["client_cpus"])
    if not server_cpus or not clients or server_cpus & clients:
        return {"pass": False, "reason": "CPU sets overlap or are empty"}
    workloads = [
        end - begin
        for i in range(calls)
        for begin, end in segments(i, seconds, start["turnover"])
    ]
    if (
        total["frames"] != calls * seconds * FPS
        or total["calls"] != calls
        or total["sessions"] != len(workloads)
        or total["replacements"] != len(workloads) - calls
        or total["windows"] != sum(length * 20 // 32 for length in workloads)
    ):
        return {"pass": False, "reason": "unequal work"}
    expected = [
        (min(i + 60, seconds), min(60, seconds - i) * FPS * calls)
        for i in range(0, seconds, 60)
    ]
    if [
        (r["end"], r["frames"]) for r in intervals if r["event"] == "interval"
    ] != expected:
        return {"pass": False, "reason": "missing interval"}
    worst = max(r["p99_ms"] for r in intervals)
    reason = None
    if max(total["p99_ms"], worst) > 20:
        reason = "p99 exceeds 20 ms"
    elif (
        total["replacements"]
        and not 0 < (total.get("first_after_join_p99_ms") or 0) <= 20
    ):
        reason = "first reply p99 missing or exceeds 20 ms"
    return {
        "pass": reason is None,
        "reason": reason or "within budget",
        "worst_interval_ms": worst,
        "bad_intervals": sum(r["p99_ms"] > 20 for r in intervals),
    }


async def server(pipe, args):
    from koetaba._benchmark.server import Call, Trace
    from koetaba._benchmark.traffic import WARMUP, packets
    from traffic import AUDIO
    from websockets.asyncio.server import serve

    # Keep the Python and native ONNX runtimes in separate processes.
    if args.engine == "stock":
        from pipecat.audio.vad.silero import SileroVADAnalyzer as Analyzer

        context = nullcontext()
    else:
        from koetaba import SharedVADAnalyzer as Analyzer
        from koetaba import VadPool

        context = VadPool(
            max_batch_size=8,
            max_wait_us=args.max_wait_us,
            backend="native" if args.engine == "native" else "onnxruntime",
        )

    class Meter(Trace, Analyzer):
        pass

    outgoing = packets((AUDIO / "out.raw").read_bytes(), 960, bytes(1))
    rows = []
    with context as pool:

        async def handler(ws):
            index = int(ws.request.path[1:])
            started = time.monotonic_ns()
            # Loading a new stock model must not block other active calls.
            meter = Meter(pool) if pool else await asyncio.to_thread(Meter)
            call = Call(
                index,
                meter,
                trace_timing=False,
                direct_vad=args.vad_dispatch == "direct",
                turn_tracking=args.turn_tracking == "on",
            )
            await call.setup()
            setup_us = (time.monotonic_ns() - started) // 1000
            try:
                await ws.send("ready")
                async for message in ws:
                    await ws.send(await call.handle(message, outgoing, 0))
            finally:
                await call.close()
            skip = WARMUP if index < args.calls else 0
            if len(meter.states) != call.count:
                raise ValueError("Incomplete VAD decisions")
            rows.append(
                (
                    index,
                    call.count - skip,
                    meter.windows - skip * 20 // 32,
                    hashlib.sha256(meter.states[skip:]).hexdigest(),
                    setup_us,
                )
            )

        async with serve(
            handler, "127.0.0.1", 0, compression=None, ping_interval=None
        ) as ws:
            pipe.send(ws.sockets[0].getsockname()[1])
            await asyncio.to_thread(pipe.recv)
            cpu = time.process_time_ns()
            before = pool.batches if pool else 0
            pipe.send("running")
            await asyncio.to_thread(pipe.recv)
        batches = pool.batches - before if pool else sum(r[2] for r in rows)
        pipe.send((rows, time.process_time_ns() - cpu, batches))


def prepare_media(cycle):
    """Encode the shared part of traffic.media once per client process."""
    suffixes = []
    for part in cycle:
        payload = base64.b64encode(part).decode("ascii")
        suffixes.append(', "media": ' + json.dumps({"payload": payload}) + "}")

    def messages(identifier):
        prefix = '{"event": "media", "streamSid": ' + json.dumps(str(identifier))
        first = 17 * identifier % len(suffixes)
        return [prefix + tail for tail in suffixes[first:] + suffixes[:first]]

    return messages


async def wait_until(due):
    """Keep the original deadline even if a millisecond timer wakes early."""
    remaining = due - time.monotonic_ns()
    if remaining <= 0:
        await asyncio.sleep(0)  # Let the receiver drain queued replies.
    while remaining > 0:
        await asyncio.sleep(max(0.001, remaining / SECOND_NS))
        remaining = due - time.monotonic_ns()


async def client(pipe, args, ports, offset, sends, replies):
    from koetaba._benchmark.traffic import WARMUP, media, packets
    from traffic import AUDIO
    from websockets.asyncio.client import connect

    messages = prepare_media(packets((AUDIO / "in.raw").read_bytes(), 160, b"\xff"))
    slots = [
        i for i in range(args.calls) if owner(i, args.clients, args.turnover) == offset
    ]

    transitions = []

    async def open_call(slot, identifier, due=None):
        # Interleave the 20 ms send offsets across workers, avoiding
        # a burst of adjacent slots followed by a long idle gap.
        port = ports[owner(slot, len(ports), args.turnover)]
        closed = time.monotonic_ns()
        ws = await connect(
            f"ws://127.0.0.1:{port}/{identifier}",
            proxy=None,
            compression=None,
            ping_interval=None,
        )
        connected = time.monotonic_ns()
        if await ws.recv() != "ready":
            raise RuntimeError("Call setup failed")
        if due is not None:
            ready = time.monotonic_ns()
            transitions.append(
                (
                    identifier,
                    (closed - due) // 1000,
                    (connected - due) // 1000,
                    (ready - due) // 1000,
                )
            )
        return ws

    async def warm(slot):
        ws = await open_call(slot, slot)
        data = media(slot, bytes([255]) * 160)
        for _ in range(WARMUP):
            await ws.send(data)
            await ws.recv()
        return ws

    async def session(ws, identifier, start, base, left, right):
        audio = messages(identifier)

        async def send():
            for i in range(left, right):
                due = start + i * PERIOD_NS
                await wait_until(due)
                sends[base + i] = max(0, time.monotonic_ns() - due) // 1000
                await ws.send(audio[(i - left) % len(audio)])

        async def receive():
            for i in range(left, right):
                reply = await ws.recv()
                elapsed = time.monotonic_ns() - start - i * PERIOD_NS
                if not json.loads(reply)["media"]["payload"]:
                    raise ValueError("Empty reply")
                replies[base + i] = max(1, elapsed // 1000)

        async with ws:
            await asyncio.gather(send(), receive())

    async def stream(slot, ws):
        start = epoch + slot_offset_ns(slot, args.calls)
        base = slot * args.seconds * FPS
        for generation, (left, right) in enumerate(
            segments(slot, args.seconds, args.turnover)
        ):
            identifier = slot + generation * args.calls
            if generation:
                ws = await open_call(slot, identifier, start + left * PERIOD_NS)
            await session(ws, identifier, start, base, left, right)

    sockets = await asyncio.gather(*(warm(i) for i in slots))
    pipe.send("ready")
    epoch = await asyncio.to_thread(pipe.recv)
    await asyncio.gather(*(stream(i, ws) for i, ws in zip(slots, sockets, strict=True)))
    pipe.send(transitions)


def child(pipe, cpus, function, args, *rest):
    # Set affinity before importing Pipecat, NumPy or the native runtime.
    os.sched_setaffinity(0, cpus)
    with pipe:
        pipe.send(sorted(os.sched_getaffinity(0)))
        if function is server:
            from compare import run_server

            run_server(args.server_loop, server(pipe, args))
        elif args.client_loop == "uvloop":
            import uvloop

            uvloop.run(function(pipe, args, *rest))
        else:
            asyncio.run(function(pipe, args, *rest))


def percentile(samples, numerator=99, denominator=100):
    import numpy as np

    index = (samples.size * numerator - 1) // denominator
    return float(np.partition(samples, index, axis=None)[index]) / 1000


def join_sample(clients, servers, identifiers, previous, sent, replies):
    """Keep the events for one actual p99 reply on the original deadline."""
    checkpoints = {key: times for key, *times in clients}
    if len(clients) != len(identifiers) or checkpoints.keys() != set(identifiers):
        raise ValueError("Missing or duplicate reconnect times")
    rank = (len(replies) * 99 - 1) // 100
    i = sorted(range(len(replies)), key=replies.__getitem__)[rank]
    session = identifiers[i]
    closed, connected, ready = checkpoints[session]
    return {
        "session": session,
        "previous_reply_us": int(previous[i]) - PERIOD_NS // 1000,
        "closed_us": closed,
        "connected_us": connected,
        "ready_us": ready,
        "send_us": int(sent[i]),
        "reply_us": int(replies[i]),
        # The server can start work before the client sees the handshake.
        "server_setup_duration_us": next(r[4] for r in servers if r[0] == session),
    }


def metrics(sent, received):
    import numpy as np

    seconds = received.reshape(len(received), -1, FPS).transpose(1, 0, 2)
    seconds = seconds.reshape(len(seconds), -1)
    k = (seconds.shape[1] * 99 - 1) // 100
    p99s = np.partition(seconds, k, axis=1)[:, k]
    return {
        "frames": received.size,
        "p99_ms": percentile(received),
        "p999_ms": percentile(received, 999, 1000),
        "max_ms": int(received.max()) / 1000,
        "send_p99_ms": percentile(sent),
        "after_send_p99_ms": percentile(received - sent),
        "over_20ms": int((received > 20000).sum()),
        "worst_second_p99_ms": int(p99s.max()) / 1000,
        "seconds_over_20ms": int((p99s > 20000).sum()),
    }


def by_process(counts, n, turnover=0):
    """Use exactly the same assignment as the connections."""
    totals = [0] * n
    for slot, count in enumerate(counts):
        totals[owner(slot, n, turnover)] += int(count)
    return totals


def missing_by_slot(replies):
    """Count this interval's replies still outstanding at its fixed cutoff."""

    def count(slot, row):
        cutoff = len(row) * PERIOD_NS + BACKLOG_NS - slot_offset_ns(slot, len(replies))

        def missed(i):
            # Match the client's truncation to microseconds at the boundary.
            elapsed_us = int(row[i])
            return elapsed_us == 0 or elapsed_us > (cutoff - i * PERIOD_NS) // 1000

        # Each slot receives in order, including across reconnects. A zero
        # replaced by a late reply still belongs to the same missing suffix.
        return len(row) - bisect_left(range(len(row)), True, key=missed)

    return [count(slot, row) for slot, row in enumerate(replies)]


def cpu_usage(before, after, ticks_per_second):
    """Use each process's actual sample interval, including checkpoint waits."""
    return [
        (ticks - prev) * 100 * SECOND_NS / (ticks_per_second * (end - start))
        for (start, prev), (end, ticks) in zip(before, after, strict=True)
    ]


def run(args, output):
    import numpy as np

    ctx = multiprocessing.get_context("spawn")
    workers = []
    cpus = sorted(os.sched_getaffinity(0))
    servers, clients = cpus[: -args.clients], cpus[-args.clients :]
    if len(servers) < args.workers:
        raise ValueError("Need a vCPU for every worker and every client")

    def launch(mask, target, *rest):
        parent, remote = ctx.Pipe()
        proc = ctx.Process(target=child, args=(remote, mask, target, args, *rest))
        proc.start()
        remote.close()
        workers.append((proc, parent))
        if parent.recv() != mask:
            raise RuntimeError("Unexpected CPU affinity")
        return parent

    def log(**values):
        print(json.dumps(values), file=output, flush=True)

    try:
        fixture = fixture_hashes(Path(__file__).parent / ".audio")
        frames = args.seconds * FPS
        buffers = [ctx.RawArray("I", args.calls * frames) for _ in range(2)]
        sent, received = [
            np.frombuffer(buf, dtype=np.uint32).reshape(args.calls, frames)
            for buf in buffers
        ]
        masks = server_masks(servers, args.workers, args.server_affinity)
        pools = [launch(mask, server) for mask in masks]
        ports = [p.recv() for p in pools]
        sources = [
            launch([cpu], client, ports, i, *buffers) for i, cpu in enumerate(clients)
        ]
        if any(p.recv() != "ready" for p in sources):
            raise RuntimeError("Client warmup failed")
        for p in pools:
            p.send("start")
        if any(p.recv() != "running" for p in pools):
            raise RuntimeError("Server start failed")
        epoch = time.monotonic_ns() + 100_000_000
        for p in sources:
            p.send(epoch)
        log(
            event="start",
            engine=args.engine,
            fingerprint=fingerprint(),
            fixture_sha256=fixture,
            calls=args.calls,
            seconds=args.seconds,
            turnover=args.turnover,
            workers=args.workers,
            routing="rotate",
            server_loop=args.server_loop,
            client_loop=args.client_loop,
            max_wait_us=None if args.engine == "stock" else args.max_wait_us,
            vad_dispatch=args.vad_dispatch,
            turn_tracking=args.turn_tracking,
            started_utc=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            server_cpus=servers,
            server_affinity=args.server_affinity,
            server_masks=masks,
            client_cpus=clients,
        )
        rss_pages = os.sysconf("SC_PAGE_SIZE")
        ticks_per_second = os.sysconf("SC_CLK_TCK")

        def server_rss():
            return sum(
                int(Path(f"/proc/{p.pid}/statm").read_text().split()[1]) * rss_pages
                for p, _ in workers[: args.workers]
            )

        def cpu_ticks():
            samples = []
            for p, _ in workers:
                stat = Path(f"/proc/{p.pid}/stat").read_text().split()
                samples.append((time.monotonic_ns(), int(stat[13]) + int(stat[14])))
            return samples

        last_cpu = cpu_ticks()
        peak_rss = 0
        for start in range(0, args.seconds, 60):
            end = min(start + 60, args.seconds)
            due = epoch + end * SECOND_NS
            deadline = due + BACKLOG_NS
            # Sample all live servers together; exclude the traffic processes.
            samples = []
            for second in range(start + 1, end + 1):
                tick = epoch + second * SECOND_NS
                time.sleep(max(0, tick - time.monotonic_ns()) / SECOND_NS)
                samples.append(server_rss())
            peak_rss = max(peak_rss, max(samples))
            chunk = slice(start * FPS, end * FPS)
            while (
                not received[:, end * FPS - 1].all() and time.monotonic_ns() < deadline
            ):
                time.sleep(0.01)
            # We may have woken after the deadline with every reply present.
            if time.monotonic_ns() >= deadline:
                missing = missing_by_slot(received[:, chunk])
                if any(missing):
                    log(
                        event="overload",
                        rss_samples_bytes=samples,
                        end=end,
                        scheduled=end * FPS * args.calls,
                        received=end * FPS * args.calls - sum(missing),
                        missing_by_server=by_process(
                            missing, args.workers, args.turnover
                        ),
                        missing_by_client=by_process(
                            missing, args.clients, args.turnover
                        ),
                    )
                    raise TimeoutError(f"Over five seconds behind at {end}s")
            if not received[:, chunk].all():
                raise RuntimeError("Missing frame")
            cpu = cpu_ticks()
            usage = cpu_usage(last_cpu, cpu, ticks_per_second)
            late = np.count_nonzero(received[:, chunk] > 20000, axis=1).tolist()
            log(
                event="interval",
                end=end,
                server_rss_bytes=samples[-1],
                rss_samples_bytes=samples,
                server_core_pct=round(sum(usage[: args.workers]), 2),
                cpu_by_server_pct=[round(pct, 2) for pct in usage[: args.workers]],
                cpu_by_client_pct=[round(pct, 2) for pct in usage[args.workers :]],
                late_by_server=by_process(late, args.workers, args.turnover),
                late_by_client=by_process(late, args.clients, args.turnover),
                **metrics(sent[:, chunk], received[:, chunk]),
            )
            last_cpu = cpu
        transitions = []
        for p in sources:
            if not p.poll(10):
                raise RuntimeError("Client did not finish")
            transitions.extend(p.recv())
        for p in pools:
            p.send("stop")
        results = [p.recv() for p in pools]
        rows = [row for group, _, _ in results for row in group]
        digest = verify(rows, args.calls, args.seconds, args.turnover)
        joins = [
            (i, start, generation * args.calls + i)
            for i in range(args.calls)
            for generation, (start, _) in enumerate(
                segments(i, args.seconds, args.turnover)
            )
            if start
        ]
        first = {"first_after_join_p99_ms": None}
        if joins:
            slots, starts, identifiers = zip(*joins, strict=True)
            join_sent = sent[slots, starts]
            join_replies = received[slots, starts]
            sample = join_sample(
                transitions,
                rows,
                identifiers,
                received[slots, np.asarray(starts) - 1],
                join_sent,
                join_replies,
            )
            first = {
                "first_after_join_p99_ms": sample["reply_us"] / 1000,
                "join_p99_sample": sample,
                "join_send_p99_ms": percentile(join_sent),
                "join_after_send_p99_ms": percentile(join_replies - join_sent),
                "joins_over_20ms": int((join_replies > 20000).sum()),
            }
        log(
            event="complete",
            peak_sampled_rss_bytes=peak_rss,
            calls=args.calls,
            sessions=len(rows),
            replacements=len(joins),
            **first,
            windows=sum(r[2] for r in rows),
            states_sha256=digest,
            cpu_ns=sum(r[1] for r in results),
            batches=sum(r[2] for r in results),
            **metrics(sent, received),
        )
    finally:
        for proc, pipe in workers:
            pipe.close()
            proc.join(1)
            if proc.is_alive():
                proc.terminate()
                proc.join()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key, default in [
        ("calls", 128),
        ("workers", 4),
        ("clients", 2),
        ("seconds", 60),
        ("turnover", 0),
    ]:
        parser.add_argument("--" + key, type=int, default=default)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument(
        "--engine", choices=["koetaba", "native", "stock"], default="koetaba"
    )
    parser.add_argument(
        "--server-loop", choices=["asyncio", "uvloop"], default="asyncio"
    )
    parser.add_argument(
        "--client-loop", choices=["asyncio", "uvloop"], default="asyncio"
    )
    parser.add_argument("--max-wait-us", type=int, default=1000)
    parser.add_argument(
        "--vad-dispatch", choices=["queued", "direct"], default="queued"
    )
    parser.add_argument("--turn-tracking", choices=["on", "off"], default="on")
    parser.add_argument(
        "--server-affinity", choices=["shared", "pinned"], default="shared"
    )
    args = parser.parse_args()
    if (
        min(args.calls, args.workers, args.seconds, args.clients) < 1
        or args.turnover < 0
        or args.max_wait_us < 0
        or args.calls % args.workers
        or args.calls < args.clients
    ):
        parser.error(
            "Use positive counts, equal server groups and non-negative turnover and wait"
        )
    with args.out.open("x") as output:
        run(args, output)
