"""Measure what it costs to monitor one pool, next to the same load without it.

Every trial is a new process with the same generated PCM, sent in real time.
The numbers cover the encoding of Prometheus text and the work of the
OpenTelemetry SDK. They leave out OTLP encoding, HTTP and any backend.
"""

import argparse
import asyncio
import hashlib
import json
import math
import os
import platform
import random
import re
import resource
import statistics
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from importlib.metadata import version
from pathlib import Path

MODES = {
    "off": "No telemetry",
    "prometheus": "Prometheus with all histograms",
    "opentelemetry": "OpenTelemetry with all histograms, through PoolMetricProducer",
    "meter": "Both. OpenTelemetry records every window through register_opentelemetry",
    "shared": "Both. OpenTelemetry reads the same buckets through PoolMetricProducer",
    "slow": "Like shared, but each OpenTelemetry export blocks for most of the interval",
    "failing": "Like shared, but each OpenTelemetry export fails",
}
PHASES = "queue", "inference", "delivery"
PERIOD = 0.032  # Each call sends one window per period.
WARMUP = 32
# Measured values to summarize, and whether to compare them within each round.
VALUES = {
    "cpu_us_per_window": True,
    "loop_cpu_us_per_window": True,
    "idle_cpu_ms_per_s": False,
    "peak_rss_mib": True,
    "response_p50_ms": False,
    "response_p95_ms": False,
    "response_p99_ms": False,
    "queue_within_20ms": False,
    "sample_age_s": False,
    "registration_cpu_ms": False,
}


@asynccontextmanager
async def monitoring(pool, mode, every):
    """Attach the exporters. Yields CPU ns, the final counts and sample ages."""
    seen = {"cpu": 0, "counts": {}, "ages": []}
    if mode == "off":
        yield seen
        return
    from koetaba.metrics import (
        PoolMonitor,
        PrometheusCollector,
        register_opentelemetry,
    )

    if mode != "opentelemetry":
        from prometheus_client import CollectorRegistry, generate_latest
    if mode != "prometheus":
        from koetaba.otel import PoolMetricProducer
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import (
            MetricExporter,
            MetricExportResult,
            PeriodicExportingMetricReader,
        )

        class Exporter(MetricExporter):
            """Keep what arrived and leave encoding and network out."""

            def export(self, metrics_data, timeout_millis=0, **kwargs):
                found = {
                    metric.name.removeprefix("koetaba.pool."): metric.data.data_points
                    for resource in metrics_data.resource_metrics
                    for scope in resource.scope_metrics
                    for metric in scope.metrics
                }
                seen["ages"].append(found["sample_age"][0].value)
                seen["counts"]["opentelemetry"] = {
                    phase: sum(p.count for p in found.get(phase, ()))
                    for phase in PHASES
                }
                if mode == "slow":
                    time.sleep(0.8 * every)
                return MetricExportResult["FAILURE" if mode == "failing" else "SUCCESS"]

            def force_flush(self, timeout_millis=0):
                return True

            def shutdown(self, timeout_millis=0, **kwargs):
                pass

    start = time.process_time_ns()
    provider = scraper = None
    async with PoolMonitor(pool, name="vad", interval=min(1.0, every)) as monitor:
        if mode != "opentelemetry":
            registry = CollectorRegistry()
            registry.register(PrometheusCollector(monitor))

            def scrape():
                page = generate_latest(registry).decode()
                values = dict(
                    re.findall(
                        r"^koetaba_pool_(\w+)\{[^,]*?\} (\S+)$", page, re.MULTILINE
                    )
                )
                seen["ages"].append(float(values["sample_age_seconds"]))
                seen["counts"]["prometheus"] = {
                    phase: int(float(values.get(f"{phase}_seconds_count", 0)))
                    for phase in PHASES
                }

            async def scrape_often():
                while True:
                    await asyncio.sleep(every)
                    await asyncio.to_thread(scrape)

            scraper = asyncio.create_task(scrape_often())
        if mode != "prometheus":
            producers = () if mode == "meter" else [PoolMetricProducer(monitor)]
            reader = PeriodicExportingMetricReader(
                Exporter(),
                export_interval_millis=1000 * every,
                metric_producers=producers,
            )
            provider = MeterProvider(metric_readers=[reader])
            if mode == "meter":
                register_opentelemetry(provider.get_meter("koetaba"), monitor)
        seen["cpu"] = time.process_time_ns() - start
        yield seen
        # Both backends must end with every window, whatever happened before.
        monitor.refresh()
        if scraper is not None:
            scraper.cancel()
            await asyncio.to_thread(scrape)
        if provider is not None:
            await asyncio.to_thread(provider.shutdown)


