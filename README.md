<div align="center" markdown>

# ![Koetaba · 声束](docs/assets/banner.svg)

**Share Silero VAD inference across concurrent Pipecat calls**<br>
Use it from Rust, async Python or [Pipecat](https://github.com/pipecat-ai/pipecat).
Try the experimental [Go and LiveKit](#go-and-livekit) integrations.

[![PyPI](https://img.shields.io/pypi/v/koetaba?color=23805a)](https://pypi.org/project/koetaba/) [![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-23805a)](#compatibility)
[![MIT license](https://img.shields.io/badge/license-MIT-23805a)](LICENSE)

[日本語](README.ja.md) · [Documentation](docs/guide.md) · [Install](#install) · [Quick start](#quick-start) · [Benchmarks](docs/benchmarks.md) · [Changelog](CHANGELOG.md)

</div>

Koetaba (こえたば, “a bundle of voices”) batches Silero voice activity detection on the CPU using Rust.
If each Pipecat call creates its own `SileroVADAnalyzer`, model memory grows with concurrency.
Koetaba shares **one ONNX Runtime session** across calls on an event loop
and keeps **separate audio history and model state per stream**.

## Compare with stock Pipecat

Run the published release with [uv](https://docs.astral.sh/uv/) in an empty directory.
It uses generated audio and an isolated Python environment. No recordings or API keys required.

```sh
uv run --isolated --no-project --python 3.13 --with 'koetaba[pipecat]==0.1.1' \
  koetaba benchmark --calls 8,32 --json result.json --html report.html
```

Open `report.html` to compare CPU time, peak memory, reply p99 and speech decisions.
If the CLI says `keep the current analyzer` at your load, keep stock.
[How the CLI decides](docs/benchmarks.md#what-it-suggests)

| Deployment | Start here |
| --- | --- |
| Many calls on one event loop | [Share one pool and create one analyzer per call](#pipecat) |
| One process per call on the same host | [Test a shared worker](docs/shared-worker.md) including IPC costs |
| LiveKit Agents with bundled VAD | Start with the built-in detector. In [4–48 real room calls](examples/livekit-agents/ROOMS.md), `koetaba serve` used 5–17% more CPU time |

[Run both pipelines](examples/pipecat/README.md) · [Decide and roll back](docs/adoption.md) · [Coding agent skill](skills/optimize-voice-agent/SKILL.md)

## One hour at 128 concurrent calls

Compared with stock Pipecat, Koetaba used **58.3% less server CPU time** and
**78.0% less peak sampled RSS** with identical speech decisions. With a batch
wait of up to 3 ms, **reply p99 rose from 4.8 to 7.0 ms**.
This was one run per configuration on Linux ARM64 with four processes on eight
server vCPUs. The short comparison above uses different settings.

![Server cost of 128 calls for one hour. Average CPU use: Pipecat's analyzer 3.2 cores, Koetaba 1.3. Peak memory: 2,800 MiB and 616 MiB. Reply time at the 99th percentile: 4.8 ms and 7.0 ms.](docs/assets/results.svg)

[Read the results and their limits](docs/benchmarks.md). Koetaba is alpha
software. The API can change in minor releases before 1.0.

## Install

```sh
python -m pip install "koetaba[pipecat]"
python -m koetaba
```

Look for `OK  2 windows on two streams`. The check scores generated silence.
It needs no microphone, audio file or API key. The `pipecat` extra installs
Pipecat with its Silero model and ONNX Runtime. With CPython 3.11 to 3.14 on
Linux, Windows x86_64 or macOS 14+ on Apple silicon, you need no compiler.
See [compatibility](#compatibility) for other systems.

**Try it first.** [uv](https://docs.astral.sh/uv/) can run the same check
without changing your environment.

```sh
uv run --no-project --isolated --python 3.13 --with "koetaba[pipecat]" python -m koetaba
```

**Use it without Pipecat.** Install `koetaba` with ONNX Runtime and
[download the model](docs/models.md#with-python-only).

**Use it from Rust.** Add the crate and follow the
[runtime and model guide](docs/models.md) before scoring audio.

```sh
cargo add koetaba
```

**Install unreleased source.** This needs Git and [Rust 1.92+](https://rustup.rs/).
To pin a revision, put `@<full-commit-sha>` before `#subdirectory`, or append
`--rev <full-commit-sha>` for Cargo. If mise provides your Rust, put
`~/.cargo/bin` first in `PATH` for the Python build. Its shims reject the
downloaded `mise.toml`.

```sh
python -m pip install "koetaba[pipecat] @ git+https://github.com/ynishimura/koetaba.git#subdirectory=bindings/python"
cargo add koetaba --git https://github.com/ynishimura/koetaba.git
```

## Quick start

### Pipecat

[Replace SileroVADAnalyzer in an existing app](docs/silero-memory.md) · [Agent documentation index](llms.txt)

Share one pool and give every call its own analyzer.

```python
import asyncio
from koetaba import VadPool

async def main():
    with VadPool() as pool:
        calls = [pool.analyzer() for _ in range(2)]
        try:
            states = await asyncio.gather(*(c.analyze_audio(bytes(1024)) for c in calls))
            print([state.name for state in states])  # ['QUIET', 'QUIET']
        finally:
            await asyncio.gather(*(c.cleanup() for c in calls))

asyncio.run(main())
```

In a pipeline, pass `pool.analyzer()` wherever you passed
`SileroVADAnalyzer()`. On reconnect, keep the pool and create a fresh
analyzer so the new call starts with an empty history.
See the [Pipecat guide](docs/guide.md#pipecat) and a
[before and after app](examples/pipecat/README.md).
After `QueueFull` or `InferenceError`, check `analyzer.closed` before
[retrying a chunk](docs/guide.md#errors).

### Python without a framework

```python
import asyncio
from koetaba import VadPool

async def main():
    with VadPool(model_path="silero_vad.onnx") as pool:
        a, b = pool.stream(), pool.stream()
        print(await asyncio.gather(a.score(bytes(1024)), b.score(bytes(1024))))

asyncio.run(main())
```

Pass exactly 32 ms per window (512 samples, 1,024 bytes). Your application
buffers partial audio and turns probabilities into speech events. The
[LiveKit example](examples/livekit/README.md) shows both for room tracks.

### Rust

```rust,no_run
use koetaba::{Worker, WorkerConfig};
use std::sync::mpsc;

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let (tx, rx) = mpsc::channel();
    let config = WorkerConfig::new("libonnxruntime.so", "silero_vad.onnx");
    let worker = Worker::new(config, move |batch| {
        let _ = tx.send(batch); // runs on the inference thread
    })?;
    let call = worker.open();
    call.submit(42, &[0; 1024])?; // your token for this window
    worker.close()?; // finish accepted work

    for batch in rx {
        for (token, score) in batch.tokens.into_iter().zip(batch.scores?) {
            println!("window {token}: {score}");
        }
    }
    Ok(())
}
```

[`PcmFramer`](src/framing.rs) turns packets of any size into windows.

## When to use it

Use Koetaba when dozens of calls in one process run Silero on the CPU,
or when separate agent processes on one host each load their own model.

Look elsewhere when you have

- a handful of calls. Sharing a session saves little, and waiting for a
  batch can add latency.
- LiveKit Agents jobs that use its bundled detector. [In real rooms](examples/livekit-agents/ROOMS.md)
  with 4 to 48 calls, `koetaba serve` used 5 to 17% more CPU time.
- audio that you cannot convert to mono PCM16LE at 16 kHz or
  [8 kHz](docs/models.md#8-khz-audio).
- a GPU to run the model on. Koetaba uses the CPU only.
- a need for turn detection, diarization or transcription. Koetaba returns
  speech probabilities, or Pipecat speech states through its adapter.

| Alternative | How it differs |
| --- | --- |
| [silero-vad](https://github.com/snakers4/silero-vad) | The model's own Python package. Simplest for files or a few streams. It depends on PyTorch, and you manage state and batching. |
| Pipecat's `SileroVADAnalyzer` | Built into Pipecat, with one ONNX Runtime session per call. |
| [py-webrtcvad](https://github.com/wiseman/py-webrtcvad) | A small classic detector without a neural model. Yes or no per 10, 20 or 30 ms frame, at 8 to 48 kHz. |

## How it works

![Pipecat's analyzer runs one session per call. Koetaba runs one session for all calls and keeps a separate state for each.](docs/assets/overview.svg)

Each call keeps its own audio history and model state, so its scores match a
call that runs alone. A Rust thread collects waiting windows from up to eight
calls and scores them in one inference.
[See how a batch forms](docs/how-it-works.md), or watch it live on your computer
with the [demo](examples/demo/README.md) (from 0.1.1).

### Optional matrix model

If scoring takes up much of your CPU time, you can
[convert Silero v6.2.3 offline](docs/models.md#optional-matrix-model)
and pass the checked file to `VadPool(model_path="matrix.onnx")`.
The original model stays the default. In an
[eight-stream Pipecat test](docs/benchmarks.md#matrix-model-on-eight-streams)
on an Apple M2 Max, switching models within Koetaba reduced process CPU time
in seven of eight pairs with no batch wait. The median reduction was 11.7%.
Check scores and timing on your target CPU.

## Go and LiveKit

- Add the experimental [Go SDK](bindings/go/README.md#install) with
  `go get github.com/ynishimura/koetaba/bindings/go`. It builds with cgo and
  loads a prebuilt library, so you do not need Rust. The
  [Go example](examples/go/README.md#feed-short-frames-from-an-rtc-track)
  accepts 10 ms and 20 ms PCM packets per track.
- Forward Opus packets from your existing LiveKit room to the
  [Go adapter](integrations/livekit-go/README.md#install), added with
  `go get github.com/ynishimura/koetaba/integrations/livekit-go`, or try the
  [standalone subscriber](examples/livekit-go/README.md).
  When the same RTP source resumes, `track.ResetAudio()` resets the Opus
  decoder in place and discards stale scores. If a new source reuses the
  track, stop the old reader before calling
  [`track.Reset()`](integrations/livekit-go/README.md#loss-pauses-and-reconnects).
  The [local room check](examples/livekit-go/LOOPBACK.md) covers signaling
  recovery, missing packets and resuming after silence with Opus DTX.
- Install the optional [LiveKit Agents plugin](examples/livekit-agents/README.md)
  in a Python 3.13 `AgentSession` with
  `python -m pip install 'koetaba-livekit-agents[silero]'`, and run
  `python -m livekit.plugins.koetaba` for a local check without credentials.
  For separate jobs, install Koetaba 0.1.1 or later, run
  `koetaba serve ~/.koetaba/vad.sock --livekit` in a private directory
  and use [`KoetabaVAD.shared(path, on_error=failed)`](examples/livekit-agents/README.md#share-a-worker-across-jobs).
  With [`fallback=True`](examples/livekit-agents/README.md#when-the-worker-fails)
  a call goes on with LiveKit's bundled Silero if the worker fails.
  Both `shared` and `silero_defaults` default to the explicit plugin's
  policy. Pass `policy="builtin"` for the bundled VAD's speech rules in Agents 1.9.7.
  For one real-time stream per job,
  [`KoetabaVAD.inline(on_error=failed)`](examples/livekit-agents/README.md#reuse-the-bundled-model)
  needs no separate worker. Check event-loop latency before adopting it.


### LiveKit results by deployment

**LiveKit Agents can keep one process per job.** The
[parent-loop worker](examples/livekit-agents/EQUAL.md#use-the-shared-worker)
uses the SDK's Silero model and keeps a separate history for each call.
Even the first job sends every complete window over a Unix socket.

The [Linux comparison with bundled Silero](examples/livekit-agents/STREAMING.md)
counts the parent, jobs, forkserver and resource tracker. Both sides
disable model preload for VAD-only use and leave the heap policy alone.
In a 4.16 s uvloop replay, the shared worker reduced CPU time and peak
PSS in both orders at 2, 4, 8, 16, 32 and 64 jobs. At 64 jobs the
median savings were **18.6% CPU time and 143 MiB of peak PSS**.
These short runs cannot predict long-term capacity.

For a [single long turn](examples/livekit-agents/STREAMING.md#one-long-turn-in-one-job)
on one vCPU with standard asyncio, four 24.96 s replays with no resets
saved a median of 11.9% CPU time and 0.82 MiB of peak PSS. Both fell in
three of the four pairs. When both sides kept the completed frame for a
downstream consumer, both fell in two more pairs.

With [six short utterances in one continuous call](examples/livekit-agents/SHORT.md)
on one vCPU, the updated worker saved a median **8.0% CPU time and
123.5 KiB of peak PSS** in four 24.96 s pairs. Peak PSS fell in all four
and CPU time fell in three. Median event p99 went from 8.57 to 8.37 ms.
The memory difference is about 0.05% of the 257 MiB process tree.
In the three-turn uvloop test on eight vCPUs, both fell in only one of
four pairs. Check your own workload before sizing a deployment.

Earlier comparisons cover [a worker thread](examples/livekit-agents/SMALL.md),
[explicit resets](examples/livekit-agents/EQUAL.md) and
[heap trimming](examples/livekit-agents/FIRST.md).
Use a reset only for a real boundary because it discards speech context.

For fault isolation use a [separate process](examples/livekit-agents/SHARED_SDK.md).
In four short Linux trials at 64 jobs, both sides used uvloop and
normal SDK preload. The shared worker used less CPU and memory in all
four pairs, with median savings of 16.2% CPU time and 1.40% peak
PSS against bundled Silero. With asyncio, three of four pairs
saved both. In three 62.4-second pairs with uvloop and normal preload,
median savings were 12.9% CPU time and 0.35% peak PSS. CPU time
varied widely and peak PSS rose in one pair. See
[all pairs and latency](examples/livekit-agents/SHARED_SDK.md#measurement).

For the explicit Silero plugin, one [ONNX worker](examples/livekit-agents/LINUX.md#six-rounds-with-version-011)
for all jobs used 23.9% less CPU time and 37.0% less peak PSS at 64 jobs, the
median of six rounds with version 0.1.1 on an Intel iMac. It used less CPU time
from 8 jobs and more at one and two. Bundled Silero used less CPU time and memory
than this worker at every load. See also
[inline scoring](examples/livekit-agents/MATCHED.md) and the
[macOS results](examples/livekit-agents/JOBS.md).

## Compatibility

| | Supported |
| --- | --- |
| Audio | 16 kHz mono PCM16LE. From version 0.1.1 also [8 kHz](docs/models.md#8-khz-audio) |
| Python | CPython 3.11 or newer. The `pipecat` extra covers 3.11 to 3.14. |
| Rust | 1.92 or newer |
| Pipecat | 1.13 to 1.19 |
| ONNX Runtime | 1.24 or newer |
| Wheel build targets | Linux x86_64 and ARM64 (glibc 2.28), macOS on Apple silicon, Windows x86_64 and ARM64 |

- Alpine Linux, Intel Macs, PyPy and free-threaded Python have no wheels.
- The ONNX Runtime wheel for macOS requires macOS 14.
- On Windows ARM64, some of Pipecat's own dependencies have no wheels. The
  `pipecat` extra needs Rust and the Visual Studio C++ tools with Clang there.
  Koetaba without Pipecat needs no compiler.
- The Rust crate requires exactly `ort` 2.0.0-rc.15. Cargo allows one version
  of `ort` per build, so it cannot join an application that uses another.
- One process can load one ONNX Runtime library.

The [platform checks](QUALITY.md#platform-checks) list what was tested and how.

## Documentation

See the [roadmap](PRODUCT_QUALITY_ROADMAP.md) for open questions and verification plans.

| | |
| --- | --- |
| [Run Koetaba in a service](docs/guide.md) | Stream lifecycle, Pipecat, errors and monitoring |
| [Prometheus and OpenTelemetry](docs/metrics.md) | Python, Rust and Go metrics, shared Python latency histograms, [Grafana dashboard](examples/observability/grafana.json) and alerts |
| [Choose settings](docs/tuning.md) | Calls per process and batch wait, with measured values |
| [Share one worker between processes](docs/shared-worker.md) | One model for every agent process on a host, also as a [container image](docker/README.md) |
| [Runtime and model](docs/models.md) | Downloads, checksums and telemetry |
| [Python API](docs/api.md) and [Rust API](src/lib.rs) | Every public name |
| [How it works](docs/how-it-works.md) | Batching, state and delivery |
| [Questions and answers](docs/faq.md) | Accuracy, 8 kHz audio, privacy and limits |
| [Benchmark results](docs/benchmarks.md) | Data, method and limits |

Examples cover [Pipecat](examples/pipecat/README.md), [LiveKit](examples/livekit/README.md),
[Rust](examples/pcm.rs) and [Go](examples/go/README.md).

To take part, see [contributing](CONTRIBUTING.md), [support](CONTRIBUTING.md#support)
and [security](SECURITY.md).

## License

Koetaba is available under the [MIT License](LICENSE). It does not bundle
Pipecat, ONNX Runtime or the Silero model, which keep their own licenses.
Koetaba is an independent project. It is not affiliated with or endorsed by
Silero, Pipecat, LiveKit or Microsoft.
