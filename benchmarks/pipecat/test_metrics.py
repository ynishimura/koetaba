"""Test the opt-in sampler without native inference or network dependencies."""

import asyncio
import importlib.util
import json
import math
import re
import unittest
from pathlib import Path
from typing import NamedTuple
from unittest.mock import patch


# The quick checks must work before the native Python extension is built.
def load(name, file):
    path = Path(__file__).resolve().parents[2] / file
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


metrics = load("koetaba_metrics_test", "bindings/python/python/koetaba/metrics.py")
overhead = load("koetaba_overhead_test", "examples/observability/overhead.py")


class Stats(NamedTuple):
    closed: bool = False
    running: bool = True
    inflight: int = 0
    queued: int = 0
    queue_full: int = 0
    succeeded: int = 0
    inference_errors: int = 0
    cancelled: int = 0
    batches: int = 0
    windows: int = 0
    active_streams: int = 0
    accepted: int = 0
    resets: int = 0
    batch_target: int = 8
    batch_wait_us: int = 0
    batch_reason: int = 0


class Pool:
    def __init__(self):
        self.loop = asyncio.get_running_loop()
        self.calls = 0
        self.current = Stats()

    def stats(self):
        if asyncio.get_running_loop() is not self.loop:
            raise RuntimeError("wrong loop")
        self.calls += 1
        return self.current