async def trial(args):
    """Run one load and return its counters. Raises if any work is missing."""
    from koetaba import VadPool

    generator = random.Random(0)
    audio = [
        [generator.randbytes(1024) for _ in range(WARMUP)] for _ in range(args.calls)
    ]
    windows = round(args.seconds / PERIOD)
    with VadPool(
        runtime_path=args.runtime,
        model_path=args.model,
        telemetry=args.trial != "off",
        max_wait_us=1000,
    ) as pool:
        async with monitoring(pool, args.trial, args.every) as seen:
            streams = [pool.stream() for _ in audio]

            async def call(index, count, start):
                """Send windows when they are due and time them from then on."""
                times, scores = [], []
                for i in range(count):
                    due = start + PERIOD * (i + index / args.calls)
                    await asyncio.sleep(due - time.perf_counter())
                    pcm = audio[index][i % WARMUP]
                    scores.append(await streams[index].score(pcm))
                    times.append(time.perf_counter() - due)
                return times, scores

            async def load(count):
                start = time.perf_counter() + PERIOD
                calls = (call(i, count, start) for i in range(args.calls))
                return await asyncio.gather(*calls)

            await load(WARMUP)
            seen["ages"].clear()
            before, queued = pool.stats(), pool._histograms()
            cpu, loop_cpu = time.process_time_ns(), time.thread_time_ns()
            done = await load(windows)
            cpu = time.process_time_ns() - cpu
            loop_cpu = time.thread_time_ns() - loop_cpu
            after, buckets = pool.stats(), pool._histograms()
            idle = time.process_time_ns()
            await asyncio.sleep(args.idle)
            idle = time.process_time_ns() - idle
    times = sorted(t for call, _ in done for t in call)
    scores = json.dumps([scores for _, scores in done]).encode()
    expected = args.calls * windows
    total = args.calls * (WARMUP + windows)
    complete = (
        after.succeeded - before.succeeded == len(times) == expected
        and after.accepted == after.succeeded == total
        and not after.queue_full
    )
    backends = {"off": 0, "prometheus": 1, "opentelemetry": 1}.get(args.trial, 2)
    if (
        not complete
        or len(seen["counts"]) != backends
        or any(n != total for c in seen["counts"].values() for n in c.values())
    ):
        raise RuntimeError(f"Missing work in {args.trial}: {after} {seen['counts']}")
    within = None
    if args.trial != "off":
        bounds, ((old, *_), *_) = queued
        _, ((new, *_), *_) = buckets
        fast = sum(1 for bound in bounds if bound <= 0.02)
        within = round((sum(new[:fast]) - sum(old[:fast])) / expected, 5)
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    peak *= 1 if sys.platform == "darwin" else 1024
    return {
        "mode": args.trial,
        "windows": expected,
        "batches": after.batches - before.batches,
        "scores_sha256": hashlib.sha256(scores).hexdigest(),
        "cpu_us_per_window": round(cpu / expected / 1000, 3),
        "loop_cpu_us_per_window": round(loop_cpu / expected / 1000, 3),
        "idle_cpu_ms_per_s": round(idle / 1e6 / args.idle, 3),
        "peak_rss_mib": round(peak / 2**20, 1),
        **{
            f"response_p{p}_ms": round(
                1000 * times[math.ceil(p / 100 * len(times)) - 1], 3
            )
            for p in (50, 95, 99)
        },
        "queue_within_20ms": within,
        "sample_age_s": round(max(seen["ages"]), 3) if seen["ages"] else None,
        "registration_cpu_ms": round(seen["cpu"] / 1e6, 3),
        "collections": len(seen["ages"]),
    }


