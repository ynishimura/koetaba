"""Observe an installed wheel using both real exporters and synthetic PCM."""

import asyncio
import contextlib
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from koetaba import PoolClosed, QueueFull, VadPool
from koetaba.metrics import PoolMonitor, PrometheusCollector, register_opentelemetry
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from prometheus_client import CollectorRegistry, generate_latest
from prometheus_client.parser import text_string_to_metric_families


async def check_mode(runtime, model, use_reader, telemetry, latency):
    registry = CollectorRegistry(auto_describe=True)
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    try:
        with VadPool(
            runtime_path=runtime,
            model_path=model,
            use_reader=use_reader,
            telemetry=telemetry,
            max_wait_us=1000,
        ) as pool:
            async with PoolMonitor(pool, name="test", interval=0.01) as monitor:
                collector = PrometheusCollector(monitor)
                registry.register(collector)
                register_opentelemetry(
                    provider.get_meter("koetaba-check"), monitor, latency=latency
                )
                a, b = pool.stream(), pool.stream()
                await asyncio.gather(a.score(bytes(1024)), b.score(bytes(1024)))
                monitor.refresh()
                # Both libraries collect from threads outside the owning loop.
                prometheus = (
                    await asyncio.to_thread(generate_latest, registry)
                ).decode()
                assert (
                    'koetaba_pool_succeeded_windows_total{pool="test"} 2.0'
                    in prometheus
                )
                assert 'koetaba_pool_queued_windows{pool="test"} 0.0' in prometheus
                assert 'koetaba_pool_monitor_active{pool="test"} 1.0' in prometheus
                data = await asyncio.to_thread(reader.get_metrics_data)
                found = {
                    item.name: item
                    for resource in data.resource_metrics
                    for scope in resource.scope_metrics
                    for item in scope.metrics
                }
                windows = found["koetaba.pool.windows"].data
                assert windows.is_monotonic
                point = windows.data_points[0]
                assert point.value == 2 and point.attributes == {"koetaba.pool": "test"}
                assert (
                    found["koetaba.pool.active_streams"].data.data_points[0].value == 2
                )
                assert (
                    found["koetaba.pool.accepted_windows"].data.data_points[0].value
                    == 2
                )
                for phase in ("queue", "inference", "delivery"):
                    key = f"koetaba.pool.{phase}"
                    prefix = f"koetaba_pool_{phase}_seconds"
                    if telemetry:
                        assert f'{prefix}_count{{pool="test"}} 2.0' in prometheus
                        if not latency:
                            assert key not in found
                            continue
                        point = found[key].data.data_points[0]
                        assert point.count == sum(point.bucket_counts) == 2
                        assert point.sum >= 0 and found[key].unit == "s"
                        assert point.attributes == {"koetaba.pool": "test"}
                    else:
                        assert key not in found and prefix not in prometheus
                del a, b
                await asyncio.sleep(0)
                assert pool.stats().active_streams == 0
                task = asyncio.create_task(pool.stream().score(bytes(1024)))
                await asyncio.sleep(0)
                assert pool.stats().inflight == 1
                pool.close()

                (outcome,) = await asyncio.gather(task, return_exceptions=True)
                assert isinstance(outcome, PoolClosed)
                final = pool.stats()
                assert (
                    final.accepted
                    == final.succeeded
                    + final.inference_errors
                    + final.cancelled
                    + final.inflight
                    == 3
                )
                assert final.active_streams == 0 and final.cancelled == 1
                monitor.refresh()
                stopped = (await asyncio.to_thread(generate_latest, registry)).decode()
                assert 'koetaba_pool_closed{pool="test"} 1.0' in stopped
                assert 'koetaba_pool_worker_running{pool="test"} 0.0' in stopped
                assert 'koetaba_pool_aborted_windows_total{pool="test"} 1.0' in stopped
                registry.unregister(collector)
    finally:
        provider.shutdown()


PHASES = "queue", "inference", "delivery"
BUCKETS = 16


def prometheus_series(page):
    """Return {(name without prefix, le): value} and refuse duplicate series."""
    found = {}
    for family in text_string_to_metric_families(page):
        for sample in family.samples:
            assert set(sample.labels) <= {"pool", "le"}, sample.labels
            assert sample.labels["pool"] == "vad", sample.labels
            key = sample.name.removeprefix("koetaba_pool_"), sample.labels.get("le")
            assert key not in found, f"{key} was exported twice"
            found[key] = sample.value
    return found


