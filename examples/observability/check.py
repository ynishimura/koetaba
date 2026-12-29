"""Observe an installed wheel using both real exporters and synthetic PCM."""

import asyncio
import sys
from itertools import accumulate

from koetaba import PoolClosed, VadPool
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


async def check_shared(runtime, model, use_reader):
    from koetaba.otel import PoolMetricProducer
    from opentelemetry.sdk.metrics.export import AggregationTemporality, Histogram

    options = {"runtime_path": runtime, "model_path": model, "use_reader": use_reader}
    with VadPool(**options, telemetry=True) as pool, VadPool(**options) as plain:
        a, b = pool.stream(), pool.stream()
        # Include observations made before the producer was attached.
        await a.score(bytes(1024))
        monitor = PoolMonitor(pool, name="vad")
        other = PoolMonitor(plain, name="plain")
        registry = CollectorRegistry()
        registry.register(PrometheusCollector(monitor, other))
        producer = PoolMetricProducer(monitor, other)
        reader = InMemoryMetricReader(metric_producers=[producer])
        provider = MeterProvider(metric_readers=[reader])
        try:
            assert pool._latency_recorder is None
            start = None
            for expected in (1, 3, 3):
                payload = await asyncio.to_thread(generate_latest, registry)
                samples = {
                    (s.name, s.labels.get("le")): s.value
                    for family in text_string_to_metric_families(payload.decode())
                    for s in family.samples
                    if s.labels.get("pool") == "vad"
                }
                data = await asyncio.to_thread(reader.get_metrics_data)
                found = {
                    m.name: m
                    for resource in data.resource_metrics
                    for scope in resource.scope_metrics
                    for m in scope.metrics
                }
                assert len(found) == 21
                windows = found["koetaba.pool.windows"].data
                assert windows.is_monotonic
                assert {
                    p.attributes["koetaba.pool"]: p.value for p in windows.data_points
                } == {"vad": expected, "plain": 0}
                for phase in ("queue", "inference", "delivery"):
                    name = f"koetaba_pool_{phase}_seconds"
                    metric = found[f"koetaba.pool.{phase}"]
                    assert metric.unit == "s" and isinstance(metric.data, Histogram)
                    assert (
                        metric.data.aggregation_temporality
                        == AggregationTemporality.CUMULATIVE
                    )
                    (point,) = metric.data.data_points
                    assert point.attributes == {"koetaba.pool": "vad"}
                    assert point.count == expected == samples[name + "_count", None]
                    assert point.sum == samples[name + "_sum", None]
                    assert 0 <= point.min <= point.max
                    if expected == 1:
                        assert point.min == point.max == point.sum
                    labels = [*(str(b) for b in point.explicit_bounds), "+Inf"]
                    assert len(labels) == len(point.bucket_counts) == 16
                    assert list(accumulate(point.bucket_counts)) == [
                        samples[name + "_bucket", label] for label in labels
                    ]
                    if start is None:
                        start = point.start_time_unix_nano
                    assert (
                        0 < start == point.start_time_unix_nano <= point.time_unix_nano
                    )
                if expected == 1:
                    await asyncio.gather(a.score(bytes(1024)), b.score(bytes(1024)))
                else:
                    pool.close()
                monitor.refresh()
            assert found["koetaba.pool.closed"].data.data_points[0].value == 1
        finally:
            provider.shutdown()


async def check(runtime, model):
    for use_reader in (True, False):
        for telemetry, latency in ((False, True), (True, False), (True, True)):
            await check_mode(runtime, model, use_reader, telemetry, latency)
    from opentelemetry.sdk.metrics import export

    if hasattr(export, "MetricProducer"):
        for use_reader in (True, False):
            await check_shared(runtime, model, use_reader)
        print("Installed wheel: shared histograms match every Prometheus bucket")
    print("Installed wheel: Prometheus and OpenTelemetry metrics passed")


if __name__ == "__main__":
    asyncio.run(check(*sys.argv[1:]))
