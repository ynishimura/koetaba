"""Compare one LiveKit Silero per AgentSession process with one shared worker."""

import argparse
import asyncio
import hashlib
import json
import math
import platform
import subprocess
import sys
import time
from contextlib import AsyncExitStack, asynccontextmanager
from importlib.metadata import distribution, version
from pathlib import Path
from tempfile import TemporaryDirectory

import psutil

FIXTURE = Path(__file__).resolve().parents[2] / "benchmarks/pipecat/.audio/out.raw"


def summarize(jobs, cpu, rss, uss):
    latency = sorted(t for job in jobs for t in job["latency_ms"])
    if not latency or not len(cpu) == len(rss) == len(uss):
        raise ValueError("Incomplete process samples")
    for job in jobs:
        turns = len(job["transitions"]) // 2
        if (
            not turns
            or len(job["latency_ms"]) != len(job["speaking"])
            or job["states"] != ["speaking", "listening"] * turns
            or [name for name, _ in job["transitions"]]
            != ["START_OF_SPEECH", "END_OF_SPEECH"] * turns
        ):
            raise ValueError("Incomplete speech or inference results")
    return {
        "jobs": jobs,
        "windows": len(latency),
        "process_cpu_seconds": cpu,
        "process_rss_bytes": rss,
        "process_uss_bytes": uss,
        "uss_bytes": sum(uss),
        "cpu_seconds": sum(cpu),
        "rss_bytes": sum(rss),
        "p50_ms": latency[math.ceil(len(latency) * 0.50) - 1],
        "p99_ms": latency[math.ceil(len(latency) * 0.99) - 1],
        "over_32ms": sum(t > 32 for t in latency),
    }


def compare(stock, shared):
    if (
        len(stock["process_cpu_seconds"]) != len(stock["jobs"])
        or len(shared["process_cpu_seconds"]) != len(shared["jobs"]) + 1
    ):
        raise ValueError("Expected all jobs and one extra worker in the shared trial")
    for a, b in zip(stock["jobs"], shared["jobs"], strict=True):
        for field in ("pcm_sha256", "speaking", "transitions", "states"):
            if a[field] != b[field]:
                raise ValueError(f"Different {field} for the same job")
    return {
        "cpu_saved_pct": 100 * (1 - shared["cpu_seconds"] / stock["cpu_seconds"]),
        "rss_saved_pct": 100 * (1 - shared["rss_bytes"] / stock["rss_bytes"]),
        "uss_saved_pct": 100 * (1 - shared["uss_bytes"] / stock["uss_bytes"]),
        "p99_delta_ms": shared["p99_ms"] - stock["p99_ms"],
    }


def sample(**extra):
    # Take the sample inside each process for macOS. Keep all processes
    # alive until the last sample so exits cannot change shared page counts.
    if sys.stdin.readline() != "sample\n":
        raise RuntimeError("Lost controller")
    info = psutil.Process().memory_full_info()
    print(json.dumps(dict(rss=info.rss, uss=info.uss, **extra)), flush=True)
    if sys.stdin.readline() != "report\n":
        raise RuntimeError("Lost controller")


async def worker(socket, model, count, wait_us):
    from koetaba import VadPool
    from koetaba.shared import serve

    with VadPool(model_path=model, max_wait_us=wait_us) as pool:
        await pool.stream().score(bytes(1024))
        async with serve(socket, pool, max_clients=count):
            print("ready", flush=True)
            if await asyncio.to_thread(sys.stdin.readline) != "done\n":
                raise RuntimeError("Lost controller")
            sample(stats=pool.stats()._asdict())


