# Koetaba roadmap

Koetaba is an alpha for developers sharing CPU-based Silero VAD
across concurrent calls. The first goal is to make a switch from a
per-call analyzer easy to test, observe and reverse. Turn prediction,
speech recognition and media transport stay in the host application.

## What to try today

- [Install the package](README.md#install) and run the silence check. Compare
  your existing application with the [Pipecat migration example](examples/pipecat/README.md).
- Run the original model first. If you try the [optional matrix model](docs/models.md#optional-matrix-model),
  compare speech events and latency on the same inputs and hardware.
- Observe [queueing, errors and interruptions](docs/metrics.md). Keep the
  previous analyzer available while evaluating a change.

## Before a stable release

Version 0.1.0 is an alpha. The 256-call latency target below was still open,
and the one-hour trials had not been repeated on its final code.

| Area | What we need to demonstrate |
| --- | --- |
| Speech and stream isolation | Compare each stream to an independent analyzer. Check pauses, resets, cancellation, overload and failure during callback delivery. A new call must never inherit the previous call's state. |
| Latency | Measure the first reply after a reconnect separately. At 256 calls, the [recorded p99](docs/benchmarks.md) was 48.541 ms against a 20 ms target. Repeat the full replay on the current code. |
| Capacity and recovery | Report completed work, tail latency, peak memory and CPU under the same load. Check slow consumers, saturation, worker failure, restarts and recovery during an extended run. |
| Distribution | Test a clean source build and every advertised wheel on native platforms. Check dependency notices, registry ownership and model/runtime setup. See [platform coverage](QUALITY.md#platform-checks). |
| Operations | Validate alert thresholds and the cost of exporting both metrics formats on representative hosts. Document a tested rollback procedure. |

The [benchmark report](docs/benchmarks.md) describes the configurations that
produced the existing measurements. They predate some changes to the replay
pipeline. A short run does not verify sustained throughput or recovery.

## Experimental integrations

The [Go SDK](bindings/go/README.md), [LiveKit adapters](integrations/livekit-go/ADOPTION.md)
and [shared worker](examples/shared-worker/README.md) need further testing
under media loss, reconnects and slow consumers. Feedback about deployment
and compatibility is especially useful.

## Contributing evidence

When [reporting a result](CONTRIBUTING.md), include the revision, platform,
runtime, model, concurrent calls, worker count and queue settings. Use
synthetic or redistributable inputs and exclude real calls, identifiers,
secrets and machine-specific paths. Report vulnerabilities [privately](SECURITY.md).

See the [engineering checks](QUALITY.md) and [release checklist](RELEASING.md).