class MonitorTests(unittest.IsolatedAsyncioTestCase):
    async def test_samples_are_thread_safe_and_progress_is_distinct_from_freshness(
        self,
    ):
        pool = Pool()
        with patch.object(metrics, "monotonic", return_value=10):
            monitor = metrics.PoolMonitor(pool)
            self.assertEqual(monitor._values()["sample_age"], 0)
        pool.current = Stats(inflight=3, queued=2)
        with patch.object(metrics, "monotonic", return_value=12):
            # Manual refresh updates freshness, but no completion was observed.
            monitor.refresh()
            self.assertEqual(monitor._values()["sample_age"], 0)
            self.assertEqual(monitor._values()["progress_age"], 2)
        with patch.object(metrics, "monotonic", return_value=15):
            calls = pool.calls
            snapshot = await asyncio.to_thread(monitor._values)
            self.assertEqual(pool.calls, calls)
            self.assertEqual(snapshot["inflight"], 3)
            self.assertEqual(snapshot["queued"], 2)
            self.assertEqual(snapshot["sample_age"], 3)
            pool.current = Stats(windows=3, batches=1, succeeded=3)
            monitor.refresh()
            self.assertEqual(monitor._values()["progress_age"], 0)
            self.assertEqual(monitor._values()["windows"], 3)
            self.assertGreater(monitor._values()["last_progress"], 0)

    async def test_context_stops_and_does_not_leak_sampler(self):
        pool = Pool()
        monitor = metrics.PoolMonitor(pool, interval=0.001)
        async with monitor:
            self.assertEqual(monitor._values()["active"], 1)
            with self.assertRaisesRegex(RuntimeError, "already running"):
                await monitor.__aenter__()
            pool.current = Stats(succeeded=1, windows=1, batches=1)
            async with asyncio.timeout(2):
                while monitor._values()["windows"] != 1:
                    await asyncio.sleep(0.001)
        self.assertEqual(monitor._values()["active"], 0)
        calls = pool.calls
        await asyncio.sleep(0.01)
        self.assertEqual(pool.calls, calls)
        self.assertIsNone(monitor._task)

    async def test_cancelled_service_stops_sampler(self):
        pool = Pool()
        monitor = metrics.PoolMonitor(pool)
        started = asyncio.Event()

        async def service():
            async with monitor:
                started.set()
                await asyncio.sleep(60)

        task = asyncio.create_task(service())
        await started.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(monitor._values()["active"], 0)
        self.assertIsNone(monitor._task)

    async def test_failed_sampler_is_visible_and_propagates(self):
        pool = Pool()
        monitor = metrics.PoolMonitor(pool, interval=0.001)
        with self.assertRaisesRegex(RuntimeError, "lost stats"):
            async with monitor:
                with patch.object(
                    pool, "stats", side_effect=RuntimeError("lost stats")
                ):
                    async with asyncio.timeout(2):
                        while monitor._values()["active"]:
                            await asyncio.sleep(0.001)
        self.assertIsNone(monitor._task)

    async def test_reject_invalid_settings_and_duplicate_labels(self):
        pool = Pool()
        for name in ("", "with spaces", "a" * 65, "顧客"):
            with self.assertRaises(ValueError):
                metrics.PoolMonitor(pool, name=name)
        for interval in (0, -1, math.nan, math.inf):
            with self.assertRaises(ValueError):
                metrics.PoolMonitor(pool, interval=interval)
        one = metrics.PoolMonitor(pool, name="shared")
        two = metrics.PoolMonitor(pool, name="shared")
        with self.assertRaisesRegex(ValueError, "unique"):
            metrics.PrometheusCollector(one, two)
        with self.assertRaisesRegex(ValueError, "at least one"):
            metrics.PrometheusCollector()

    async def test_pool_and_monitor_cannot_be_refreshed_from_foreign_thread(self):
        pool = Pool()
        monitor = metrics.PoolMonitor(pool)
        with self.assertRaises(RuntimeError):
            await asyncio.to_thread(monitor.refresh)

    async def test_all_stats_fields_exported_and_numeric(self):
        pool = Pool()
        pool.current = Stats(
            closed=True,
            running=False,
            inflight=1,
            queued=2,
            queue_full=3,
            succeeded=4,
            inference_errors=5,
            cancelled=6,
            batches=7,
            windows=8,
            accepted=11,
        )
        monitor = metrics.PoolMonitor(pool)
        values = monitor._values()
        self.assertEqual({metric.field for metric in metrics._METRICS}, set(values))
        self.assertEqual(values["closed"], 1)
        self.assertEqual(values["aborted"], 2)
        self.assertEqual(values["running"], 0)
        self.assertEqual(values["inference_errors"], 5)
        self.assertNotIn("audio", values)

    async def test_prometheus_real_client(self):
        try:
            from prometheus_client import CollectorRegistry, generate_latest
        except ImportError:
            self.skipTest("install optional prometheus-client for exporter check")
        first, second = Pool(), Pool()
        first.current = Stats(windows=10, batches=4, succeeded=9, inference_errors=1)
        second.current = Stats(inflight=2, queued=1, queue_full=3)
        a = metrics.PoolMonitor(first, name="primary")
        b = metrics.PoolMonitor(second, name="secondary")
        registry = CollectorRegistry(auto_describe=True)
        collector = metrics.PrometheusCollector(a, b)
        registry.register(collector)
        payload = (await asyncio.to_thread(generate_latest, registry)).decode()
        self.assertIn('koetaba_pool_windows_total{pool="primary"} 10.0', payload)
        self.assertIn(
            'koetaba_pool_queue_full_windows_total{pool="secondary"} 3.0', payload
        )
        self.assertIn('koetaba_pool_queued_windows{pool="secondary"} 1.0', payload)
        self.assertIn("# TYPE koetaba_pool_windows_total counter", payload)
        self.assertIn("# TYPE koetaba_pool_sample_age_seconds gauge", payload)
        self.assertEqual((first.calls, second.calls), (1, 1))
        registry.unregister(collector)

    async def test_opentelemetry_real_sdk(self):
        try:
            from opentelemetry.sdk.metrics import MeterProvider
            from opentelemetry.sdk.metrics.export import InMemoryMetricReader
        except ImportError:
            self.skipTest("install optional opentelemetry-sdk for exporter check")
        pool = Pool()
        pool.current = Stats(windows=10, batches=4, succeeded=10)
        source = metrics.PoolMonitor(pool, name="main")
        reader = InMemoryMetricReader()
        provider = MeterProvider(metric_readers=[reader])
        try:
            instruments = metrics.register_opentelemetry(
                provider.get_meter("test"), source
            )
            self.assertEqual(len(instruments), len(metrics._METRICS))
            data = await asyncio.to_thread(reader.get_metrics_data)
            found = {
                item.name: item
                for resource in data.resource_metrics
                for scope in resource.scope_metrics
                for item in scope.metrics
            }
            self.assertEqual(len(found), 18)
            for metric in metrics._METRICS:
                suffix = (
                    metric.name.removesuffix("_seconds")
                    if metric.unit == "s"
                    else metric.name
                )
                item = found[f"koetaba.pool.{suffix}"]
                self.assertEqual(item.unit, metric.unit)
                if metric.counter:
                    self.assertTrue(item.data.is_monotonic)
            self.assertTrue(found["koetaba.pool.windows"].data.is_monotonic)
            point = found["koetaba.pool.windows"].data.data_points[0]
            self.assertEqual(point.value, 10)
            self.assertEqual(point.attributes, {"koetaba.pool": "main"})
            self.assertEqual(found["koetaba.pool.sample_age"].unit, "s")
            self.assertEqual(pool.calls, 1)
        finally:
            provider.shutdown()