async def job(socket, audio, index, count, loops):
    from livekit import rtc
    from livekit.agents import Agent, AgentSession, io, vad

    done = asyncio.get_running_loop().create_future()
    start = asyncio.get_running_loop().create_future()
    latency, speaking, transitions, states = [], [], [], []
    # Shift the utterance within a fixed period so histories differ between jobs.
    clip = Path(audio).read_bytes()
    lead = 320 * (index % 40)
    pcm = (bytes(lead) + clip + bytes(48000 - lead)) * loops
    windows = len(pcm) // 1024
    phase = 0.032 * index / count

    class Input(io.AudioInput):
        offset = 0

        async def __anext__(self):
            if self.offset == len(pcm):
                raise StopAsyncIteration
            self.offset += 320
            due = await start + phase + self.offset / 32000
            await asyncio.sleep(due - time.perf_counter())
            return rtc.AudioFrame(pcm[self.offset - 320 : self.offset], 16000, 1, 160)

    # Observe the same iterator the session reads. Measure from the scheduled
    # arrival of the 10 ms packet completing each 32 ms inference window.
    class Events:
        def __init__(self, stream):
            self.stream = stream
            self.push_frame = stream.push_frame
            self.flush = stream.flush
            self.aclose = stream.aclose

        async def __aiter__(self):
            async for event in self.stream:
                if event.type == vad.VADEventType.INFERENCE_DONE:
                    if event.samples_index != (len(latency) + 1) * 512:
                        raise ValueError("Missing or reordered inference")
                    due = (
                        start.result()
                        + phase
                        + math.ceil(event.samples_index / 160) / 100
                    )
                    latency.append(round((time.perf_counter() - due) * 1000, 3))
                    speaking.append(event.speaking)
                else:
                    transitions.append([event.type.name, event.samples_index])
                yield event
                if len(latency) == windows and not done.done():
                    done.set_result(None)

    class Observed(vad.VAD):
        def stream(self):
            return Events(detector.stream())

    if socket == "-":
        from livekit.plugins import silero

        detector = silero.VAD.load()
    else:
        from livekit.plugins.koetaba import KoetabaVAD

        detector = KoetabaVAD.shared(socket, on_error=done.set_exception)

    session = AgentSession(
        vad=Observed(capabilities=detector.capabilities),
        turn_handling={"turn_detection": "manual"},
    )
    session.input.audio = Input(label="synthetic")
    session.on("user_state_changed", lambda event: states.append(event.new_state))
    try:
        await session.start(agent=Agent(instructions="Listen."), record=False)
        print("ready", flush=True)
        start.set_result(float(await asyncio.to_thread(sys.stdin.readline)))
        await done
        if states != ["speaking", "listening"] * loops or len(latency) != windows:
            raise ValueError(f"Incomplete session: {states}, {len(latency)}/{windows}")
        print("done", flush=True)
        sample()
        print(
            json.dumps(
                {
                    "pcm_sha256": hashlib.sha256(pcm).hexdigest(),
                    "speaking": speaking,
                    "transitions": transitions,
                    "states": states,
                    "latency_ms": latency,
                }
            )
        )
    finally:
        await session.aclose()


@asynccontextmanager
async def process(*args):
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        *args,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    try:
        yield child
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()


async def expect(child, message):
    line = await child.stdout.readline()
    if line.strip() != message:
        raise RuntimeError(f"Expected {message!r} from job {child.pid}, got {line!r}")


async def trial(args, audio, socket, model):
    async with AsyncExitStack() as stack:
        children = []
        if socket:
            server = await stack.enter_async_context(
                process(
                    __file__,
                    "--worker",
                    socket,
                    model,
                    str(args.jobs),
                    str(args.wait_us),
                )
            )
            await expect(server, b"ready")
            children.append(server)
        jobs = []
        for i in range(args.jobs):
            child = await stack.enter_async_context(
                process(
                    __file__,
                    "--job",
                    socket or "-",
                    audio,
                    str(i),
                    str(args.jobs),
                    str(args.loops),
                )
            )
            jobs.append(child)
            children.append(child)
        await asyncio.gather(*(expect(p, b"ready") for p in jobs))
        processes = [psutil.Process(p.pid) for p in children]

        def cpu(p):
            t = p.cpu_times()
            return t.user + t.system

        before = [cpu(p) for p in processes]
        start = time.perf_counter() + 0.25
        for p in jobs:
            p.stdin.write(f"{start}\n".encode())
        await asyncio.gather(*(expect(p, b"done") for p in jobs))
        used = [cpu(p) - t for p, t in zip(processes, before, strict=True)]
        if socket:
            server.stdin.write(b"done\n")
        for p in children:
            p.stdin.write(b"sample\n")
        samples = [json.loads(await p.stdout.readline()) for p in children]
        results = await asyncio.gather(*(p.communicate(b"report\n") for p in children))
        if any(p.returncode for p in children):
            raise RuntimeError("Process failed during shutdown")
        reports = [json.loads(out) for out, _ in results[-len(jobs) :]]
        row = summarize(
            reports, used, [m["rss"] for m in samples], [m["uss"] for m in samples]
        )
        if socket:
            stats = row["worker"] = samples[0]["stats"]
            if stats["succeeded"] != row["windows"] + 1 or stats["inflight"]:
                raise RuntimeError(f"Unexpected worker results: {stats}")
        return row


