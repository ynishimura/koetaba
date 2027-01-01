"""Compare Koetaba with stock Pipecat on this machine. See docs/benchmarks.md."""

import argparse
import asyncio
import base64
import hashlib
import json
import os
import platform
import re
import sys
import tempfile
from array import array
from importlib.resources import files
from importlib.util import find_spec
from pathlib import Path

from .. import __version__
from .._doctor import MODELS, host, installed, supported
from .audio import little_endian, speech
from .report import document, html, plural, read, text, write
from .summary import BUDGET_MS, STOCK, percentile

INTERVAL = 0.020
STARTUP_SECONDS = 60
# Earlier versions return the audio of several packets at once, so there is no
# reply to each packet that could be timed.
PIPECAT = ">=1.16"


class Failed(Exception):
    pass


def policy(name):
    """Turn a policy name into the VadPool options that it stands for."""
    if name == "ready":
        return {"max_batch_size": 8, "max_wait_us": 0}
    if name == "native":
        return {"max_batch_size": 8, "max_wait_us": 0, "backend": "native"}
    if name == "single":
        return {"max_batch_size": 1, "max_wait_us": 0}
    if wait := re.fullmatch(r"wait([1-9]\d{0,5})us", name):
        return {"max_batch_size": 8, "max_wait_us": int(wait[1])}
    if (budget := re.fullmatch(r"budget([1-9]\d?)ms", name)) and int(budget[1]) <= 32:
        return {"max_batch_size": 8, "latency_budget_ms": int(budget[1])}
    raise argparse.ArgumentTypeError(
        f"{name} is not a policy. Use ready, native, single, a wait such as wait1000us "
        "or a latency budget such as budget10ms"
    )


class Child:
    """One process of a trial, whose output is one JSON message per line."""

    async def start(self, role, config):
        self.role = role
        self.log = tempfile.TemporaryFile()  # noqa: SIM115 - closed in stop()
        self.process = await asyncio.create_subprocess_exec(
            sys.executable, "-P", "-m", __name__, role, json.dumps(config),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=self.log, limit=2**28,
        )  # fmt: skip
        return self

    async def receive(self):
        line = await self.process.stdout.readline()
        if not line:
            raise Failed(f"the {self.role} process stopped")
        return json.loads(line)

    def reason(self):
        self.log.seek(0)
        lines = self.log.read().decode(errors="replace").strip().splitlines()
        return lines[-1] if lines else ""

    async def stop(self):
        if self.process.returncode is None:
            self.process.kill()
        # wait() returns before the pipes are closed, which Windows reports.
        await self.process.communicate(b"")
        self.log.close()


async def trial(calls, processes, frames, mode, *, sample_rate=16000):
    """Replay calls against fresh server processes and return the counters."""
    record = {"calls": calls, "processes": processes, "frames": frames, "mode": mode}
    engine = {"engine": "stock"} if mode == STOCK else {"engine": "koetaba"}
    if mode != STOCK:
        engine |= policy(mode)
    engine["sample_rate"] = sample_rate
    limit = round(STARTUP_SECONDS + 4 * frames * INTERVAL)
    children = []
    try:
        async with asyncio.timeout(limit):
            for i in range(processes):
                indexes = list(range(i, calls, processes))
                config = {"indexes": indexes, "frames": frames, **engine}
                children.append(await Child().start("server", config))
            servers = list(children)
            ports = [(await server.receive())["port"] for server in servers]
            config = {"ports": ports, "calls": calls, "frames": frames}
            children.append(await Child().start("traffic", config))
            record |= await children[-1].receive()
            return record | merge([await server.receive() for server in servers])
    except TimeoutError:
        return record | {"error": f"did not finish within {limit} seconds"}
    except Failed as failed:
        reasons = [reason for child in children if (reason := child.reason())]
        return record | {"error": ": ".join([str(failed), *reasons[:1]])}
    finally:
        await asyncio.gather(*(child.stop() for child in children))


