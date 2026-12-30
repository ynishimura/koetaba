"""Paced Linux AgentSession replay. Run one arm per fresh interpreter (LINUX.md)."""

import argparse
import asyncio
import hashlib
import json
import math
import multiprocessing as mp
import os
import platform
import sys
import time
from collections import Counter
from contextlib import ExitStack, nullcontext
from importlib.metadata import distribution, version
from pathlib import Path
from tempfile import TemporaryDirectory

import psutil
from checks import replay_blocks, timing

clock = time.monotonic
PRELOAD = "livekit.agents.ipc._preload"
MODEL = distribution("livekit-plugins-silero").locate_file(
    "livekit/plugins/silero/resources/silero_vad.onnx"
)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def blocks(plan, slot):
    audio = (plan.data / f"{plan.rate}.raw").read_bytes()
    return replay_blocks(
        audio,
        plan.rate,
        slot,
        plan.warm,
        plan.loops,
        long_turn=getattr(plan, "turn", "short") != "short",
    )


def track(plan, slot):
    """Full input for the offline independent reference only."""
    return b"".join(blocks(plan, slot))


async def agent(conn, plan, slot):
    from livekit import rtc
    from livekit.agents import Agent, AgentSession, inference, io, vad

    preload = os.environ.get("LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE") != "0"
    if PRELOAD not in sys.modules or (
        preload and "livekit.local_inference" not in sys.modules
    ):
        raise RuntimeError("Missing SDK forkserver preload")
    if plan.job_uvloop:
        import uvloop

        if not isinstance(asyncio.get_running_loop(), uvloop.Loop):
            raise RuntimeError("Job did not inherit uvloop")
    # Hash all scheduled packets before timing. A 48 kHz resampler can
    # finish before consuming the optional padding packet.
    schedule = tuple(blocks(plan, slot))
    input_hash = hashlib.sha256()
    for block in schedule:
        input_hash.update(block)
    source = iter(schedule)
    packet = plan.rate // 50
    warm = plan.warm * 5
    expected = warm + plan.loops * 130
    latency, publish, inference_ms, scores, flags = [], [], [], [], []
    transitions, states = [], []
    handoff = []
    flushes = []
    boundaries = list(range(130, plan.loops * 130, 130)) if plan.flush_between else []
    durations = hashlib.sha256()
    event_audio = hashlib.sha256()
    ready = asyncio.get_running_loop().create_future()
    done = asyncio.get_running_loop().create_future()

    class Input(io.AudioInput):
        pos = 0
        start = 0
        block = b""

        async def __anext__(self):
            if self.pos == self.start + len(self.block):
                self.block = next(source, b"")
                if not self.block:
                    raise StopAsyncIteration
                self.start = self.pos
            self.pos += packet
            end = self.pos - self.start
            target = await ready + self.pos / packet / 100
            await asyncio.sleep(target - clock())
            if self.pos > warm * 1024 * plan.rate // 16000:
                publish.append(1000 * (clock() - target))
            return rtc.AudioFrame(
                self.block[end - packet : end], plan.rate, 1, plan.rate // 100
            )

    class Observed:
        def __init__(self):
            self.stream = open_stream()
            if plan.flush_between:
                self.packets = 0
            else:
                self.push_frame = self.stream.push_frame
            self.flush = self.stream.flush
            self.aclose = self.stream.aclose

        def push_frame(self, frame):
            # A hard segment boundary before the first packet of each new
            # period. Never insert a flush during warm-up or after the run.
            packets = self.packets - plan.warm * 16
            if packets > 0 and packets % 416 == 0:
                self.flush()
                flushes.append(packets // 416 * 130)
            self.packets += 1
            self.stream.push_frame(frame)

        async def __aiter__(self):
            index = 0
            origin = 0
            async for event in self.stream:
                now = clock()
                if event.type == vad.VADEventType.INFERENCE_DONE:
                    if index - warm in boundaries:
                        origin = index
                    index += 1
                    if (
                        event.samples_index != (index - origin) * 512
                        or not 0 <= event.probability <= 1
                    ):
                        raise ValueError("Invalid or reordered inference")
                    if index > warm:
                        due = ready.result() + math.ceil(index * 512 / 160) / 100
                        latency.append(1000 * (now - due))
                        inference_ms.append(1000 * event.inference_duration)
                        scores.append(event.probability)
                        flags.append("1" if event.speaking else "0")
                else:
                    transitions.append([event.type.name, event.samples_index])
                    if (
                        plan.turn == "handoff"
                        and event.type == vad.VADEventType.END_OF_SPEECH
                    ):
                        # A batch consumer owns the completed turn through the
                        # final memory sample. Do not create another PCM copy.
                        handoff.extend(event.frames)
                if plan.policy == "builtin" and plan.rate == 16000:
                    samples = sum(f.samples_per_channel for f in event.frames)
                    event_audio.update(samples.to_bytes(4, "little"))
                    for frame in event.frames:
                        event_audio.update(frame.data)
                durations.update(
                    str(
                        (
                            event.type.name,
                            event.samples_index,
                            round(event.speech_duration, 6),
                            round(event.silence_duration, 6),
                            round(event.raw_accumulated_speech, 6),
                            round(event.raw_accumulated_silence, 6),
                        )
                    ).encode()
                )
                yield event
                if index == expected and not done.done():
                    done.set_result(None)

    trim_heap(plan)
    with ExitStack() as stack:
        options = {}
        if plan.arm == "A":
            from livekit.plugins import silero

            options["vad"] = silero.VAD.load()
        elif plan.arm in ("B", "C", "E", "F", "G", "H"):
            from livekit.plugins.koetaba import KoetabaVAD

            if plan.arm == "E":
                options["vad"] = KoetabaVAD.inline(on_error=done.set_exception)
            elif plan.arm == "B":
                from koetaba import VadPool

                pool = stack.enter_context(VadPool(model_path=MODEL))
                options["vad"] = KoetabaVAD.silero_defaults(
                    pool, on_error=done.set_exception, policy=plan.policy
                )
            else:
                options["vad"] = KoetabaVAD.shared(
                    plan.socket, on_error=done.set_exception, policy=plan.policy
                )
        session = AgentSession(**options, turn_handling={"turn_detection": "manual"})
        detector = session.vad
        if plan.arm == "D":
            if not isinstance(detector, inference.VAD) or detector.model != "silero":
                raise RuntimeError("Bundled Silero is not active")
        elif detector is not options["vad"]:
            raise RuntimeError("Unexpected VAD substitution")
        # Observe the resolved detector without passing vad= to the default arm.
        open_stream = detector.stream
        detector.stream = Observed
        session.input.audio = Input(label="synthetic")
        session.on("user_state_changed", lambda e: states.append(e.new_state))
        try:
            await session.start(agent=Agent(instructions="Listen."), record=False)
            conn.send("ready")
            start = conn.recv() + 0.032 * slot / plan.calls
            ready.set_result(start)
            await done
            if (
                states
                != ["speaking", "listening"]
                * (plan.loops if plan.turn == "short" else 1)
                or len(scores) != expected - warm
                or flushes != boundaries
            ):
                raise ValueError(f"Incomplete job {slot}: {states} {len(scores)}")
            conn.send("done")
            conn.recv()
            if plan.arm in ("E", "G", "H") and "koetaba._native" in sys.modules:
                raise RuntimeError("SDK job unexpectedly loaded Koetaba's native pool")
            if plan.arm in ("C", "E", "F", "G", "H") and any(
                "libonnxruntime.so" in line
                for line in Path("/proc/self/maps").read_text().splitlines()
            ):
                raise RuntimeError("Unexpected local ONNX runtime in a job")
            conn.send(
                {
                    "input": input_hash.hexdigest(),
                    "retained_bytes": sum(f.data.nbytes for f in handoff),
                    "flush_windows": flushes,
                    "detector": type(detector).__module__,
                    "scores": scores,
                    "flags": "".join(flags),
                    "transitions": transitions,
                    "durations": durations.hexdigest(),
                    "event_audio": event_audio.hexdigest(),
                    "latency": latency,
                    "publish": publish,
                    "inference": inference_ms,
                }
            )
        finally:
            await session.aclose()


async def worker(conn, plan):
    from koetaba import VadPool
    from koetaba.shared import serve

    monitored = nullcontext()
    if plan.exporters:
        # Agents pins an OpenTelemetry SDK that is too old for shared histograms,
        # so only the worker uses the packages of examples/observability.
        site = plan.exporters.glob(".venv/lib/python*/site-packages")
        sys.path[:0] = map(str, (plan.exporters, *site))
        from overhead import monitoring

    sizes = Counter()
    waits, runs, delivery = [], [], []

    def record(queue, inference, elapsed):
        sizes[len(queue)] += 1
        waits.extend(x * 1000 for x in queue)
        runs.append(inference * 1000)
        delivery.append(elapsed * 1000)

    with VadPool(
        model_path=plan.matrix or MODEL,
        max_batch_size=plan.batch,
        max_wait_us=plan.wait_us,
        telemetry=True,
    ) as pool:
        await pool.stream().score(bytes(1024))
        pool._register_latency(record)
        if plan.exporters:
            monitored = monitoring(pool, "shared", 1.0)
        async with serve(plan.socket, pool, max_clients=max(plan.calls, 64)):
            async with monitored as seen:
                conn.send("ready")
                await asyncio.to_thread(conn.recv)
            stats = pool.stats()._asdict()
            if stats["active_streams"] != plan.calls or stats[
                "succeeded"
            ] != 1 + plan.calls * (plan.warm * 5 + plan.loops * 130):
                raise ValueError(f"Unmatched worker counts {stats}")
            if (
                stats["inflight"]
                or stats["queue_full"]
                or stats["cancelled"]
                or stats["inference_errors"]
            ):
                raise ValueError(f"Unfinished work {stats}")
            if (
                sum(waits_size * n for waits_size, n in sizes.items())
                != stats["succeeded"] - 1
            ):
                raise ValueError("Incomplete batch telemetry")
            conn.send(
                {
                    "stats": stats,
                    "sizes": dict(sizes),
                    "queue_ms": timing(waits),
                    "model_ms": timing(runs),
                    "delivery_ms": timing(delivery),
                    **(
                        {"exports": seen["counts"], "collections": len(seen["ages"])}
                        if seen
                        else {}
                    ),
                }
            )
            await asyncio.to_thread(conn.recv)


def trim_heap(plan):
    if plan.trim == "off":
        return
    if plan.arm == "H":
        from livekit.plugins.koetaba import release_idle_pages

        release_idle_pages()
    elif plan.trim == "both":
        # Match the process-wide glibc call without importing the plugin.
        import ctypes

        ctypes.CDLL(None).malloc_trim(ctypes.c_size_t(0))


async def owner(conn, plan):
    """Account for an idle AgentServer in both arms, outside the sampler."""
    from livekit.agents import AgentServer

    # No signalling in a paced replay. The controller launches the jobs
    # separately, so the unconnected server has no pool or idle job children.
    server = AgentServer()
    model = None
    if plan.arm == "G":
        from livekit.plugins.koetaba.worker import SharedSileroWorker

        model = SharedSileroWorker(plan.socket, in_process=True)
    elif plan.arm == "H":
        from livekit.plugins.koetaba.worker import LoopSileroWorker

        model = LoopSileroWorker(plan.socket)
    if model is not None and await model.start() != os.getpid():
        raise RuntimeError("Expected an in-process worker")
    try:
        trim_heap(plan)
        # Keep the AgentServer loop available for IPC on both sides.
        loop = asyncio.get_running_loop()
        ready = asyncio.Event()
        loop.add_reader(conn, ready.set)
        try:
            conn.send("ready")
            await ready.wait()
        finally:
            loop.remove_reader(conn)
        if conn.recv() != "stats":
            raise RuntimeError("Expected a stats request")
        if plan.arm == "H":
            conn.send(model.stats())
        elif model is not None:
            model._control.send("stats")
            conn.send(receive(model._control))
        else:
            conn.send(None)
        conn.recv()
    finally:
        if model is not None:
            await model.aclose()
        del server


def child(conn, plan, slot):
    if slot is None:
        if plan.owner:
            return asyncio.run(owner(conn, plan))
        if plan.arm == "F":
            from livekit.plugins.koetaba.worker import _run

            return _run(conn, plan.socket)
        if plan.native:
            from koetaba import _runtime

            # Replace this child in place. Its PID stays inside the sampled
            # process tree and inherits the same affinity as the jobs.
            os.dup2(conn.fileno(), 0)
            os.dup2(conn.fileno(), 1)
            os.environ["ORT_LIBRARY"] = str(_runtime())
            os.environ["SILERO_MODEL"] = str(plan.matrix)
            os.execv(plan.native, [plan.native, plan.socket, "--report"])
        if plan.uvloop:
            import uvloop

            uvloop.run(worker(conn, plan))
        else:
            asyncio.run(worker(conn, plan))
    else:
        asyncio.run(agent(conn, plan, slot))


def receive(conn, seconds=60):
    if not conn.poll(seconds):
        raise TimeoutError("Job failed to report")
    return conn.recv()


def native_line(conn):
    if not conn.poll(60):
        raise TimeoutError("Native worker did not report")
    with os.fdopen(conn.fileno(), closefd=False) as reader:
        return reader.readline().strip()


def native_stats(conn, plan):
    os.write(conn.fileno(), b"stats\n")
    stats = json.loads(native_line(conn))
    sizes = {i: n for i, n in enumerate(stats.pop("sizes"), 1) if n}
    count = sum(size * n for size, n in sizes.items())
    if (
        stats["active_streams"] != plan.calls
        or count != plan.calls * (plan.warm * 5 + plan.loops * 130)
        or stats["queued"]
        or stats["queue_full"]
        or stats["inference_errors"]
    ):
        raise ValueError(f"Unmatched native worker counts {stats}, {count} windows")
    return {"stats": stats | {"succeeded": count}, "sizes": sizes}


def memory(processes):
    pss = rss = 0
    for p in processes:
        with open(f"/proc/{p.pid}/smaps_rollup") as f:
            for line in f:
                if line.startswith("Pss:"):
                    pss += int(line.split()[1])
                elif line.startswith("Rss:"):
                    rss += int(line.split()[1])
    return [pss, rss]


def trial(plan):
    # A fresh interpreter per arm keeps the SDK's plugin and model preloads
    # out of unrelated arms. Do not preload the job entrypoint.
    plugins = {
        "A": ["livekit.plugins.silero"],
        "B": ["livekit.plugins.koetaba.vad"],
        "C": ["livekit.plugins.koetaba.vad"],
        "D": [],
        "E": ["livekit.plugins.koetaba.vad"],
        "F": ["livekit.plugins.koetaba.vad", "koetaba.shared"],
        "G": ["livekit.plugins.koetaba.vad", "koetaba.shared"],
        "H": ["livekit.plugins.koetaba.vad", "koetaba.shared"],
    }
    ctx = mp.get_context("forkserver")
    if plan.matrix:
        plugins[plan.arm].append("koetaba.shared")
    if plan.job_uvloop:
        plugins[plan.arm].append("preload_uvloop")
    ctx.set_forkserver_preload(plugins[plan.arm] + [PRELOAD, PRELOAD + "_freeze"])
    all_cpus = set(range(plan.cpus))
    worker_cpus = {plan.cpus - 2, plan.cpus - 1} if plan.reserve_worker else all_cpus
    job_cpus = all_cpus - worker_cpus if plan.reserve_worker else all_cpus
    children = []

    def spawn(context, slot):
        parent, remote = context.Pipe()
        p = context.Process(target=child, args=(remote, plan, slot))
        p.start()
        remote.close()
        children.append(p)
        return parent

    cold = clock()
    try:
        # Set affinity before process creation so SDK and inference threads
        # inherit the same mask, including any forkserver preloads.
        os.sched_setaffinity(0, worker_cpus)
        server = None
        if plan.arm == "F":
            server = spawn(ctx, None)
        elif plan.arm == "C" or plan.owner:
            server = spawn(mp.get_context("spawn"), None)
        os.sched_setaffinity(0, job_cpus)
        jobs = [spawn(ctx, i) for i in range(plan.calls)]
        if plan.native and native_line(server) != f"Listening on {plan.socket}":
            raise RuntimeError("Native worker did not start")
        for c in jobs + ([server] if server and not plan.native else []):
            if receive(c) != "ready":
                raise RuntimeError("Missing process")
        startup = clock() - cold
        os.sched_setaffinity(0, {plan.cpus, plan.cpus + 1})
        processes = psutil.Process().children(recursive=True)
        active = {c.pid for c in children}
        if len(active) != len(children) or not active <= {p.pid for p in processes}:
            raise ValueError("Missing child")
        for p in children:
            expected = worker_cpus if server and p is children[0] else job_cpus
            if os.sched_getaffinity(p.pid) != expected:
                raise ValueError("Unexpected CPU placement")

        def cpu():
            return {p.pid: sum(p.cpu_times()[:2]) for p in processes}

        start = clock() + 0.25
        for c in jobs:
            c.send(start)
        boundary = start + plan.warm * 0.16
        time.sleep(max(0, boundary - clock()))
        before = cpu()
        samples = []
        end = boundary + plan.loops * 4.16
        while clock() < end:
            samples.append(memory(processes))
            time.sleep(max(0, min(0.5, end - clock())))
        for c in jobs:
            if receive(c, 10) != "done":
                raise RuntimeError("Missing job completion")
        after = cpu()
        samples.append(memory(processes))
        details = {}
        if plan.native:
            details = native_stats(server, plan)
        elif server:
            server.send("stats")
            details = receive(server)
        for c in jobs:
            c.send("report")
        results = [receive(c) for c in jobs]
        for p in children[-plan.calls :]:
            p.join(10)
            if p.exitcode != 0:
                raise RuntimeError("A job failed during shutdown")
        if server:
            if plan.native:
                server.close()
            else:
                server.send("stop")
            children[0].join(10)
            if children[0].exitcode != 0:
                raise RuntimeError("Worker failed to stop")
        used = {pid: after[pid] - total for pid, total in before.items()}
        metrics = {
            key: timing([t for j in results for t in j.pop(field)])
            for key, field in (
                ("events_ms", "latency"),
                ("publisher_ms", "publish"),
                ("inference_ms", "inference"),
            )
        }
        return {
            "arm": plan.arm,
            "script_sha256": digest(Path(__file__).read_bytes()),
            "report_sha256": digest(Path(__file__).with_name("checks.py").read_bytes()),
            "policy": plan.policy,
            "uvloop": version("uvloop") if plan.uvloop else None,
            "job_uvloop": version("uvloop") if plan.job_uvloop else None,
            "matrix_sha256": digest(plan.matrix.read_bytes()) if plan.matrix else None,
            "native_sha256": digest(plan.native.read_bytes()) if plan.native else None,
            "calls": plan.calls,
            "rate": plan.rate,
            "windows": plan.calls * plan.loops * 130,
            "warm_windows_per_call": plan.warm * 5,
            "flush_windows": results[0]["flush_windows"],
            "turn": plan.turn,
            "retained_bytes": sum(j["retained_bytes"] for j in results),
            "batch": plan.batch,
            "wait_us": plan.wait_us,
            "startup_s": startup,
            "preload": os.environ.get(
                "LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE", "unset"
            ),
            "processes": len(processes),
            "owner": plan.owner,
            "trim": plan.trim,
            "cpus": plan.cpus,
            "reserve_worker": plan.reserve_worker,
            "exporters": bool(plan.exporters),
            "cpu_s": sum(used.values()),
            "job_cpu_s": [used[p.pid] for p in children[-plan.calls :]],
            "worker_cpu_s": used[children[0].pid] if server else 0,
            "memory_kib": samples,
            "peak_pss_kib": max(s[0] for s in samples),
            "peak_rss_kib": max(s[1] for s in samples),
            "worker": details,
            "jobs": results,
            "model": digest(MODEL.read_bytes()),
            "code": {
                name: digest(distribution(package).locate_file(name).read_bytes())
                for package, name in (
                    ("koetaba", "koetaba/__init__.py"),
                    ("koetaba", "koetaba/_pool.py"),
                    ("koetaba", "koetaba/_wire.py"),
                    ("koetaba", "koetaba/shared.py"),
                    ("koetaba-livekit-agents", "livekit/plugins/koetaba/__init__.py"),
                    ("koetaba-livekit-agents", "livekit/plugins/koetaba/vad.py"),
                    ("koetaba-livekit-agents", "livekit/plugins/koetaba/worker.py"),
                )
            },
            "kernel": platform.release(),
            "python": platform.python_version(),
            "versions": {
                name: version(name)
                for name in (
                    "koetaba",
                    "koetaba-livekit-agents",
                    "livekit",
                    "livekit-agents",
                    "livekit-plugins-silero",
                    "livekit-local-inference",
                    "onnxruntime",
                )
            },
            **metrics,
        }
    finally:
        for p in children:
            if p.is_alive():
                p.kill()
            p.join()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("arm", choices="ABCDEFGH")
    parser.add_argument("calls", type=int, choices=(1, 2, 4, 8, 16, 32, 64))
    parser.add_argument("--cpus", type=int, default=8)
    parser.add_argument("--loops", type=int, default=1)
    parser.add_argument("--warm", type=int, default=8, help="160 ms blocks of silence")
    parser.add_argument("--rate", type=int, choices=(16000, 48000), default=16000)
    parser.add_argument("--batch", type=int, choices=(1, 8), default=8)
    parser.add_argument("--wait-us", type=int, default=0)
    parser.add_argument("--policy", choices=("plugin", "builtin"), default="plugin")
    parser.add_argument("--uvloop", action="store_true")
    parser.add_argument("--job-uvloop", action="store_true")
    parser.add_argument("--trim", choices=["off", "worker", "both"], default="off")
    parser.add_argument("--flush-between", action="store_true")
    parser.add_argument("--turn", choices=["short", "long", "handoff"], default="short")
    parser.add_argument("--owner", action="store_true")
    parser.add_argument("--matrix", type=Path)
    parser.add_argument("--native", type=Path)
    parser.add_argument("--reserve-worker", action="store_true")
    parser.add_argument("--exporters", type=Path)
    parser.add_argument("--data", type=Path, default=Path("/data"))
    args = parser.parse_args()
    if args.native and (
        not args.matrix
        or args.uvloop
        or args.batch != 8
        or args.wait_us != 1800
        or args.reserve_worker
        or args.policy != "builtin"
    ):
        parser.error(
            "Native worker needs builtin policy, matrix, batch 8 and 1800 us on shared CPUs"
        )
    if args.warm < 1 or args.loops < 1:
        parser.error("warm and loops must be positive")
    if args.reserve_worker and (args.cpus < 3 or args.arm != "C"):
        parser.error("CPU reservation requires a shared worker and at least three CPUs")
    if args.arm != "C" and (
        args.uvloop or args.wait_us or args.batch != 8 or args.matrix or args.exporters
    ):
        parser.error("worker tuning requires the shared arm")
    if args.owner and args.arm not in "DGH":
        parser.error("Use --owner only with the bundled or parent SDK arms")
    if args.arm in "GH":
        args.owner = True
    if args.trim != "off" and (not args.owner or args.arm == "G"):
        parser.error("--trim requires a loop worker or its bundled control")
    if args.turn != "short" and (
        args.arm not in "DH"
        or args.rate != 16000
        or args.calls != 1
        or args.flush_between
    ):
        parser.error("Long turns require one D or H call at 16 kHz without a flush")
    if args.flush_between and (
        args.arm not in "DH"
        or args.rate != 16000
        or args.loops < 2
        or args.trim != "off"
    ):
        parser.error("Use D or H, 16 kHz, at least two periods and no heap trimming")
    if args.arm in "FGH":
        args.batch = 1
    if args.arm in ("A", "D", "E", "F", "G", "H"):
        args.policy = "plugin" if args.arm == "A" else "builtin"
    with TemporaryDirectory(dir="/tmp") as folder:
        args.socket = Path(folder) / "vad.sock"
        print(json.dumps(trial(args), separators=(",", ":")))