class OverheadTests(unittest.TestCase):
    def test_changes_compare_the_modes_of_one_round(self):
        runs = [
            dict.fromkeys(overhead.VALUES, 1.0)
            | {"round": i, "mode": mode, "cpu_us_per_window": cpu}
            | ({"queue_within_20ms": None} if mode == "off" else {})
            # The machine was twice as slow in round 2, for every mode.
            for i, cpus in ((1, (100, 150, 110)), (2, (200, 300, 210)), (3, (100, 125, 100)))
            for mode, cpu in zip(("off", "meter", "shared"), cpus, strict=True)
        ]  # fmt: skip
        summary = overhead.summarize(runs)
        key = "cpu_us_per_window"
        self.assertEqual(summary["off"][key], 100)
        self.assertEqual(summary["meter"][f"{key}_vs_off_pct"], [50.0, 25.0, 50.0])
        self.assertEqual(summary["shared"][f"{key}_vs_off_pct"], [5.0, 0.0, 10.0])
        self.assertEqual(
            summary["shared"][f"{key}_vs_meter_pct"], [-26.7, -30.0, -20.0]
        )
        self.assertNotIn(f"{key}_vs_meter_pct", summary["off"])
        self.assertIsNone(summary["off"]["queue_within_20ms"])
        lines = list(overhead.table(summary))
        self.assertEqual(len(lines), 5)
        self.assertEqual({line.count("|") for line in lines}, {14})
        self.assertIn("-26.7% (-30.0 to -20.0)", lines[-1])


class DashboardTests(unittest.TestCase):
    def test_dashboard_matches_exported_names_and_filters(self):
        file = (
            Path(__file__).resolve().parents[2] / "examples/observability/grafana.json"
        )
        config = json.loads(file.read_text(encoding="utf-8"))
        names = {
            "koetaba_pool_" + metric.name + ("_total" if metric.counter else "")
            for metric in metrics._METRICS
        }
        names.update(
            f"koetaba_pool_{phase}_seconds_bucket" for phase in metrics._PHASES
        )
        self.assertEqual(
            {v["name"] for v in config["templating"]["list"]},
            {"job", "instance", "pool"},
        )
        self.assertEqual(len({p["id"] for p in config["panels"]}), 10)
        for panel in config["panels"]:
            for target in panel["targets"]:
                expr = target["expr"]
                used = set(re.findall(r"koetaba_pool_[a-z_]+", expr))
                self.assertTrue(used)
                self.assertFalse(used - names)
                for selector in ("$job", "$instance", "$pool"):
                    self.assertIn(selector, expr)
