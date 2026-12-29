# Measuring pool telemetry

Use [the metrics guide](../../docs/metrics.md) to wire up a Python pool,
Rust worker or Go SDK application. Import [grafana.json](grafana.json) and
select a Prometheus data source. The dashboard has ten panels and filters by
job, instance and pool. Validate [the example rules](alerts.yml) with
`promtool check rules examples/observability/alerts.yml` and run
`promtool test rules examples/observability/alerts.test.yml` to check the five
alerts and the 20 ms queue objective.

## Scope of the recorded results

The `both` mode here uses the original synchronous `register_opentelemetry`
path. The numbers predate the [shared histogram producer](../../docs/metrics.md#shared-histograms-for-prometheus-and-opentelemetry).
They do not estimate its CPU cost. Use `PoolMetricProducer` with a compatible
reader to retain all three histograms in both backends without per-window
Python SDK recording. The installed-wheel check compares every bucket.

## Reproduce the comparison

Build the wheel from the same revision and provide the trusted shared
library and model paths. Use a fresh output directory.

```sh
./scripts/package target/telemetry-dist
uv sync --project examples/observability --locked --python 3.12
python=examples/observability/.venv/bin/python
uv pip install --no-deps --no-index --python "$python" target/telemetry-dist/*.whl
"$python" -I examples/observability/check.py "$ORT_LIBRARY" "$SILERO_MODEL"
"$python" -I examples/observability/overhead.py "$ORT_LIBRARY" "$SILERO_MODEL" > target/telemetry.json
```

On Linux the recorded run prefixed the final command with `taskset -c 6,7`.
Choose CPUs available to your own process. All modes run in one process.
Monitor registration, model loading and 32 warm-up waves per trial are
outside the timed section. Each measured wave awaits eight simultaneous
scores on separate streams, using deterministic generated PCM and a 1 ms
maximum batch wait. The program rotates all five modes across ten rounds,
with 1,000 waves per mode per round and one explicit refresh and scrape every
250 waves for monitored modes. It includes serialization and in-memory SDK
collection. It excludes network I/O, backend storage and the periodic timer.
The comparison rejects incomplete work or a probability difference above
0.000001 from the first trial. The disabled baseline uses the same new wheel.

## Linux x86-64 measurement

[Raw trials, medians, versions and asset checksums](overhead-linux.json)
were captured on a shared Linux x86-64 environment reporting AMD EPYC 9V74,
with CPython 3.12.16, ONNX Runtime 1.32.0, Prometheus client 0.27.0 and
OpenTelemetry SDK 1.46.2. All 400,000 measured windows succeeded. Maximum
absolute probability difference was zero.

| Mode | Measurements | Median CPU µs/window | Median paired CPU change | Median windows/s | Median wave p99 (ms) |
| --- | --- | ---: | ---: | ---: | ---: |
| off | No monitoring | 149.05 | baseline | 6,346 | 4.86 |
| sampled | Prometheus, aggregate only | 140.14 | −3.68% | 6,975 | 4.35 |
| prometheus | Prometheus with phase histograms | 148.82 | −1.93% | 6,526 | 4.71 |
| aggregate | Detailed Prometheus, OTel with `latency=False` | 148.49 | −3.32% | 6,534 | 4.17 |
| both | Both with phase histograms | 175.44 | +21.14% | 5,443 | 5.79 |

The paired column is the median of ten same-round percentage differences
against off. The JSON field `cpu_change_pct` instead compares the two
independently computed mode medians. A wave p99 covers dispatch through
completion of all eight scores. The CPU clock includes all process threads.

The baseline alone ranged from 114 to 232 µs/window. Negative changes and
small differences are within substantial host variability and do not show a
speedup or prove near-zero overhead. Full synchronous OTel recording was
expensive here. Use `latency=False` only if aggregate OpenTelemetry metrics
are sufficient on the meter path. Repeat with your own
hardware, collection interval and load before sizing a service. These short
unpaced trials do not establish sustained capacity, individual request p99
or an end-to-end service objective.
