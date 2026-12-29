"""Opt-in Prometheus and OpenTelemetry pool metrics and latency histograms.

Use koetaba.otel.PoolMetricProducer for shared native latency histograms.
"""

from __future__ import annotations

import asyncio
import math
import re
import threading
from collections.abc import Iterator
from time import monotonic, time
from typing import TYPE_CHECKING, NamedTuple, Self

if TYPE_CHECKING:
    from opentelemetry.metrics import (
        Histogram,
        Meter,
        ObservableCounter,
        ObservableGauge,
    )
    from prometheus_client.core import Metric

    from . import PoolStats, VadPool

__all__ = ["PoolMonitor", "PrometheusCollector", "register_opentelemetry"]

_NAME = re.compile(r"[A-Za-z0-9_.-]{1,64}")


_PHASES = ("queue", "inference", "delivery")
_Distribution = tuple[tuple[int, ...], float, tuple[float, float] | None]
_Histograms = tuple[tuple[float, ...], tuple[_Distribution, ...]]


def _histograms(pool: VadPool) -> _Histograms | None:
    if not getattr(pool, "_telemetry", False):
        return None
    bounds, histograms = pool._histograms()
    return tuple(bounds), tuple(
        (tuple(counts), total, extrema) for counts, total, extrema in histograms
    )


class _Snapshot(NamedTuple):
    stats: PoolStats
    sampled_at: float
    progress_at: float
    active: bool
    last_progress: float
    histograms: _Histograms | None


class _Metric(NamedTuple):
    field: str
    name: str
    counter: bool
    unit: str
    description: str

    @property
    def otel_name(self) -> str:
        # OTel carries seconds in the unit instead of the metric name.
        suffix = self.name.removesuffix("_seconds") if self.unit == "s" else self.name
        return f"koetaba.pool.{suffix}"


# Names, types and units are shared between both exporters. Counter families
# get the Prometheus _total suffix from prometheus_client, not from this table.
_METRICS = (
    _Metric(
        "active_streams", "active_streams", False, "{stream}", "Live stream handles"
    ),
    _Metric(
        "aborted",
        "aborted_windows",
        True,
        "{window}",
        "Windows interrupted by shutdown or worker loss",
    ),
    _Metric("accepted", "accepted_windows", True, "{window}", "Accepted windows"),
    _Metric("resets", "resets", True, "{reset}", "Pipecat model resets"),
    _Metric(
        "last_progress",
        "last_progress_timestamp_seconds",
        False,
        "s",
        "Unix time of last observed completion, zero until observed",
    ),
    _Metric("running", "worker_running", False, "1", "Native worker can score audio"),
    _Metric("closed", "closed", False, "1", "Pool has been closed"),
    _Metric(
        "inflight", "inflight_windows", False, "{window}", "Windows awaiting delivery"
    ),
    _Metric(
        "queued", "queued_windows", False, "{window}", "Windows awaiting inference"
    ),
    _Metric("queue_full", "queue_full_windows", True, "{window}", "Rejected windows"),
    _Metric("succeeded", "succeeded_windows", True, "{window}", "Delivered scores"),
    _Metric(
        "inference_errors",
        "inference_error_windows",
        True,
        "{window}",
        "Delivered inference errors",
    ),
    _Metric(
        "cancelled",
        "cancelled_windows",
        True,
        "{window}",
        "Abandoned or interrupted windows",
    ),
    _Metric("batches", "batches", True, "{batch}", "Batch notifications received"),
    _Metric("windows", "windows", True, "{window}", "Window notifications received"),
    _Metric(
        "batch_target",
        "batch_target_windows",
        False,
        "{window}",
        "Batch size that ends the wait",
    ),
    _Metric(
        "batch_wait",
        "batch_wait_seconds",
        False,
        "s",
        "Longest wait of a window for others",
    ),
    _Metric(
        "batch_reason",
        "batch_reason",
        False,
        "1",
        "Why: 0 fixed, 1 learning, 2 sparse, 3 collecting, 4 late",
    ),
    _Metric("active", "monitor_active", False, "1", "Sampler context is running"),
    _Metric(
        "sample_age",
        "sample_age_seconds",
        False,
        "s",
        "Time since the last stats sample",
    ),
    _Metric(
        "progress_age",
        "progress_age_seconds",
        False,
        "s",
        "Time since a new completion notification was observed",
    ),
)