def fixture():
    # Convert once for all jobs. A period ends on both 10 and 32 ms boundaries.
    return subprocess.check_output(
        [
            "ffmpeg",
            "-nostdin",
            "-loglevel",
            "error",
            "-f",
            "s16le",
            "-ar",
            "24000",
            "-ac",
            "1",
            "-i",
            FIXTURE,
            "-ar",
            "16000",
            "-f",
            "s16le",
            "pipe:1",
        ]
    )


async def run(args):
    clip = fixture()
    model = distribution("livekit-plugins-silero").locate_file(
        "livekit/plugins/silero/resources/silero_vad.onnx"
    )
    report = {
        "platform": platform.platform(),
        "python": platform.python_version(),
        "versions": {
            p: version(p)
            for p in (
                "koetaba",
                "koetaba-livekit-agents",
                "livekit",
                "livekit-agents",
                "livekit-plugins-silero",
                "onnxruntime",
            )
        },
        "model_sha256": hashlib.sha256(model.read_bytes()).hexdigest(),
        "script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "code_sha256": {
            name: hashlib.sha256(
                distribution(package).locate_file(name).read_bytes()
            ).hexdigest()
            for package, name in (
                ("koetaba", "koetaba/__init__.py"),
                ("koetaba", "koetaba/_pool.py"),
                ("koetaba", "koetaba/_wire.py"),
                ("koetaba", "koetaba/shared.py"),
                ("koetaba-livekit-agents", "livekit/plugins/koetaba/__init__.py"),
                ("koetaba-livekit-agents", "livekit/plugins/koetaba/vad.py"),
            )
        },
        "settings": vars(args),
        "pairs": [],
    }
    with TemporaryDirectory(dir="/tmp") as directory:
        audio = Path(directory) / "clip.raw"
        audio.write_bytes(clip + bytes(-(len(clip) + 48000) % 5120))
        socket = Path(directory) / "vad.sock"
        for i in range(args.pairs):
            order = ["stock", "shared"] if i % 2 == 0 else ["shared", "stock"]
            pair = {"order": order}
            for mode in order:
                async with asyncio.timeout(
                    120 + args.loops * (audio.stat().st_size / 32000 + 1.5)
                ):
                    pair[mode] = await trial(
                        args, audio, socket if mode == "shared" else None, model
                    )
            pair.update(compare(pair["stock"], pair["shared"]))
            report["pairs"].append(pair)
    print(json.dumps(report))


if __name__ == "__main__":
    if sys.argv[1:2] == ["--job"]:
        asyncio.run(job(*sys.argv[2:4], *map(int, sys.argv[4:])))
    elif sys.argv[1:2] == ["--worker"]:
        asyncio.run(worker(*sys.argv[2:4], *map(int, sys.argv[4:])))
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--jobs", type=int, default=4)
        parser.add_argument("--pairs", type=int, default=2)
        parser.add_argument("--loops", type=int, default=3)
        parser.add_argument("--wait-us", type=int, default=0)
        options = parser.parse_args()
        if min(options.jobs, options.pairs, options.loops) < 1 or options.wait_us < 0:
            parser.error(
                "jobs, pairs and loops must be positive and wait-us non-negative"
            )
        asyncio.run(run(options))
