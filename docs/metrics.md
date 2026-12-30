# Prometheus and OpenTelemetry

Koetaba's Python pool exposes opt-in aggregate metrics. They work with raw
streams, Pipecat, and applications that use a `VadPool`. No exporter, network
request, sampling task, audio capture or additional dependency is enabled by default.
For native workers, see [Rust and Go](#rust-and-go). Import the
[Grafana dashboard](../examples/observability/grafana.json) and select your
Prometheus data source. [Sample alert rules](../examples/observability/alerts.yml)
are provided separately.

## Choose the level of detail

- Use the default `VadPool()` with a `PoolMonitor` for the 18 aggregate Python
  metrics. No per-window timing is recorded.
- For detailed latency in **both** backends, set `VadPool(telemetry=True)`
  and use [shared histograms](#shared-histograms-for-prometheus-and-opentelemetry).
  Rust aggregates each observation once. Both exporters read those buckets
  without per-window Python SDK calls.
- For an existing meter or older SDK, use [register_opentelemetry](#opentelemetry).
  It records three synchronous SDK measurements per delivered window on
  timing-enabled pools. Set `latency=False` for aggregate-only OpenTelemetry.

The [paired measurements](../examples/observability/README.md) show what each
of these costs.

## Install

Choose the extras your application uses.

```sh
python -m pip install "koetaba[prometheus]"
python -m pip install "koetaba[opentelemetry]" opentelemetry-sdk
# Or install both with the Pipecat extra.
python -m pip install "koetaba[pipecat,prometheus,opentelemetry]" opentelemetry-sdk
```

The OpenTelemetry extra supplies the API only. Choose the SDK and exporter in
your application, for example `opentelemetry-exporter-otlp-proto-http` for OTLP
HTTP.

## Prometheus

Register one collector per registry. The application controls the HTTP endpoint,
including its address, access controls and shutdown. This example defines a
service function that uses a caller-supplied model/runtime configuration and
application coroutine. Import it, then call it from the owning asyncio loop.

```python
import asyncio
from koetaba import VadPool
from koetaba.metrics import PoolMonitor, PrometheusCollector
from prometheus_client import CollectorRegistry, start_http_server


async def serve(run_app, **pool_options):
    with VadPool(telemetry=True, **pool_options) as pool:
        async with PoolMonitor(pool, name="vad", interval=1.0) as monitor:
            registry = CollectorRegistry()
            collector = PrometheusCollector(monitor)
            registry.register(collector)
            server, thread = start_http_server(
                9464, addr="127.0.0.1", registry=registry
            )
            try:
                await run_app(pool)
            finally:
                await asyncio.to_thread(server.shutdown)
                server.server_close()
                registry.unregister(collector)
```

Configure a Prometheus scrape target (`localhost:9464` when the server runs
on the same host). Bind only to a trusted interface, or use an authenticated
proxy. For a web app, register the collector with its existing registry instead
of starting another HTTP listener. For multiple pool instances in one process,
pass their monitors together: `PrometheusCollector(first, second)`. Give each a
unique, static pool name. With multiple worker processes, scrape each process
separately; the Prometheus client's multiprocess directory mode does not support
this custom collector.

## Shared histograms for Prometheus and OpenTelemetry

Use this path if you configure the SDK reader and your backend accepts
cumulative OTLP histograms. It uses the SDK's public
[MetricProducer interface](https://opentelemetry.io/docs/specs/otel/metrics/sdk/#metricproducer).
The example uses the SDK version in our locked checks and the OTLP/HTTP
exporter. Set your exporter endpoint and credentials through your application.

```sh
wheel=$(echo target/pipecat-dist/koetaba-*.whl)
python -m pip install "${wheel}[prometheus,opentelemetry]" 'opentelemetry-sdk>=1.46.2,<2' opentelemetry-exporter-otlp-proto-http
```

```python
import asyncio

from koetaba import VadPool
from koetaba.metrics import PoolMonitor, PrometheusCollector
from koetaba.otel import PoolMetricProducer
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader


async def serve_both(run_app, registry, **pool_options):
    with VadPool(telemetry=True, **pool_options) as pool:
        async with PoolMonitor(pool, name="vad", interval=1.0) as monitor:
            collector = PrometheusCollector(monitor)
            registry.register(collector)
            try:
                reader = PeriodicExportingMetricReader(
                    OTLPMetricExporter(),
                    metric_producers=[PoolMetricProducer(monitor)],
                )
                provider = MeterProvider(metric_readers=[reader])
                try:
                    await run_app(pool)
                finally:
                    try:
                        pool.close()
                    finally:
                        monitor.refresh()
                        await asyncio.to_thread(provider.shutdown)
            finally:
                registry.unregister(collector)
```

Pass the registry served by your Prometheus endpoint. If your application
already configures a provider, add the producer when constructing its reader
and keep the existing provider lifecycle. **Remove the call to
`register_opentelemetry` for these pools** to avoid duplicate series and
synchronous recording. The producer also supplies the 18 aggregate metrics.
For several pools, use matching lists of uniquely named monitors in
`PrometheusCollector(first, second)` and `PoolMetricProducer(first, second)`.

Both exporters read the latest immutable snapshot published by
`PoolMonitor`. Refresh after closing the pool and before the final export.
Scrapes at different times can see different snapshots. Queue, inference
and delivery distributions include all observations since pool creation.
The producer exports exact counts, sums, explicit buckets and extrema
(no min/max until the first observation), without replaying individual
samples into Python. It uses the provider's resource and the `koetaba` scope.
These pre-aggregated metrics use fixed bounds and cumulative temporality.
Use the meter integration below for SDK Views, exemplars or delta export.

## OpenTelemetry

Register one set of observable instruments on an application-owned meter. The
application controls the SDK, resource attributes, readers and export endpoint.
The following function uses an already-configured `MeterProvider`, and keeps
the monitor running for the service lifetime.

```python
from koetaba import VadPool
from koetaba.metrics import PoolMonitor, register_opentelemetry


async def serve(run_app, provider, **pool_options):
    with VadPool(telemetry=True, **pool_options) as pool:
        async with PoolMonitor(pool, name="vad") as monitor:
            register_opentelemetry(provider.get_meter("koetaba"), monitor)
            try:
                await run_app(pool)
            finally:
                pool.close()
                monitor.refresh()
```

To set up an OTLP/HTTP exporter in the application's startup code, install
`opentelemetry-exporter-otlp-proto-http` and configure the OTLP environment
variables for your collector. One possible provider configuration:

```python
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter

# Run at application startup, not once per call.
provider = MeterProvider(
    metric_readers=[
        PeriodicExportingMetricReader(OTLPMetricExporter()),
    ]
)
# Use this provider in serve(). At process shutdown call provider.shutdown().
```

Use your existing provider if instrumentation is already configured. Set the
service and instance identity on the provider resource, not on the pool name.
Register once for the meter's lifetime: OpenTelemetry Python has no general
instrument-unregister API. Keep the provider and registered pool monitors alive
for the service lifetime; a stopped monitor remains observable until the provider
shuts down. Multiple monitors can be passed in the same registration call.
Do not export the same data through both backends into a single metric series.

## Metrics

Prometheus names have the prefix `koetaba_pool_`, and the `pool` label. OpenTelemetry
names have the prefix `koetaba.pool.` and the `koetaba.pool` attribute. For
OpenTelemetry, counters omit `_total` and durations omit `_seconds` (unit `s`).
Other instruments carry units `1`, `{window}` or `{batch}`. Backend translations
may add suffixes. The table uses Prometheus suffixes for Python pools.

| Suffix | Type | Meaning |
| --- | --- | --- |
| `active_streams` | Gauge | Live stream handles, including Pipecat analyzers, zero after shutdown |
| `accepted_windows_total` | Counter | Successfully submitted windows, including pending work |
| `aborted_windows_total` | Counter | Windows interrupted at shutdown or worker loss, a subset of cancellations |
| `resets_total` | Counter | Automatic Pipecat model-history resets |
| `last_progress_timestamp_seconds` | Gauge | Unix timestamp of the last observed completion change, zero until observed |
| `queue_seconds` | Histogram | Native submission to inference start, including batch formation |
| `inference_seconds` | Histogram | Time inside the model call, attributed to each window in that batch |
| `delivery_seconds` | Histogram | End of inference to receipt on the owning Python event loop |
| `worker_running` | Gauge | 1 while the native worker can score audio. 0 after it crashes or gets stuck |
| `closed` | Gauge | 1 if the pool is closed |
| `inflight_windows` | Gauge | Windows waiting for Python notification |
| `queued_windows` | Gauge | Windows waiting for native inference, including batch assembly |
| `queue_full_windows_total` | Counter | Rejected windows |
| `succeeded_windows_total` | Counter | Scores delivered to waiting callers |
| `inference_error_windows_total` | Counter | Errors delivered to waiting callers |
| `cancelled_windows_total` | Counter | Abandoned or interrupted accepted windows |
| `batches_total` | Counter | Batch notifications received |
| `windows_total` | Counter | Window notifications received |
| `batch_target_windows` | Gauge | Batch size that ends the wait, from the latest batch |
| `batch_wait_seconds` | Gauge | Longest wait of a window for others, from the latest batch |
| `batch_reason` | Gauge | [Why](tuning.md#let-the-pool-choose): 0 fixed, 1 learning, 2 sparse, 3 collecting, 4 late |
| `monitor_active` | Gauge | 1 while the periodic sampler is running |
| `sample_age_seconds` | Gauge | Seconds since the last successful stats sample |
| `progress_age_seconds` | Gauge | Seconds since a change in completed-window notifications was observed, or since monitor creation |

Counters accumulate from pool startup, and reset when the pool is replaced.
See the [pool statistics contract](guide.md#monitor-a-pool). Progress age is an
approximation at the sampling interval, not a measurement of inference latency.
The sampler also supports manual `monitor.refresh()` on the owning loop; in that
mode `monitor_active` remains zero. A sampler failure or stop leaves the most
recent snapshot visible; freshness continues to age even if the event loop stalls.

For a Python snapshot, `accepted == succeeded + inference_errors + cancelled
+ inflight`. Rejections never enter that equation. Do not add aborted windows
again. On close, outstanding scores are interrupted immediately while the worker
drains. Queue and inference histograms can therefore include more samples than
delivery. The synchronous meter path starts at registration and only includes
notifications received before close. The shared producer uses the native
phase counts, including queue and inference for work drained after close. Check each phase separately. Quantiles
cannot be summed to obtain an end-to-end percentile.

Histogram bounds in seconds are 0.00001, 0.000025, 0.00005, 0.0001, 0.00025,
0.0005, 0.001, 0.002, 0.005, 0.01, 0.02, 0.032, 0.05, 0.1 and 1, plus
overflow. On the meter path the SDK may override boundary advisories. On older SDKs
configure an explicit histogram View for these second-based measurements.

## Shared worker

With [one worker for several processes](shared-worker.md), attach the monitor
to the pool that you pass to `serve()`. The worker owns all numbers above. The
other processes have no pool, so do not export pool metrics from them, and do
not multiply or add up the worker's numbers by the number of processes.

```python
from koetaba import VadPool
from koetaba.metrics import PoolMonitor, PrometheusCollector
from koetaba.shared import serve


async def worker(path, registry, wait_until_stopped):
    with VadPool(telemetry=True) as pool:
        async with PoolMonitor(pool, name="vad") as monitor, serve(path, pool):
            registry.register(PrometheusCollector(monitor))
            await wait_until_stopped()
```

| What happens | What the worker counts |
| --- | --- |
| Two processes send one window each and both fit one batch | `windows_total` 2, `batches_total` 1, and 2 observations in each histogram |
| A process disconnects while its window is scored | The window succeeded. `cancelled_windows_total` counts callers inside the worker's process |
| The worker has no place for another call | Nothing here. `refused` in [`koetaba status`](shared-worker.md#watch-the-load) counts it |
| The queue is full | `queue_full_windows_total` |
| The worker restarts | Everything starts at zero, with a later start time in OpenTelemetry |

`delivery_seconds` ends when the worker's event loop has the score. It leaves
out the socket and the event loop of the other process. To know how long a
call waits, time `await stream.score(pcm)` there. Prometheus and OpenTelemetry
describe the same windows, so never add one to the other. The labels name the
pool only. They never contain a call, room, socket or process.

LiveKit Agents 1.9.6 and 1.9.7 need an OpenTelemetry SDK below 1.46, and
`PoolMetricProducer` needs 1.46.2 or later. They cannot share an environment.
Install Koetaba, both exporters and the newer SDK in an environment for the
worker alone, and keep the jobs in the one with LiveKit Agents. If the worker
has to run in the environment of the jobs, use Prometheus or
[register_opentelemetry](#opentelemetry). See
[what both exporters cost](../examples/observability/README.md#shared-worker-of-livekit-agents-jobs)
in such a worker.

## Rust and Go

In Rust, set the mode before constructing the worker. The Prometheus formatter
is built in. Enable the optional Cargo feature `otlp` for OTLP/HTTP JSON.

```rust
use koetaba::{Worker, WorkerConfig, metrics::TelemetryMode};

fn monitor(mut config: WorkerConfig) -> Result<String, koetaba::Error> {
    config.telemetry = TelemetryMode::Callback;
    let worker = Worker::new(config, |_batch| { /* deliver the scores */ })?;
    let metrics = worker.telemetry().unwrap();
    // Open streams and score audio here. Read the final snapshot after draining.
    worker.close()?;
    // With feature "otlp" you can also return metrics.otlp_json("vad").
    metrics.prometheus("vad")
}
```

Clone the telemetry handle for a scrape handler. It holds no audio and remains
readable after shutdown. `Callback` measures delivery through callback return.
With `Deferred`, use the batch's `timing.finished` clock and call
`metrics.delivered(finished.elapsed(), count)` once for each group actually
delivered. Use `reset()` when replacing a model history, and `reject()` only
for capacity refusals before calling `submit`.

In Go, use the matching [SDK](../bindings/go/README.md) and native library.

```go
func serve(runtimePath, modelPath string, run func(*koetaba.Worker) error) error {
    w, err := koetaba.NewMonitoredWorker(runtimePath, modelPath, 8, "vad")
    if err != nil { return err }
    defer w.Close()
    // In run, serve w.Prometheus() or send w.OTLPJSON() to your collector.
    return run(w)
}
```

In Go, active streams are allocated slots. `ReplaceStream` counts a reset.
Delivery ends when `Next` receives a result, so a slow consumer increases
delivery latency. Both exports use a separate metrics handle and are available
until close. Unread results are discarded on close. The basic ABI 1 constructor
remains usable with older libraries. Monitoring requires the optional symbols.

Both native formats export worker state, active streams, queue depth, in-flight
windows, last progress timestamp, accepted/rejected/delivered/aborted windows,
model errors, batch and reset counts, and the same three latency histograms.
Native inference errors count every failed window. Python sampler metrics,
`succeeded`, `cancelled` and `closed` are specific to Python. Concurrent
submissions can briefly move counters independently. Reconcile after draining.

The application owns transport. Serve Prometheus text with content type
`text/plain; version=0.0.4`, or POST the JSON string to the collector's
`/v1/metrics` endpoint with `Content-Type: application/json`. OTLP sums and
histograms are cumulative. Add service and instance resources in your collector.
Use distinct pool names for workers feeding the same resource. Neither formatter
opens a listener or sends data. Expose one native worker per scrape target so
that each metric family has one TYPE line.

## Alerts and dashboards

Import [grafana.json](../examples/observability/grafana.json) using Grafana's
dashboard import and select Prometheus. Filter by job, instance and pool. The
three latency panels require detailed timing. Add
[alerts.yml](../examples/observability/alerts.yml) to Prometheus `rule_files`.
Validate with `promtool check rules examples/observability/alerts.yml` before
reloading. The rules assume a one-second sampler and a 15-second scrape interval.
For an example service objective, track the proportion of windows whose queue
wait is at most 20 ms over five minutes. Choose the target fraction from your
service budget. This objective covers only queue delay.

```promql
rate(koetaba_pool_queue_seconds_bucket{le="0.02"}[5m])
  / ignoring(le) (rate(koetaba_pool_queue_seconds_count[5m]) > 0)
```

The recording rule `koetaba_pool:queue_within_20ms:ratio5m` evaluates this
expression. Idle pools have no ratio.

`mise run alerts` checks the rules with `promtool check rules` and replays
these outages with `promtool test rules examples/observability/alerts.test.yml`.
Samples arrive every 15 seconds.

| What happens | Series | Alert | Clears |
| --- | --- | --- | --- |
| The worker crashes with 9 windows waiting | `worker_running` 1 to 0, `inflight_windows` 9, `windows_total` flat | `KoetabaWorkerStopped` after 1 minute, `KoetabaNoProgress` after about 2 | Within a minute after the new worker scores windows. Counters that restart at zero raise nothing |
| The event loop or the sampler hangs | `sample_age_seconds` grows | `KoetabaSamplerStale` after 30 seconds over 5 | With the next sample |
| More calls than the worker can score | `queue_full_windows_total` grows | `KoetabaOverloaded` at once | 5 minutes after the last rejection |
| Inference fails | `inference_error_windows_total` grows | `KoetabaInferenceErrors` at once | 5 minutes after the last error |
| Calls wait longer than 20 ms | `queue_seconds_bucket{le="0.02"}` falls behind `queue_seconds_count` | None. Alert on `koetaba_pool:queue_within_20ms:ratio5m` with the target of your service | |

Tune the following expressions against your service SLO, sample
interval and scrape interval. Evaluate these per target and pool.

| Condition | Expression |
| --- | --- |
| Overload | `increase(koetaba_pool_queue_full_windows_total[5m]) > 0` |
| Inference failures | `increase(koetaba_pool_inference_error_windows_total[5m]) > 0` |
| Stale sampler | `koetaba_pool_sample_age_seconds > 5` |
| Stalled with pending work | `koetaba_pool_inflight_windows > 0 and koetaba_pool_progress_age_seconds > 5` |
| Unexpected worker stop | `koetaba_pool_worker_running == 0 and koetaba_pool_closed == 0` |
| Window throughput | `rate(koetaba_pool_windows_total[5m])` |
| Average batch occupancy | `rate(koetaba_pool_windows_total[5m]) / (rate(koetaba_pool_batches_total[5m]) > 0)` |

Also alert on missing scrape targets (`up == 0`). For Grafana, chart queue and
inflight depth alongside throughput, errors, rejection rate and batch occupancy.
A worker may be idle for a long time; progress age alone is not a failure.

## Safety and limitations

Create a monitor on the pool's owning event loop. The periodic sampler copies
immutable aggregate stats; HTTP and SDK collection threads read those snapshots
without calling into the worker or waiting for the asyncio loop. The default
interval is one second. Shorter intervals add more sampling work. Detailed timing is opt-in and has measurable cost.
If an SDK recorder raises, Koetaba reports the exception to the event loop and
disables that recorder so subsequent scores can still be delivered. The pool name must be a static ASCII identifier (1–64
characters); never put call IDs, tenant IDs, usernames or other unbounded values
in it. No audio, model state, individual call identifiers or credentials are
exported by this module. Keep collection restricted to trusted infrastructure.

This integration covers metrics only. Distributed traces and OpenTelemetry
logs are outside its scope. Batch occupancy is an average over observed counts.

## 日本語

Python の `VadPool` から Prometheus と OpenTelemetry の両方に、キューの深さ、
過負荷による拒否、推論エラー、完了数、ワーカー稼働状況などを出力できます。
`PoolMonitor` を非同期コンテキストで開始し、既存の監視基盤に登録します。
音声データや通話 ID は収集しません。通常利用時は追加依存も監視タスクも不要です。
`VadPool(telemetry=True)` で、キュー待ち、推論、配送の分布も測定します。
両方に詳細な分布を送るには、同じ `PoolMonitor` を `PrometheusCollector` と
[`PoolMetricProducer`](#shared-histograms-for-prometheus-and-opentelemetry)
に渡します。OpenTelemetry の Reader 作成時に
`metric_producers=[PoolMetricProducer(monitor)]` を指定し、同じプールへの
`register_opentelemetry` 呼び出しは外してください。Rust の累積ヒストグラムを
共有するため、各ウィンドウでの Python SDK 呼び出しが不要です。
従来の Meter 連携で OpenTelemetry の集計値だけが必要な場合は `register_opentelemetry(..., latency=False)`
を指定すると、Prometheus 側の分布を残したまま SDK の記録負荷を減らせます。
[ダッシュボード](../examples/observability/grafana.json)を読み込み、
データソースに Prometheus を指定してください。
