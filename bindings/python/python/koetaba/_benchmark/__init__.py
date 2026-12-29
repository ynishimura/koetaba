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
from importlib.util import find_spec

from .. import __version__
from .._doctor import host, installed, supported
from .audio import little_endian, speech
from .summary import BUDGET_MS, PERCENTILES, STAGES, STOCK, percentile, summarize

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
    if name == "single":
        return {"max_batch_size": 1, "max_wait_us": 0}
    if wait := re.fullmatch(r"wait([1-9]\d{0,5})us", name):
        return {"max_batch_size": 8, "max_wait_us": int(wait[1])}
    raise argparse.ArgumentTypeError(
        f"{name} is not a policy. Use ready, single or a wait such as wait1000us"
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
                trials.append(record | {"pair": pair})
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
        "--calls", type=counts, default=[1, 8, 16, 32],
        help="simultaneous calls to compare (default: 1,8,16,32)",
    )  # fmt: skip
    parser.add_argument(
        "--processes", type=counts, default=[1],
        help="server processes that share the calls (default: 1)",
    )  # fmt: skip
    parser.add_argument(
        "--policies", type=policies, default=["ready"],
        help="ready scores what is waiting, single one window at a time, and "
        "wait1000us waits up to 1000 us for more (default: ready)",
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


def plural(count, noun, ending="s"):
    return f"{count} {noun}{ending if count != 1 else ''}"


def text(value, form, unit=""):
    return "-" if value is None else format(value, form) + unit


def cost(row):
    cells = [text(row["cpu_seconds"], ".2f"), text(row["cores"], ".2f"), "", ""]
    memory = [text(row["peak_rss_mib"], ".0f"), ""]
    if "cpu_saved_percent" in row:
        low, high = row["cpu_saved_range"]
        cells[2:] = text(row["cpu_saved_percent"], ".1f", "%"), f"{low} to {high}"
        memory[1] = text(row["rss_saved_percent"], ".0f", "%")
    return [*cells, *memory, str(row["windows"]), text(row["mean_batch"], ".2f")]


def latency(row):
    keys = [f"{stage}_{p}_ms" for stage in STAGES for p in PERCENTILES]
    return [*(text(row[key], ".2f") for key in keys), str(row["replies_over_20ms"])]


def lay_out(heads, cells):
    """Align the first three columns, which name the trial, and the numbers."""
    lines = [heads, *cells]
    widths = [max(map(len, column)) for column in zip(*lines, strict=True)]
    for line in lines:
        yield "  ".join(
            cell.ljust(width) if i == 2 else cell.rjust(width)
            for i, (cell, width) in enumerate(zip(line, widths, strict=True))
        )


def report(rows, rounds):
    """Return the lines to print. A row with a problem shows only the reason."""

    def name(row):
        return [str(row["calls"]), str(row["processes"]), row["mode"]]

    valid = [row for row in rows if not row["problems"]]
    trial = ["Calls", "Processes", "Mode"]
    if valid:
        yield f"Server CPU and memory, median of {plural(rounds, 'round')}"
        heads = ["CPU s", "Cores", "CPU saved", "Range %", "Peak MiB", "Saved"]
        heads += ["Windows", "Batch"]
        yield from lay_out(trial + heads, [name(row) + cost(row) for row in valid])
        yield ""
        yield f"Latency in ms, median of {plural(rounds, 'round')}"
        heads = ["Reply p50", "p95", "p99", "Pipeline p50", "p95", "p99"]
        heads.append(f"Over {BUDGET_MS} ms")
        yield from lay_out(trial + heads, [name(row) + latency(row) for row in valid])
        yield ""
    for row in rows:
        for reason in row["problems"]:
            calls = plural(row["calls"], "call")
            processes = plural(row["processes"], "process", "es")
            yield f"No result for {calls}, {processes}, {row['mode']}: {reason}"


def speech_sha256():
    return hashlib.sha256(little_endian(speech())).hexdigest()


def environment():
    packages = ("pipecat-ai", "onnxruntime")
    versions = ", ".join(f"{name} {installed(name)}" for name in packages)
    python = f"{platform.python_implementation()} {platform.python_version()}"
    return (
        f"koetaba {__version__}, {versions}, {python}, {host()}, {os.cpu_count()} CPUs"
    )


def main(args):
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
    print(environment())
    print(
        f"Generated speech, SHA-256 {speech_sha256()}, heard at {args.sample_rate} Hz"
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
    rows = summarize(trials)
    failed = any(row["problems"] for row in rows)
    if args.smoke:
        # Two short trials say nothing about speed.
        rows = [row for row in rows if row["problems"]]
    for line in report(rows, args.rounds):
        print(line)
    if not failed:
        decisions = sum(t["calls"] * frames for t in trials if t["mode"] != STOCK)
        print(f"OK  all {decisions} speech decisions match stock Pipecat")
    return int(failed)