class PoolMonitor:
    """Sample one pool on its event loop; expose only aggregate statistics.

    Construct inside the pool's owning event loop. Use as an async context
    manager to refresh periodically, or call refresh() yourself. The static
    name identifies a pool, not an individual call, user or tenant.
    """

    def __init__(
        self, pool: VadPool, *, name: str = "default", interval: float = 1.0
    ) -> None:
        if not isinstance(name, str) or not _NAME.fullmatch(name):
            raise ValueError(
                "Pool name must be 1–64 ASCII letters, digits, '.', '_' or '-'"
            )
        if not math.isfinite(interval) or interval <= 0:
            raise ValueError("Monitoring interval must be positive and finite")
        stats = pool.stats()  # Also enforces the pool's event-loop ownership.
        now = monotonic()
        self._pool = pool
        self._name = name
        self._interval = interval
        self._lock = threading.Lock()
        self._snapshot = _Snapshot(stats, now, now, False, 0.0, _histograms(pool))
        self._task: asyncio.Task[None] | None = None

    @property
    def name(self) -> str:
        return self._name

    def refresh(self) -> None:
        """Capture on the owning loop; never call this from a scraper thread."""
        stats = self._pool.stats()
        histograms = _histograms(self._pool)
        now = monotonic()
        with self._lock:
            old = self._snapshot
            changed = stats.windows != old.stats.windows
            self._snapshot = _Snapshot(
                stats,
                now,
                now if changed else old.progress_at,
                old.active,
                time() if changed else old.last_progress,
                histograms,
            )

    def _active(self, value: bool) -> None:
        with self._lock:
            self._snapshot = self._snapshot._replace(active=value)

    def _read(self) -> _Snapshot:
        with self._lock:
            return self._snapshot

    def _values(self, snapshot: _Snapshot | None = None) -> dict[str, int | float]:
        # A scraper must not call pool.stats(), await the event loop, or take a
        # lock held across inference. The critical section only copies a reference.
        if snapshot is None:
            snapshot = self._read()
        now = monotonic()
        values: dict[str, int | float] = {
            key: int(value) for key, value in snapshot.stats._asdict().items()
        }
        values["batch_wait"] = values.pop("batch_wait_us") / 1e6
        values.update(
            active=int(snapshot.active),
            aborted=snapshot.stats.accepted
            - snapshot.stats.windows
            - snapshot.stats.inflight,
            last_progress=snapshot.last_progress,
            sample_age=max(0.0, now - snapshot.sampled_at),
            progress_age=max(0.0, now - snapshot.progress_at),
        )
        return values

    async def _sample(self) -> None:
        try:
            while True:
                await asyncio.sleep(self._interval)
                self.refresh()
        finally:
            self._active(False)

    async def __aenter__(self) -> Self:
        self.refresh()  # Reject a different loop even on a subsequent entry.
        if self._task is not None:
            raise RuntimeError("Pool monitor is already running")
        self._active(True)
        self._task = asyncio.create_task(self._sample(), name="koetaba-metrics")
        return self

    async def __aexit__(self, *exc: object) -> None:
        # Stop from the loop that owns the sampler. No reference to an active
        # task is left behind, including when the application is cancelled.
        if asyncio.get_running_loop() is not self._pool.loop:
            raise RuntimeError("Use the event loop that owns this pool")
        task, self._task = self._task, None
        self._active(False)
        if task is not None:
            task.cancel()
            # Swallow the sampler's expected cancellation, not cancellation
            # of the calling task; propagate an unexpected sampling failure.
            result = (await asyncio.gather(task, return_exceptions=True))[0]
            if isinstance(result, BaseException) and not isinstance(
                result, asyncio.CancelledError
            ):
                raise result


def _unique(monitors: tuple[PoolMonitor, ...]) -> tuple[PoolMonitor, ...]:
    if not monitors:
        raise ValueError("Provide at least one pool monitor")
    if len({monitor.name for monitor in monitors}) != len(monitors):
        raise ValueError("Pool monitor names must be unique per exporter")
    return monitors