def summarize(runs):
    """Return medians, and changes between runs of one round with their range."""
    rounds = {}
    for run in runs:
        rounds.setdefault(run["round"], {})[run["mode"]] = run
    modes = dict.fromkeys(run["mode"] for run in runs)
    summary = {}
    for mode in modes:
        mine = [r[mode] for r in rounds.values()]
        row = summary[mode] = {"rounds": len(mine)}
        for key, paired in VALUES.items():
            values = [run[key] for run in mine if run[key] is not None]
            row[key] = round(statistics.median(values), 5) if values else None
            for base in ("off", "meter") if paired else ():
                # The old path had both backends. Compare it with nothing less.
                alike = base == "off" or mode in ("shared", "slow", "failing")
                if mode == base or base not in modes or not alike:
                    continue
                changes = sorted(
                    100 * (r[mode][key] / r[base][key] - 1) for r in rounds.values()
                )
                row[f"{key}_vs_{base}_pct"] = [
                    round(value, 1)
                    for value in (statistics.median(changes), changes[0], changes[-1])
                ]
    return summary


def table(summary):
    """Return Markdown lines for the terminal, the documents and CI."""
    heads = [
        "Mode", "CPU µs/window", "vs off", "vs meter", "Event loop µs/window",
        "vs meter", "Idle ms/s", "Peak MiB", "Response p50", "p95", "p99 ms",
        "Queue within 20 ms", "Oldest sample s",
    ]  # fmt: skip
    yield f"| {' | '.join(heads)} |"
    yield "| --- |" + " ---: |" * (len(heads) - 1)
    for mode, row in summary.items():
        changes = (
            "" if values is None else "{:+.1f}% ({:+.1f} to {:+.1f})".format(*values)
            for values in (
                row.get("cpu_us_per_window_vs_off_pct"),
                row.get("cpu_us_per_window_vs_meter_pct"),
                row.get("loop_cpu_us_per_window_vs_meter_pct"),
            )
        )
        within, age = row["queue_within_20ms"], row["sample_age_s"]
        cells = [
            mode, f"{row['cpu_us_per_window']:.1f}", next(changes), next(changes),
            f"{row['loop_cpu_us_per_window']:.1f}", next(changes),
            f"{row['idle_cpu_ms_per_s']:.2f}", f"{row['peak_rss_mib']:.0f}",
            *(f"{row[f'response_p{p}_ms']:.2f}" for p in (50, 95, 99)),
            "" if within is None else f"{100 * within:.2f}%",
            "" if age is None else f"{age:.2f}",
        ]  # fmt: skip
        yield f"| {' | '.join(cells)} |"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runtime", type=Path)
    parser.add_argument("model", type=Path)
    parser.add_argument("--calls", type=int, default=64)
    parser.add_argument("--seconds", type=float, default=10)
    parser.add_argument("--idle", type=float, default=3)
    parser.add_argument("--every", type=float, default=1, help="seconds per collection")
    parser.add_argument("--rounds", type=int, default=7)
    parser.add_argument("--json", type=Path, metavar="FILE", help="save every trial")
    parser.add_argument("--trial", choices=MODES, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.trial:
        print(json.dumps(asyncio.run(trial(args))))
        return
    if min(args.calls, args.seconds, args.idle, args.every, args.rounds) <= 0:
        parser.error("all numbers must be positive")
    runs, modes = [], list(MODES)
    for i in range(args.rounds):
        # Every mode takes every place in the order once in seven rounds.
        for mode in modes[i % len(modes) :] + modes[: i % len(modes)]:
            command = [sys.executable, "-I", __file__, *sys.argv[1:], "--trial", mode]
            done = subprocess.run(command, check=False, capture_output=True, text=True)
            if done.returncode:
                sys.exit(f"{mode} failed in round {i + 1}\n{done.stderr}")
            runs.append({"round": i + 1, **json.loads(done.stdout)})
    if len({run["scores_sha256"] for run in runs}) != 1:
        sys.exit("The modes returned different scores")
    summary = summarize(runs)
    print("\n".join(table(summary)))
    if args.json:
        packages = "koetaba", "prometheus-client", "opentelemetry-sdk"
        report = {
            "system": platform.system(),
            "arch": platform.machine(),
            "cpus": os.cpu_count(),
            "python": platform.python_version(),
            "packages": {name: version(name) for name in packages},
            "runtime_sha256": hashlib.sha256(args.runtime.read_bytes()).hexdigest(),
            "model_sha256": hashlib.sha256(args.model.read_bytes()).hexdigest(),
            "settings": {
                key: getattr(args, key)
                for key in ("calls", "seconds", "idle", "every", "rounds")
            },
            "modes": MODES,
            "summary": summary,
            "runs": runs,
        }
        args.json.write_text(json.dumps(report, indent=1) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