def otel_series(metrics):
    """Return the same keys for OpenTelemetry, with cumulative buckets."""
    from opentelemetry.sdk.metrics.export import AggregationTemporality, Histogram, Sum

    found, starts = {}, set()
    for metric in metrics:
        name = metric.name.removeprefix("koetaba.pool.")
        (point,) = metric.data.data_points
        assert point.attributes == {"koetaba.pool": "vad"}, point.attributes
        if isinstance(metric.data, Histogram | Sum):
            cumulative = AggregationTemporality.CUMULATIVE
            assert metric.data.aggregation_temporality == cumulative
            assert 0 < point.start_time_unix_nano <= point.time_unix_nano
            starts.add(point.start_time_unix_nano)
        if metric.unit == "s":
            name += "_seconds"
        if isinstance(metric.data, Histogram):
            total = 0
            bounds = [*(str(b) for b in point.explicit_bounds), "+Inf"]
            for bound, count in zip(bounds, point.bucket_counts, strict=True):
                total += count
                series = {(f"{name}_bucket", bound): total}
                assert not series.keys() & found.keys(), f"{name} was exported twice"
                found |= series
            series = {(f"{name}_sum", None): point.sum}
            series[f"{name}_count", None] = point.count
        else:
            suffix = "_total" if isinstance(metric.data, Sum) else ""
            series = {(name + suffix, None): point.value}
        assert not series.keys() & found.keys(), f"{name} was exported twice"
        found |= series
    assert len(starts) == 1, "Counters of one pool must share a start time"
    return found, starts.pop()


def reconcile(prometheus, otel, **expected):
    """Compare every series of two exports of one snapshot, and known counts.

    Only the ages move between two exports of the same snapshot.
    """
    ages = {("sample_age_seconds", None), ("progress_age_seconds", None)}
    assert prometheus.keys() == otel.keys(), prometheus.keys() ^ otel.keys()
    for key in prometheus.keys() - ages:
        assert prometheus[key] == otel[key], (key, prometheus[key], otel[key])
    for phase in PHASES:
        buckets = [
            value
            for (name, bound), value in prometheus.items()
            if name == f"{phase}_seconds_bucket" and bound
        ]
        assert len(buckets) == BUCKETS, f"{phase} has {len(buckets)} buckets"
        assert buckets == sorted(buckets), f"{phase} buckets are not cumulative"
        assert buckets[-1] == prometheus[f"{phase}_seconds_count", None]
    for name, value in expected.items():
        assert prometheus[name, None] == value, (name, prometheus[name, None], value)


class Exports:
    """Both detailed exporters of one pool, as a service would attach them."""

    def __init__(self, pool):
        from koetaba.otel import PoolMetricProducer

        self.monitor = PoolMonitor(pool, name="vad")
        self.registry = CollectorRegistry()
        self.registry.register(PrometheusCollector(self.monitor))
        self.reader = InMemoryMetricReader(
            metric_producers=[PoolMetricProducer(self.monitor)]
        )
        self.provider = MeterProvider(metric_readers=[self.reader])

    def read(self):
        page = generate_latest(self.registry).decode()
        data = self.reader.get_metrics_data()
        metrics = [
            metric
            for resource in data.resource_metrics
            for scope in resource.scope_metrics
            for metric in scope.metrics
        ]
        return prometheus_series(page), *otel_series(metrics)

    async def verify(self, **expected):
        """Refresh, export from another thread and compare. Returns the start."""
        self.monitor.refresh()
        prometheus, otel, start = await asyncio.to_thread(self.read)
        reconcile(prometheus, otel, **expected)
        return start