class PrometheusCollector:
    """Register once with an application's prometheus_client CollectorRegistry."""

    def __init__(self, *monitors: PoolMonitor) -> None:
        self._monitors = _unique(monitors)

    def _families(self, *, collect: bool) -> Iterator[Metric]:
        try:
            from prometheus_client.core import (
                CounterMetricFamily,
                GaugeMetricFamily,
                HistogramMetricFamily,
            )
        except ImportError as exc:
            raise ImportError(
                "Install koetaba[prometheus] to export Prometheus metrics"
            ) from exc
        snapshots = [(m, m._read()) for m in self._monitors] if collect else []
        samples = [(m.name, m._values(snapshot)) for m, snapshot in snapshots]
        for metric in _METRICS:
            family_type = CounterMetricFamily if metric.counter else GaugeMetricFamily
            family = family_type(
                f"koetaba_pool_{metric.name}", metric.description, labels=["pool"]
            )
            for name, values in samples:
                family.add_metric([name], values[metric.field])
            yield family
        for i, phase in enumerate(_PHASES):
            family = HistogramMetricFamily(
                f"koetaba_pool_{phase}_seconds",
                f"Per-window {phase} latency",
                labels=["pool"],
            )
            for m, snapshot in snapshots:
                if snapshot.histograms is None:
                    continue
                bounds, rows = snapshot.histograms
                counts, total, _ = rows[i]
                cumulative = 0
                buckets = []
                for bound, count in zip(
                    [*(str(b) for b in bounds), "+Inf"], counts, strict=True
                ):
                    cumulative += count
                    buckets.append((bound, cumulative))
                family.add_metric([m.name], buckets, sum_value=total)
            if not collect or family.samples:
                yield family

    def describe(self) -> Iterator[Metric]:
        """Describe the names without sampling or reading pools."""
        return self._families(collect=False)

    def collect(self) -> Iterator[Metric]:
        """Read all latest snapshots; safe on a Prometheus HTTP server thread."""
        return self._families(collect=True)


def register_opentelemetry(
    meter: Meter, *monitors: PoolMonitor, latency: bool = True
) -> tuple[ObservableCounter | ObservableGauge | Histogram, ...]:
    """Register observable instruments and optional synchronous latency histograms.

    The application owns the MeterProvider, SDK, exporter and their lifecycle.
    Register once per meter. Callbacks only read published snapshots.
    For shared native histograms attach koetaba.otel.PoolMetricProducer to the
    reader instead of registering these instruments.
    Set latency=False to skip per-window SDK recording even if the pool is
    collecting detailed histograms for Prometheus.
    """
    sources = _unique(monitors)
    try:
        from opentelemetry.metrics import Observation
    except ImportError as exc:
        raise ImportError(
            "Install koetaba[opentelemetry] to export OpenTelemetry metrics"
        ) from exc

    def callback(field: str):
        def observe(_options):
            return [
                Observation(m._values()[field], {"koetaba.pool": m.name})
                for m in sources
            ]

        return observe

    instruments = []
    for metric in _METRICS:
        create = (
            meter.create_observable_counter
            if metric.counter
            else meter.create_observable_gauge
        )
        instruments.append(
            create(
                metric.otel_name,
                callbacks=[callback(metric.field)],
                unit=metric.unit,
                description=metric.description,
            )
        )
    timed = []
    if latency:
        for monitor in sources:
            sample = monitor._read()
            if sample.histograms is not None:
                timed.append((monitor, sample.histograms))
    if timed:
        from inspect import signature

        # OTel Python 1.24 lacks boundary advisories. Its users can set SDK Views.
        options = {}
        if (
            "explicit_bucket_boundaries_advisory"
            in signature(meter.create_histogram).parameters
        ):
            options["explicit_bucket_boundaries_advisory"] = timed[0][1][0]
        histograms = [
            meter.create_histogram(
                f"koetaba.pool.{phase}",
                unit="s",
                description=f"Per-window {phase} latency",
                **options,
            )
            for phase in _PHASES
        ]
        instruments.extend(histograms)
        for monitor, _ in timed:
            monitor._pool._register_latency(_latency_recorder(histograms, monitor.name))
    return tuple(instruments)


def _latency_recorder(histograms, name):
    queue_hist, inference_hist, delivery_hist = histograms
    attributes = {"koetaba.pool": name}

    def record(queue, inference, delivery):
        for wait in queue:
            queue_hist.record(wait, attributes)
            inference_hist.record(inference, attributes)
            delivery_hist.record(delivery, attributes)

    return record
