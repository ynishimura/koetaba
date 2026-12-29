"""Paired real-model microbenchmark. No network, audio files or load claims."""

import argparse
import asyncio
import hashlib
import json
import math
import platform
import statistics
import time
from importlib.metadata import version
from pathlib import Path

from koetaba import VadPool
from koetaba.metrics import PoolMonitor, PrometheusCollector, register_opentelemetry
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from prometheus_client import CollectorRegistry, generate_latest

MODES = ("off", "sampled", "prometheus", "aggregate", "both")
WARMUP = 32
STREAMS = 8


async def measure(args, mode):
    pcm = [bytes([i * 7, i]) * 512 for i in range(STREAMS)]
    durations = []
    outputs = []
    registry = CollectorRegistry()
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    try:
        with VadPool(
            runtime_path=args.runtime,
            model_path=args.model,
            telemetry=mode in ("prometheus", "aggregate", "both"),
            max_wait_us=1000,
        ) as pool:
            calls = list(zip([pool.stream() for _ in pcm], pcm, strict=True))
            if mode != "off":
                monitor = PoolMonitor(pool, name="benchmark")
                registry.register(PrometheusCollector(monitor))
                if mode in ("aggregate", "both"):
                    register_opentelemetry(
                        provider.get_meter("koetaba-benchmark"),
                        monitor,
                        latency=mode == "both",
                    )

            def scrape():
                generate_latest(registry)
                if mode in ("aggregate", "both"):
                    reader.get_metrics_data()

            for _ in range(WARMUP):
                await asyncio.gather(*(s.score(x) for s, x in calls))
            if mode != "off":
                monitor.refresh()
                await asyncio.to_thread(scrape)
            prior = pool.stats()
            cpu = time.process_time_ns()
            start = time.perf_counter_ns()
            for wave in range(1, args.waves + 1):
                before = time.perf_counter_ns()
                scores = await asyncio.gather(*(s.score(x) for s, x in calls))
                durations.append(time.perf_counter_ns() - before)
                outputs.extend(scores)
                if mode != "off" and wave % args.every == 0:
                    monitor.refresh()
                    await asyncio.to_thread(scrape)
            elapsed = time.perf_counter_ns() - start
            cpu = time.process_time_ns() - cpu
            after = pool.stats()
            expected = STREAMS * args.waves
            if not (
                after.accepted - prior.accepted
                == after.succeeded - prior.succeeded
                == expected
                and after.inflight
                == after.cancelled
                == after.queue_full
                == after.inference_errors
                == 0
                and len(outputs) == expected
            ):
                raise RuntimeError("Incomplete or failed work")
            return {
                "mode": mode,
                "windows": expected,
                "batches": after.batches - prior.batches,
                "cpu_us_per_window": round(cpu / expected / 1000, 3),
                "windows_per_second": round(expected * 1e9 / elapsed, 1),
                "wave_p99_ms": round(
                    sorted(durations)[math.ceil(0.99 * len(durations)) - 1] / 1e6, 4
                ),
            }, outputs
    finally:
        provider.shutdown()


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runtime", type=Path)
    parser.add_argument("model", type=Path)
    parser.add_argument("--waves", type=int, default=1000)
    parser.add_argument("--rounds", type=int, default=10)
    parser.add_argument("--every", type=int, default=250, help="scrape every N waves")
    args = parser.parse_args()
    if min(args.waves, args.rounds, args.every) < 1 or args.waves % args.every:
        parser.error("positive counts and a whole number of scrape intervals required")
    rows = []
    reference = None
    max_delta = 0
    for i in range(args.rounds):
        # Rotate the baseline and all monitoring configurations.
        offset = i % len(MODES)
        for mode in MODES[offset:] + MODES[:offset]:
            row, scores = await measure(args, mode)
            if reference is None:
                reference = scores
            delta = max(abs(a - b) for a, b in zip(reference, scores, strict=True))
            if not math.isfinite(delta) or delta > 1e-6:
                raise RuntimeError("Different VAD results")
            max_delta = max(max_delta, delta)
            rows.append({"round": i + 1, **row})
    summary = {}
    for mode in MODES:
        summary[mode] = {
            key: round(statistics.median(r[key] for r in rows if r["mode"] == mode), 4)
            for key in ("cpu_us_per_window", "windows_per_second", "wave_p99_ms")
        }
    baseline = [r["cpu_us_per_window"] for r in rows if r["mode"] == "off"]
    for mode, values in summary.items():
        trials = [r["cpu_us_per_window"] for r in rows if r["mode"] == mode]
        values["paired_cpu_change_pct"] = round(
            statistics.median(
                (measured / base - 1) * 100
                for measured, base in zip(trials, baseline, strict=True)
            ),
            2,
        )
        values["cpu_change_pct"] = round(
            (values["cpu_us_per_window"] / summary["off"]["cpu_us_per_window"] - 1)
            * 100,
            2,
        )
    print(
        json.dumps(
            {
                "system": platform.system(),
                "arch": platform.machine(),
                "python": platform.python_version(),
                "packages": {
                    p: version(p)
                    for p in ("koetaba", "prometheus-client", "opentelemetry-sdk")
                },
                "runtime_sha256": hashlib.sha256(args.runtime.read_bytes()).hexdigest(),
                "model_sha256": hashlib.sha256(args.model.read_bytes()).hexdigest(),
                "streams": STREAMS,
                "warmup_waves": WARMUP,
                "waves": args.waves,
                "scrape_every": args.every,
                "rounds": args.rounds,
                "max_score_delta": max_delta,
                "medians": summary,
                "runs": rows,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    asyncio.run(main())