def check_the_comparison(prometheus, otel):
    """Damage a good export in the ways that the comparison must notice."""
    count, bucket = ("queue_seconds_count", None), ("queue_seconds_bucket", "0.02")
    histograms = {key for key in otel if key[0].startswith(PHASES)}
    aggregate = {key: value for key, value in otel.items() if key not in histograms}
    for name, first, second in (
        (
            "a missing bucket",
            prometheus,
            {k: v for k, v in otel.items() if k != bucket},
        ),
        ("windows counted twice", prometheus, otel | {count: 2 * otel[count]}),
        ("only aggregate metrics", prometheus, aggregate),
        ("only aggregate metrics in both", aggregate, aggregate),
        ("another sum", prometheus, otel | {("queue_seconds_sum", None): -1.0}),
    ):
        with contextlib.suppress(AssertionError, KeyError):
            reconcile(first, second)
            raise SystemExit(f"The comparison accepted {name}")


async def check_shared(options):
    """Follow a known sequence through both exporters of one pool."""
    with VadPool(
        **options, telemetry=True, max_wait_us=50_000, max_batch_size=2
    ) as pool:
        a, b = pool.stream(), pool.stream()
        # Observations from before the exporters were attached count as well.
        await asyncio.gather(a.score(bytes(1024)), b.score(bytes(1024)))
        exports = Exports(pool)
        try:
            assert pool._latency_recorder is None
            done = {f"{phase}_seconds_count": 2 for phase in PHASES}
            start = await exports.verify(
                windows_total=2, batches_total=1, succeeded_windows_total=2, **done
            )
            prometheus, otel, _ = await asyncio.to_thread(exports.read)
            check_the_comparison(prometheus, otel)

            # A caller that gives up. Its window was scored and delivered.
            task = asyncio.create_task(a.score(bytes(1024)))
            await asyncio.sleep(0)
            task.cancel()
            await b.score(bytes(1024))
            a = pool.stream()  # Giving up ended the other one.
            done = {f"{phase}_seconds_count": 4 for phase in PHASES}
            counts = {"windows_total": 4, "batches_total": 2, "resets_total": 0}
            counts |= {"succeeded_windows_total": 3, "cancelled_windows_total": 1}
            assert start == await exports.verify(**counts, **done)

            # A Pipecat analyzer resets its model by opening another stream.
            pool._reset(a._stream)
            counts["resets_total"] = 1
            assert start == await exports.verify(**counts, **done)

            # Export from several threads while windows complete.
            stop = threading.Event()

            def collect():
                rounds = 0
                while not stop.is_set() or not rounds:
                    for series in exports.read()[:2]:
                        for phase in PHASES:
                            total = series[f"{phase}_seconds_count", None]
                            assert total == series[f"{phase}_seconds_bucket", "+Inf"]
                            assert 4 <= total <= 44
                    rounds += 1
                return rounds

            with ThreadPoolExecutor(4) as threads:
                collectors = [threads.submit(collect) for _ in range(4)]
                try:
                    for _ in range(20):
                        await asyncio.gather(a.score(bytes(1024)), b.score(bytes(1024)))
                        exports.monitor.refresh()
                finally:
                    stop.set()
                for collector in collectors:
                    assert await asyncio.wrap_future(collector) > 0
            done = {f"{phase}_seconds_count": 44 for phase in PHASES}
            counts |= {"windows_total": 44, "succeeded_windows_total": 43}
            assert start == await exports.verify(
                **counts | {"batches_total": 22}, **done
            )

            # Closing interrupts one window that the worker still scores.
            task = asyncio.create_task(a.score(bytes(1024)))
            await asyncio.sleep(0)
            pool.close()
            (outcome,) = await asyncio.gather(task, return_exceptions=True)
            assert isinstance(outcome, PoolClosed)
            done["queue_seconds_count"] = done["inference_seconds_count"] = 45
            assert start == await exports.verify(
                accepted_windows_total=45, windows_total=44, aborted_windows_total=1,
                closed=1, worker_running=0, **done,
            )  # fmt: skip
        finally:
            exports.provider.shutdown()


