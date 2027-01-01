# Should I share Silero VAD inference?

Start with the number of simultaneous streams **per event loop** and the detector
actually running. A hundred calls across a hundred hosts cannot share a local pool.
A handful of calls with tight latency targets may be better off with stock Silero.
This is CPU voice activity detection. It does not transcribe or decide when a turn ends.

## Try the published package

Run in a new temporary directory. These commands use synthetic input, need no keys
and leave project dependencies alone. The first run downloads packages.
The examples pin the Koetaba release. Record the resolved versions from the report.

```sh
uv run --isolated --no-project --python 3.13 --with 'koetaba[pipecat]==0.1.1' python -m koetaba
uv run --isolated --no-project --python 3.13 --with 'koetaba[pipecat]==0.1.1' koetaba benchmark --calls 8,32 --json result.json
uv run --isolated --no-project --python 3.13 --with 'koetaba[pipecat]==0.1.1' koetaba benchmark --from result.json
```

Look for `OK  2 windows on two streams`. On failure run `koetaba doctor`
in the same environment. A smoke check proves installation only.
Inspect [the comparison rules](benchmarks.md#what-it-suggests) separately for
each load. Keep stock on errors, insufficient rounds, changed decisions, missed
work or a latency or memory regression beyond your budget. Repeat on representative
traffic before changing a service.

For the short commands in the guides below, install the CLI in a disposable
environment first. The Rust and LiveKit guides use their own setup.

```sh
uv venv --python 3.13 .venv
. .venv/bin/activate
uv pip install 'koetaba[pipecat]==0.1.1'
```

## Choose the experiment

- [Reduce Pipecat CPU time](pipecat-cpu.md) or [compare analyzer alternatives](analyzer-options.md).
- [Scale to 100+ calls](concurrent-calls.md) and [measure Silero memory](silero-memory.md).
- [Share inference between processes](onnx-sharing.md) or [measure LiveKit jobs](livekit-memory.md).
- [Batch in Rust](rust-batching.md) and [estimate infrastructure cost](voice-cost.md).

## Migrate and revert

On a test branch, preserve the original analyzer factory and parameters.
Follow the [factory diff](guide.md#pipecat) and compare [both pipelines](../examples/pipecat/README.md)
on the same inputs. Check ordered start/stop events, sample counts, hangup and errors.
To revert, route new calls to the old factory, drain active streams, then close the
pool and restore the previous dependency lock. Never change models mid-utterance.

## Coding agents

Read the [optimization skill](../skills/optimize-voice-agent/SKILL.md) or copy
the entire directory into your client's skill directory. Give it the workload,
latency budget and a sandbox. Example request:

> Identify the VAD bottleneck, compare the current detector with a shared pool,
> and show the measurements and reversible diff. Keep the baseline if inconclusive.

The [blind evaluation protocol](../tools/adoption/README.md) is for maintainers.
Do not include this page in a blind discovery prompt.