def merge(servers):
    """Add up the servers of one trial. Percentiles need the raw samples."""
    delays = array("I")
    for server in servers:
        delays.frombytes(base64.b64decode(server["delays_us"]))
    delays = [delay / 1000 for delay in sorted(delays)]
    peaks = [server["peak_rss"] for server in servers]
    return {
        "elapsed_ns": max(server["elapsed_ns"] for server in servers),
        "cpu_ns": sum(server["cpu_ns"] for server in servers),
        "peak_rss": None if None in peaks else sum(peaks),
        "windows": sum(server["windows"] for server in servers),
        "batches": sum(server["batches"] for server in servers),
        "states": {k: v for server in servers for k, v in server["states"].items()},
        "pipeline_p50_ms": percentile(delays, 50),
        "pipeline_p95_ms": percentile(delays, 95),
        "pipeline_p99_ms": percentile(delays, 99),
    }


async def compare(loads, modes, frames, rounds, progress, sample_rate=16000):
    trials = []
    for pair in range(1, rounds + 1):
        # Reverse the loads and rotate the modes so that a slow moment of the
        # machine does not always meet the same trial.
        for calls, processes in loads if pair % 2 else reversed(loads):
            first = (pair - 1) % len(modes)
            for mode in modes[first:] + modes[:first]:
                progress(len(trials) + 1, calls, processes, mode)
                record = await trial(
                    calls, processes, frames, mode, sample_rate=sample_rate
                )
                trials.append(record | {"pair": pair, "order": len(trials) + 1})
    return trials


def counts(text):
    try:
        values = [int(value) for value in text.split(",")]
    except ValueError:
        values = []
    if not values or min(values) < 1 or len(set(values)) != len(values):
        raise argparse.ArgumentTypeError("use positive whole numbers such as 1,8,32")
    return values


def policies(text):
    names = text.split(",")
    for name in names:
        policy(name)
    if len(set(names)) != len(names):
        raise argparse.ArgumentTypeError("name each policy once")
    return names


def positive(kind):
    def convert(text):
        value = kind(text)
        if not 0 < value < float("inf"):
            raise ValueError
        return value

    convert.__name__ = f"positive {kind.__name__}"
    return convert


def add_arguments(parser):
    parser.add_argument(
        "--profile", choices=("pipecat", "livekit"), default="pipecat",
        help="livekit compares detectors for LiveKit Agents jobs on Linux "
        "(default: pipecat)",
    )  # fmt: skip
    parser.add_argument(
        "--calls", type=counts, default=[1, 8, 16, 32],
        help="simultaneous calls to compare (default: 1,8,16,32)",
    )  # fmt: skip
    parser.add_argument(
        "--processes", type=counts, default=[1],
        help="server processes that share the calls (default: 1)",
    )  # fmt: skip
    parser.add_argument(
        "--policies", type=policies, default=["ready"],
        help="ready scores what is waiting, native does so without ONNX Runtime, "
        "single takes one window at a time, and wait1000us waits up to 1000 us "
        "for more (default: ready)",
    )  # fmt: skip
    parser.add_argument(
        "--seconds", type=positive(float), default=5.0,
        help="audio per call in each trial (default: 5)",
    )  # fmt: skip
    parser.add_argument(
        "--rounds", type=positive(int), default=3,
        help="trials of each configuration (default: 3)",
    )  # fmt: skip
    parser.add_argument(
        "--sample-rate", type=int, choices=(8000, 16000), default=16000,
        help="rate at which both engines hear the calls (default: 16000)",
    )  # fmt: skip
    parser.add_argument(
        "--smoke", action="store_true",
        help="only check that both engines agree on two calls, without timings",
    )  # fmt: skip
    parser.add_argument("--json", type=Path, metavar="FILE", help="save every trial")
    parser.add_argument("--html", type=Path, metavar="FILE", help="save a report")
    parser.add_argument(
        "--from", type=Path, metavar="FILE", dest="saved",
        help="show the trials saved with --json instead of running new ones",
    )  # fmt: skip


def fixture():
    digest = hashlib.sha256(little_endian(speech())).hexdigest()
    return {"description": "Generated speech", "sha256": digest}