async def check_exporters(options):
    """A stuck or failing OpenTelemetry backend must not disturb anything else."""
    from koetaba.otel import PoolMetricProducer
    from opentelemetry.sdk.metrics.export import (
        MetricExporter,
        MetricExportResult,
        PeriodicExportingMetricReader,
    )

    entered, release = threading.Event(), threading.Event()
    counts = []

    class Exporter(MetricExporter):
        def export(self, metrics_data, timeout_millis=0, **kwargs):
            ((_, metrics),) = [
                (scope.scope, scope.metrics)
                for resource in metrics_data.resource_metrics
                for scope in resource.scope_metrics
            ]
            counts.append(otel_series(metrics)[0]["queue_seconds_count", None])
            if len(counts) == 1:
                entered.set()
                assert release.wait(30)
            return MetricExportResult["SUCCESS" if len(counts) > 2 else "FAILURE"]

        def force_flush(self, timeout_millis=0):
            return True

        def shutdown(self, timeout_millis=0, **kwargs):
            pass

    with VadPool(**options, telemetry=True) as pool:
        monitor = PoolMonitor(pool, name="vad")
        registry = CollectorRegistry()
        registry.register(PrometheusCollector(monitor))
        reader = PeriodicExportingMetricReader(
            Exporter(),
            export_interval_millis=100,
            metric_producers=[PoolMetricProducer(monitor)],
        )
        provider = MeterProvider(metric_readers=[reader])
        try:
            assert await asyncio.to_thread(entered.wait, 30)
            stream = pool.stream()
            for _ in range(20):  # while the exporter is stuck
                await stream.score(bytes(1024))
            monitor.refresh()
            page = await asyncio.to_thread(generate_latest, registry)
            series = prometheus_series(page.decode())
            assert series["queue_seconds_count", None] == 20
            assert len(counts) == 1 and pool.stats().succeeded == 20
        finally:
            release.set()
            await asyncio.to_thread(provider.shutdown)
        # Cumulative totals make up for exports that were lost.
        assert counts[0] == 0 and counts[-1] == 20, counts


async def check_jobs(options):
    """Follow two jobs that share one worker over its socket, and a restart."""
    from koetaba.shared import RemotePool, serve

    refused = 0
    starts = []
    with tempfile.TemporaryDirectory(prefix="koe", dir="/tmp") as folder:
        path = Path(folder) / "vad.sock"
        for _generation in range(2):
            with VadPool(
                **options, telemetry=True, max_wait_us=50_000, max_batch_size=2
            ) as pool:
                exports = Exports(pool)
                try:
                    async with serve(path, pool, max_clients=2) as worker:
                        # Each job has a pool of its own, like a process would.
                        jobs = [RemotePool(path).stream() for _ in range(2)]
                        await asyncio.gather(*(job.score(bytes(1024)) for job in jobs))
                        try:
                            await RemotePool(path).stream().score(bytes(1024))
                        except QueueFull:
                            refused += 1
                        # This job hangs up while the worker scores its window.
                        task = asyncio.create_task(jobs[0].score(bytes(1024)))
                        while not pool.stats().inflight:
                            await asyncio.sleep(0)
                        task.cancel()
                        await jobs[1].score(bytes(1024))
                        while worker.stats().clients > 1:
                            await asyncio.sleep(0.001)
                        # One observation per window, however many jobs there are.
                        # A refused job never reached the pool.
                        done = {f"{phase}_seconds_count": 4 for phase in PHASES}
                        starts.append(
                            await exports.verify(
                                accepted_windows_total=4, windows_total=4,
                                batches_total=2, succeeded_windows_total=4,
                                queue_full_windows_total=0, active_streams=1, **done,
                            )
                        )  # fmt: skip
                        assert worker.stats().refused == 1
                finally:
                    exports.provider.shutdown()
    assert refused == 2
    # The restarted worker counts from zero with a later start time.
    assert starts[0] < starts[1]


async def check(runtime, model):
    for use_reader in (True, False):
        for telemetry, latency in ((False, True), (True, False), (True, True)):
            await check_mode(runtime, model, use_reader, telemetry, latency)
    from opentelemetry.sdk.metrics import export

    if hasattr(export, "MetricProducer"):
        options = {"runtime_path": runtime, "model_path": model}
        for use_reader in (True, False):
            await check_shared(options | {"use_reader": use_reader})
        print("Installed wheel: shared histograms match every Prometheus bucket")
        await check_exporters(options)
        print("Installed wheel: a stuck or failing exporter changes nothing else")
        await check_jobs(options)
        print("Installed wheel: a shared worker counts the windows of its jobs once")
    print("Installed wheel: Prometheus and OpenTelemetry metrics passed")


if __name__ == "__main__":
    asyncio.run(check(*sys.argv[1:]))
