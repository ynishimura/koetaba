# Koetaba roadmap

Koetaba is an alpha for developers sharing CPU-based Silero VAD
across concurrent calls. The first goal is to make a switch from a
per-call analyzer easy to test, observe and reverse. Turn prediction,
speech recognition and media transport stay in the host application.

## What to try today

- [Install the package](README.md#install) and run the silence check. Compare
  your existing application with the [Pipecat migration example](examples/pipecat/README.md).
- For one process per call, [compare LiveKit Agents jobs](examples/livekit-agents/LINUX.md)
  against both the SDK default and the explicit plugin. Include the worker
  in CPU and memory totals. Keep the Linux forkserver and model preloads.
  When the SDK has already loaded Silero, try
  [one SDK worker](examples/livekit-agents/SHARED_SDK.md) for the jobs.
  For [1–16 jobs](examples/livekit-agents/SMALL.md), compare the parent thread,
  [parent loop](examples/livekit-agents/FIRST.md) and
  [inline scoring](examples/livekit-agents/MATCHED.md). Check dispatch
  latency and separate the effect of releasing unused heap pages.
  Measure [continuous streams and hard resets](examples/livekit-agents/EQUAL.md)
  separately under the same memory policy. Compare memory at the start
  and peak of each run. Check [long turns and completed audio](examples/livekit-agents/STREAMING.md)
  separately from [repeated short utterances](examples/livekit-agents/SHORT.md).
- Run the original model first. If you try the [optional matrix model](docs/models.md#optional-matrix-model),
  compare speech events and latency on the same inputs and hardware.
- Observe [queueing, errors and interruptions](docs/metrics.md). Keep the
  previous analyzer available while evaluating a change.

## Before a stable release

Version 0.1.2 is an alpha. Its [one-hour trials](docs/benchmarks.md#one-hour-at-128-and-256-calls)
met the latency target at 128 and 256 calls, as did
[version 0.1.1](docs/benchmarks.md#version-011). [Version 0.1.0](docs/benchmarks.md#version-010)
missed it in one minute at 128.

| Area | What we need to demonstrate |
| --- | --- |
| Speech and stream isolation | Compare each stream to an independent analyzer. Check pauses, resets, cancellation, overload and failure during callback delivery. A new call must never inherit the previous call's state. |
| Process-per-job deployments | Run concurrent AgentServer jobs on Linux through room turnover and worker restarts. Compare per-job events, completed windows, CPU, memory and p99 against LiveKit Silero with the same prewarm policy. Record the concurrency at which sharing helps. |
| Latency | Measure the first reply after a reconnect separately. At 256 calls, the [p99 of version 0.1.2](docs/benchmarks.md#one-hour-at-128-and-256-calls) was 2.987 ms against a 20 ms target. Repeat the full replay on every release candidate. |
| Capacity and recovery | Report completed work, tail latency, peak memory and CPU under the same load. Check slow consumers, saturation, worker failure, restarts and recovery during an extended run. |
| Distribution | Test a clean source build and every advertised wheel on native platforms. Check dependency notices, registry ownership and model/runtime setup. See [platform coverage](QUALITY.md#platform-checks). |
| Operations | Validate alert thresholds and the cost of exporting both metrics formats on representative hosts. Document a tested rollback procedure. |

The [benchmark report](docs/benchmarks.md) describes the configurations that
produced the existing measurements. They predate some changes to the replay
pipeline. A short run does not verify sustained throughput or recovery.

## Experimental integrations

The [Go SDK](bindings/go/README.md), [LiveKit adapters](integrations/livekit-go/ADOPTION.md)
and [shared worker](docs/shared-worker.md) need further testing
under media loss, reconnects and slow consumers. Feedback about deployment
and compatibility is especially useful.

## Contributing evidence

When [reporting a result](CONTRIBUTING.md), include the revision, platform,
runtime, model, concurrent calls, worker count and queue settings. Use
synthetic or redistributable inputs and exclude real calls, identifiers,
secrets and machine-specific paths. Report vulnerabilities [privately](SECURITY.md).

See the [engineering checks](QUALITY.md) and [release checklist](RELEASING.md).