def environment():
    """Describe the machine and the software without naming either's owner."""
    model = files("pipecat.audio.vad.data") / "silero_vad.onnx"
    digest = hashlib.sha256(model.read_bytes()).hexdigest()
    python = f"{platform.python_implementation()} {platform.python_version()}"
    return {
        "koetaba": __version__,
        "pipecat-ai": installed("pipecat-ai"),
        "onnxruntime": installed("onnxruntime"),
        "Python": python,
        "Platform": host(),
        "CPUs": os.cpu_count(),
        "Model": f"Silero {MODELS.get(digest, 'of an untested version')}, SHA-256 {digest}",
    }


def show(report, args):
    """Print a report and write the files that were asked for."""
    for line in text(report):
        print(line)
    if args.json:
        write(args.json, report)
    if args.html:
        args.html.write_text(html(report), encoding="utf-8")
    return int(any(row["problems"] for row in report["summary"]))


def main(args):
    for path in filter(None, (args.json, args.html)):
        # Notice this now and not after all trials.
        if path.is_dir() or not path.absolute().parent.is_dir():
            print(f"Cannot write {path}", file=sys.stderr)
            return 2
    if args.profile == "livekit":
        if (args.processes, args.policies, args.sample_rate) != ([1], ["ready"], 16000):
            print("The LiveKit profile has a process per call, 16 kHz audio and no "
                  "--policies", file=sys.stderr)  # fmt: skip
            return 2
        if find_spec("livekit") is None or find_spec("livekit.plugins.koetaba") is None:
            print('Install "koetaba-livekit-agents[silero]" to compare LiveKit jobs',
                  file=sys.stderr)  # fmt: skip
            return 1
        from livekit.plugins.koetaba import _replay

        return _replay.main(args)
    if args.saved:
        try:
            return show(read(args.saved), args)
        except (OSError, ValueError) as exc:
            print(exc, file=sys.stderr)
            return 2
    if find_spec("pipecat") is None or find_spec("onnxruntime") is None:
        print('Install "koetaba[pipecat]" to compare with Pipecat', file=sys.stderr)
        return 1
    pipecat = installed("pipecat-ai")
    if not supported(pipecat, PIPECAT):
        print(f"The benchmark needs Pipecat{PIPECAT}, not {pipecat}", file=sys.stderr)
        return 1
    if args.smoke:
        args.calls, args.processes, args.policies = [2], [1], ["ready"]
        args.seconds, args.rounds = 3.2, 1
    frames = round(args.seconds / INTERVAL)
    loads = [(c, p) for c in args.calls for p in args.processes if p <= c]
    if frames < 2 or not loads:
        print("Nothing to compare: use at least 0.04 seconds and as many calls "
              "as processes", file=sys.stderr)  # fmt: skip
        return 2
    modes = [STOCK, *args.policies]
    total = len(loads) * len(modes) * args.rounds
    machine, audio = environment(), fixture()
    print(", ".join(f"{k} {v}" for k, v in machine.items()))
    print(
        f"Generated speech, SHA-256 {audio['sha256']}, heard at {args.sample_rate} Hz"
    )
    minutes = total * (args.seconds + 4) / 60
    print(f"{total} trials, about {minutes:.1f} minutes")

    def progress(done, calls, processes, mode):
        if sys.stderr.isatty():
            line = f"Trial {done} of {total}: {plural(calls, 'call')}, {mode}"
            print(f"\r{line:<60}", end="", file=sys.stderr, flush=True)

    try:
        trials = asyncio.run(
            compare(loads, modes, frames, args.rounds, progress, args.sample_rate)
        )
    except KeyboardInterrupt:
        print("\nStopped", file=sys.stderr)
        return 130
    finally:
        if sys.stderr.isatty():
            print("\r" + " " * 60 + "\r", end="", file=sys.stderr)
    settings = {
        "calls": args.calls,
        "processes": args.processes,
        "policies": {name: policy(name) for name in args.policies},
        "seconds": args.seconds,
        "rounds": args.rounds,
        "sample_rate": args.sample_rate,
        "smoke": args.smoke,
        "budget_ms": BUDGET_MS,
    }
    return show(document(machine, audio, settings, trials), args)
