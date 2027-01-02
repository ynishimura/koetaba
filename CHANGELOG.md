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

## 0.1.2

Code written for 0.1.1 needs no change. This is still an alpha.

In [one-hour trials of this version](docs/benchmarks.md#one-hour-at-128-and-256-calls)
Koetaba met the 20 ms target in every minute with 128 and 256 Pipecat calls. At 128
calls it used 58.3% less CPU time and 78.0% less peak memory than Pipecat's own
analyzer. Its replies took 7.0 ms at p99, against 4.8 ms.

- Add an experimental [backend without ONNX Runtime](docs/models.md#native-backend).
  Select it with `VadPool(backend="native")`, `koetaba serve --backend native` or
  `WorkerConfig::native`. It scores on the calling thread, in Rust with
  `Stream::score`. ONNX Runtime stays the default.
- The Pipecat adapter measures volume without filtering the same audio again. The
  volume and all speech decisions stay the same. Nothing to change in your code.

## 0.1.1

Processes on one host can now share one detector, and the `koetaba` command
explains an installation and compares it with your current one. Code written for
0.1.0 needs no change, and new options are off until you set them. This is still
an alpha.

In [one-hour trials of this version](docs/benchmarks.md#version-011)
the first reply after a reconnect took 2.9 ms at p99 with 256 Pipecat calls, and no
minute missed the 20 ms target with 128 or 256. At 128 calls Koetaba used 57.8% less
CPU time and 77.3% less peak memory than Pipecat's own analyzer. Its replies took
6.8 ms at p99, against 4.6 ms.

New commands:

- `koetaba doctor` explains an installation that does not work and can print
  [JSON](docs/api.md#command-line).
- `koetaba benchmark` [compares](docs/benchmarks.md#compare-on-your-machine)
  CPU time, memory and latency with stock Pipecat on your machine. With
  `--profile livekit` it [compares the detectors](docs/benchmarks.md#livekit-agents-jobs)
  for LiveKit Agents jobs on Linux. It shows no savings when a reply, a window
  or a speech decision differs, suggests only settings that it ran, and can save
  a JSON file and an HTML page.

One worker for several processes, experimental:

- `koetaba serve` and `koetaba.shared.RemotePool` let processes on one Linux or
  macOS host [share one worker](docs/shared-worker.md) over a Unix socket, with
  Pipecat, LiveKit Agents or raw PCM. `koetaba status` shows the load.
- A [container image](docker/README.md) of that worker for Linux x86_64 and
  ARM64 runs without root, network or a bundled model.
- An example [recovers from a failed worker](examples/recovery/README.md) and
  uses stock Silero in the meantime.
- `await stream.reset()` on a remote stream starts a new history on the same
  connection. A stream that lost its worker says so in `StreamClosed`, also when
  no window was waiting.
- 48 calls on a shared worker keep their pace
  [next to clients that misbehave](docs/shared-worker.md#overload), and two LiveKit
  Agents jobs recover [from packet loss, outages and a killed worker](examples/livekit-go/LOOPBACK.md#agents-that-share-a-worker).
- [Real LiveKit rooms](examples/livekit-agents/ROOMS.md) compare detectors for
  minutes or an hour. `koetaba serve` used more CPU time than the detector that
  LiveKit Agents bundles, 12.8% more in an hour with 32 calls. On hosted machines the
  worker on AgentServer's event loop used less in 44 of 48 pairs, and with paired
  requests 9.1% less [with 48 calls](examples/livekit-agents/ROOMS.md#five-setups-with-48-calls)
  on a larger one.
- See [what a shared worker counts](docs/metrics.md#shared-worker) and
  [what exporting it costs](examples/observability/README.md#shared-worker-of-livekit-agents-jobs).

Audio and scheduling:

- [8 kHz audio](docs/models.md#8-khz-audio) with `VadPool(sample_rate=8000)`,
  `RemotePool(path, sample_rate=8000)` and `WorkerConfig::sample_rate`. The
  default stays 16 kHz.
- `VadPool(latency_budget_ms=...)` and `WorkerConfig::latency_budget`
  [choose the batch wait](docs/tuning.md#let-the-pool-choose) from the recent
  load. Off by default. `PoolStats` and the metrics show the current choice.
- The native pool is loaded when a program first asks for it. A process that
  only uses `koetaba.shared` as a client never loads it.

Learning and operating:

- A [live demo](examples/demo/README.md) shows which calls share an inference,
  on your computer and without a microphone.
- The guide describes how to [upgrade and roll back](docs/guide.md#upgrade-and-roll-back)
  with calls running. Every change rehearses it against the last release.
- The example Prometheus alerts are replayed against recorded outages.
- Before a release, the CPU, checksums and exact contents of every wheel and Go
  archive are checked, and Go archives have provenance. The release notes and
  files on GitHub now appear after all other uploads.

The [LiveKit Agents plugin](examples/livekit-agents/README.md) has a version of
its own, and its changes are below.

## LiveKit Agents plugin 0.1.1

The first version of the optional [Python plugin](examples/livekit-agents/README.md)
on PyPI. It is separate from the core wheel and supports Koetaba 0.1.x, Python
3.13 and LiveKit Agents 1.9.6 or 1.9.7. Everything that shares a worker needs
Koetaba 0.1.1.

- The `silero` extra, `silero_pool()` and a local installation check. The
  regular constructor and `silero_defaults(pool)` accept a pool of your own.
- [Share one worker across jobs](examples/livekit-agents/README.md#share-a-worker-across-jobs)
  with `koetaba serve --livekit` and `KoetabaVAD.shared()`. A job environment
  can check the socket without model dependencies. `koetaba serve --uvloop` is
  optional. In [six rounds](examples/livekit-agents/LINUX.md#six-rounds-with-version-011)
  with 64 jobs it used 23.9% less CPU time and 37.0% less peak memory than Silero in
  every job. The detector that LiveKit Agents bundles used less of both at every load.
- `KoetabaVAD.shared(..., fallback=True)` keeps a call running
  [when the shared worker fails](examples/livekit-agents/README.md#when-the-worker-fails).
  The job goes on with the Silero model that LiveKit Agents bundles. Off by default.
- `KoetabaVAD.shared(..., policy="builtin", paired=True)` sends
  [two windows in one request](examples/livekit-agents/SHARED_SDK.md#send-two-ready-windows-together)
  when one packet completes both. It needs a worker with the model of the SDK, not
  `koetaba serve`. With [48 rooms](examples/livekit-agents/ROOMS.md#five-setups-with-48-calls)
  it saved 36% of the requests and 3.1% of the CPU time.
- `policy="builtin"` follows the decision rules of the Silero VAD that LiveKit
  Agents 1.9.7 bundles, with its 500 ms prefix and 60 s speech buffer. The rules
  of the plugin stay the default. A hard flush with `policy="builtin"` discards
  active speech without an end event and restarts the sample clock. See
  [the matched trials](examples/livekit-agents/EQUAL.md).
- `KoetabaVAD.inline()` uses LiveKit's bundled model in the process of one call,
  as an [option](examples/livekit-agents/MATCHED.md).
- [`SharedSileroWorker`](examples/livekit-agents/SHARED_SDK.md) serves up to 64
  calls with the native model of the SDK from one process, or from
  [a thread](examples/livekit-agents/SMALL.md) of a small deployment.
  [`LoopSileroWorker`](examples/livekit-agents/FIRST.md) does so on the event loop
  of the parent. `SharedSileroWorker(path, cpu=...)` keeps the worker
  [on one Linux CPU](examples/livekit-agents/SHARED_SDK.md#keep-the-selector-on-one-linux-cpu).
  Several of them in one parent can
  [split the calls across threads](examples/livekit-agents/SHARED_SDK.md#split-the-calls-across-threads).
  Workers load the model before they accept audio, and `stats()` returns their
  counters. Applications can call `release_idle_pages()` after startup on glibc.
- Shared 16 kHz mono jobs join short packets before they wake the scoring task,
  and use one copy of the audio for scoring and events. See
  [the short-turn replay](examples/livekit-agents/SHORT.md) and the
  [VAD-only setup](examples/livekit-agents/BUILTIN.md).
- A [Linux example](examples/livekit-agents/MATCHED.md#experimental-rust-worker)
  serves the same clients directly from Rust.

## Go SDK 0.1.1

- The archives are built from the 0.1.1 crate and carry provenance. The SDK's
  interface is unchanged.
- The [LiveKit example](examples/livekit-go/LOOPBACK.md) subscribes again when a
  restart of the media connection failed, which the LiveKit SDK does not do.

## Go SDK 0.1.0

- Add the experimental [Go SDK](bindings/go/README.md#install) with `go get` and
  download a prebuilt library for Linux or macOS. Rust is not needed. The
  library is built from the 0.1.0 crate.
- Add the experimental [LiveKit adapter](integrations/livekit-go/README.md#install)
  with `go get`. It has the same version and needs libopus.

## 0.1.0

First release on PyPI and crates.io. This is an alpha with two known gaps.

- At 256 calls the first reply after a reconnect took
  [48.5 ms at p99](docs/benchmarks.md#before-the-first-release), above the
  20 ms target. At 128 calls it took 3.3 ms.
- Those one-hour trials ran on earlier code and have not been repeated on this
  version. Measure your own load before relying on a call count.

[Trials of this version](docs/benchmarks.md#version-010) followed after the
release. The first reply took 3.1 ms at p99 with 256 calls. One minute with 128
calls missed the target.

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
