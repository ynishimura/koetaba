"""OpenTelemetry SDK bridge for cumulative pool snapshots.

Import this optional module only when configuring a reader with MetricProducer
support. Importing koetaba or koetaba.metrics does not require the SDK.
"""

from time import time_ns

try:
    from opentelemetry.sdk.metrics.export import (
        AggregationTemporality,
        Gauge,
        Histogram,
        HistogramDataPoint,
        Metric,
        MetricProducer,
        NumberDataPoint,
        ScopeMetrics,
        Sum,
    )
    from opentelemetry.sdk.util.instrumentation import InstrumentationScope
except ImportError as exc:
    raise ImportError(
        "PoolMetricProducer requires an OpenTelemetry SDK with MetricProducer "
        "support (install 'opentelemetry-sdk>=1.46.2,<2'). For older SDKs use "
        "koetaba.metrics.register_opentelemetry."
    ) from exc

from . import __version__
from .metrics import _METRICS, _PHASES, PoolMonitor, _unique

__all__ = ["PoolMetricProducer"]


class PoolMetricProducer(MetricProducer):
    """Export all pool metrics using the same native buckets as Prometheus.

    Pass one instance to each reader via metric_producers=[producer]. Do not
    also register instruments for the same pools. The reader supplies the
    resource. No score callbacks, SDK Views or delta conversion are involved.
    """

    def __init__(self, *monitors: PoolMonitor) -> None:
        self._sources = tuple(
            (monitor, monitor._pool._started_ns) for monitor in _unique(monitors)
        )
        self._scope = InstrumentationScope("koetaba", __version__)

    def produce(self, timeout_millis: float = 10_000) -> tuple[ScopeMetrics]:
        """Read each immutable snapshot once without touching the event loop."""
        numbers: list[list[NumberDataPoint]] = [[] for _ in _METRICS]
        phases: list[list[HistogramDataPoint]] = [[] for _ in _PHASES]
        for monitor, start in self._sources:
            snapshot = monitor._read()
            now = time_ns()
            attributes = {"koetaba.pool": monitor.name}
            values = monitor._values(snapshot)
            for metric, points in zip(_METRICS, numbers, strict=True):
                points.append(
                    NumberDataPoint(
                        attributes=attributes,
                        start_time_unix_nano=start if metric.counter else 0,
                        time_unix_nano=now,
                        value=values[metric.field],
                    )
                )
            if snapshot.histograms is None:
                continue
            bounds, rows = snapshot.histograms
            for buckets, (counts, total, extrema) in zip(phases, rows, strict=True):
                low, high = extrema if extrema is not None else (None, None)
                buckets.append(
                    HistogramDataPoint(
                        attributes=attributes,
                        start_time_unix_nano=start,
                        time_unix_nano=now,
                        count=sum(counts),
                        sum=total,
                        explicit_bounds=bounds,
                        bucket_counts=counts,
                        min=low,
                        max=high,
                    )
                )

        cumulative = AggregationTemporality.CUMULATIVE
        metrics = [
            Metric(
                name=metric.otel_name,
                description=metric.description,
                unit=metric.unit,
                data=Sum(points, cumulative, is_monotonic=True)
                if metric.counter
                else Gauge(points),
            )
            for metric, points in zip(_METRICS, numbers, strict=True)
        ]
        metrics.extend(
            Metric(
                name=f"koetaba.pool.{phase}",
                description=f"Per-window {phase} latency",
                unit="s",
                data=Histogram(buckets, cumulative),
            )
            for phase, buckets in zip(_PHASES, phases, strict=True)
            if buckets
        )
        return (ScopeMetrics(scope=self._scope, metrics=metrics, schema_url=""),)
