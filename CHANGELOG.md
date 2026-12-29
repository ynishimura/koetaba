# API compatibility and changes

## Version policy

The Rust crate and the Python wheel share one version. Check an installation
with `python -m koetaba --version` or `koetaba.__version__`. The Go SDK uses
the version of the crate it is built from.

Patch releases preserve documented call signatures, input formats and stream
lifecycle. Until 1.0, a minor release can change them, with a migration
example here. Pin the minor series during that period, for example
`koetaba>=0.1,<0.2`. After 1.0, only major releases break the API.

Every pull request runs [code from the last release](QUALITY.md#compatibility-with-the-last-release)
against the new build.

The public surface covers the Rust crate's public exports, the documented
Python names in `koetaba.__all__` and `koetaba.metrics.__all__`,
`SharedVADAnalyzer` and the documented
CLI flags. Read named fields on snapshots so new metrics can be added.
Match errors by type.
Private modules such as `_native`, exception text, the experimental
[Go SDK](bindings/go/README.md) and example code can change independently. The Pipecat adapter
supports 1.13 to 1.19. Run the [migration comparison](examples/pipecat/README.md)
when changing its dependency range.

## Unreleased

- Add the `koetaba` command. `koetaba doctor` explains an installation that
  does not work and can print [JSON](docs/api.md#command-line).
- Add `koetaba benchmark`, which [compares](docs/benchmarks.md#compare-on-your-machine)
  CPU time, memory and latency with stock Pipecat on your machine. It shows
  no savings when a reply, a window or a speech decision differs, suggests
  only settings that it ran, and can save a JSON file and an HTML page.
- Add `koetaba serve` and `koetaba.shared.RemotePool`. Processes on one Linux
  or macOS host can [share one worker](docs/shared-worker.md) over a Unix
  socket, with Pipecat, LiveKit Agents or raw PCM. `koetaba status` shows the
  load. Experimental.
- Say [what a shared worker counts](docs/metrics.md#shared-worker), and
  replay outages against the example Prometheus alerts.
- Add an example that [recovers from a failed worker](examples/recovery/README.md)
  and uses stock Silero in the meantime. Experimental.
- Add [8 kHz audio](docs/models.md#8-khz-audio) with `VadPool(sample_rate=8000)`,
  `RemotePool(path, sample_rate=8000)` and `WorkerConfig::sample_rate`. The
  default stays 16 kHz.
- Add `VadPool(latency_budget_ms=...)` and `WorkerConfig::latency_budget`, which
  [choose the batch wait](docs/tuning.md#let-the-pool-choose) from the recent
  load. Off by default. `PoolStats` and the metrics show the current choice.
- Add a [live demo](examples/demo/README.md) that shows which calls share an
  inference, on your computer and without a microphone.
- Add a [container image](docker/README.md) of that worker for Linux x86_64 and
  ARM64. It runs without root, network or a bundled model.
- Describe how to [upgrade and roll back](docs/guide.md#upgrade-and-roll-back)
  with calls running, and rehearse it against the last release for every change.
- Check the CPU, checksums and exact contents of every wheel and Go archive
  before a release, and add provenance to the Go archives. The release notes
  and files on GitHub now appear after all other uploads.

## LiveKit Agents plugin 0.1.1

- Package the optional [Python plugin](examples/livekit-agents/README.md)
  independently of the core wheel. Support Koetaba 0.1.x, Python 3.13 and
  LiveKit Agents 1.9.6 or 1.9.7.
- Add the `silero` extra, `silero_pool()` and a local installation check.
  The regular constructor and `silero_defaults(pool)` still accept a
  caller-supplied pool.

## Go SDK 0.1.0

- Add the experimental [Go SDK](bindings/go/README.md#install) with `go get` and
  download a prebuilt library for Linux or macOS. Rust is not needed. The
  library is built from the 0.1.0 crate.
- Add the experimental [LiveKit adapter](integrations/livekit-go/README.md#install)
  with `go get`. It has the same version and needs libopus.

## 0.1.0

First release on PyPI and crates.io. This is an alpha with two known gaps.

- At 256 calls the first reply after a reconnect took
  [48.5 ms at p99](docs/benchmarks.md#one-hour-at-128-and-256-calls), above the
  20 ms target. At 128 calls it took 3.3 ms.
- Those one-hour trials ran on earlier code and have not been repeated on this
  version. Measure your own load before relying on a call count.

What it contains:

- Prepare an optional [FP32 matrix model](docs/models.md#optional-matrix-model)
  from Silero v6.2.3 and check it with `mise run matrix`. Existing applications
  keep their original model until they select the converted file.
- The LiveKit Go adapter now resets the Opus decoder in place. It ignores
  pre-reset results as they arrive without scanning every pending window.
- The Pipecat replay uses a single pipeline stage for both engines and records
  the reconnect at the first-reply p99 in
  [`join_p99_sample`](docs/benchmarks.md#reading-a-reconnect).
- The experimental [Go SDK](bindings/go/README.md) now loads a prebuilt
  shared library at runtime. Existing callers using `NewWorker` must set
  `KOETABA_LIBRARY` to its absolute path. Remove the old static archive build
  from application builds.
- Forward existing Opus subscriptions to the [Go adapter](integrations/livekit-go/README.md).
  Use `SubmitRTPAt` and `Expire` to end stale speech on missing media,
  and `ResetAudio` to discard pending results across signaling pauses.
  Python applications can install the [Agents plugin](examples/livekit-agents/README.md)
  and import `KoetabaVAD` from `livekit.plugins.koetaba`.
  Agents 1.9.6 and 1.9.7 can opt into `KoetabaVAD.silero_defaults(pool)`.
  Speech durations now exclude the trailing silence used to confirm an end.
- Share one Silero ONNX Runtime session across concurrent 16 kHz PCM16LE
  streams, with separate history per call, from Rust, async Python or Pipecat.
- Replace Pipecat's Silero analyzer with `pool.analyzer()`. Scores, states
  and resets match on Pipecat 1.13 to 1.19.
- Match overload, shutdown, closed streams and model failures by type:
  `SubmitError` and `Error` in Rust, `QueueFull`, `PoolClosed`,
  `StreamClosed` and `InferenceError` in Python.
- Read queue depth, rejections and outcomes with `VadPool.stats()` or
  `Worker::stats()`.
- Export Python pool statistics and sampler freshness through optional
  [Prometheus and OpenTelemetry metrics](docs/metrics.md). No exporter,
  network traffic or sampling task is enabled by default.
- Add active stream, acceptance, interruption, progress and reset metrics.
  Enable Python timing with `VadPool(telemetry=True)`. The three new
  `PoolStats` fields are appended. Read named fields instead of unpacking a
  fixed number of values. Rust and Go workers can expose Prometheus text
  and OTLP/HTTP JSON. Rust struct literals for `WorkerConfig` need the new
  `telemetry` field. Exhaustive `BatchResult` patterns need `timing` or `..`.
  See [dashboard and alerts](docs/metrics.md#alerts-and-dashboards).
- Share native latency histograms between Prometheus and OpenTelemetry
  with [`PoolMetricProducer`](docs/metrics.md#shared-histograms-for-prometheus-and-opentelemetry).
  Attach it to an SDK reader in place of per-window meter recording. Existing
  meter registration remains available for older SDKs and custom Views.
- Turn ONNX Runtime telemetry off.
- Retry a Pipecat chunk when its first window fails. Check
  [`analyzer.closed`](docs/guide.md#errors) to detect partial consumption.
- Reject invalid probabilities before updating stream history. Report
  invalid batch settings as `ValueError` and identify missing assets in
  one CLI diagnostic.
- Support CPython 3.11 or newer, Rust 1.92 or newer and ONNX Runtime 1.24
  or newer.
