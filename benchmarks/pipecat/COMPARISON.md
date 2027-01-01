# Shared worker vs. Pipecat 1.19.0

In the 32-call replay, dispatching ready windows reduced server CPU time
by 20.6%. Allowing up to 1 ms of collection time reduced it by 24.9%.
With light traffic an extra wait can increase latency. Keep zero wait as
the default and measure your deployment before increasing it.

See the [Linux follow-up](LINUX.md) for the 64-call investigation and current completion delivery.

## Continuous comparison

[GitHub Actions](https://github.com/ynishimura/koetaba/actions/workflows/benchmark.yml)
runs a short comparison on the public repository after relevant changes to
`main`, on Mondays at 07:17 JST (Sunday 22:17 UTC), or manually on `main`.
Owner-authored pull requests from this repository that edit the workflow
also run a preview. Check the event and commit in the run before comparing
a preview with a result on the default branch.
The job uses a single standard Ubuntu runner, generated speech and the
original model. It alternates stock Pipecat, the default ready worker and the
[native backend](../../docs/models.md#native-backend) over four rounds at each
of 1, 16 and 32 calls, with 240 frames per call.

Look at the job summary for paired CPU savings, pipeline and reply p99,
and trials over 20 ms. Download the JSONL, summary JSON and environment
information within 90 days. Compare runs with matching fixture hashes,
versions and hardware. A busy runner can shift timings, so the comparison
does not block merges or establish release capacity. Mismatched work,
missing controls and state differences fail the comparison itself.

## Against the last release

The [paired comparisons workflow](../../.github/workflows/performance.yml)
measures this checkout and the last published version in turn on Linux x86_64
and ARM64, with six pairs at 8 and 32 calls. Start it on a branch or on `main`
before a release:

```sh
gh workflow run performance.yml --ref main
```

[`releases.py`](releases.py) starts one process per trial and gives both
versions the same server, client and audio. Different speech decisions fail the
comparison. Timing does not, because the machines have other tenants. If CPU
time rose in most pairs on both systems, repeat it on a quiet machine. It does
not replace the [one-hour trials](../../QUALITY.md#reproduce-the-linux-evidence).

## Reproduce locally

From the repository root, prepare a local fixture as described in the
[baseline guide](README.md). The default voice fixture uses macOS.

```sh
./scripts/ci --pipecat
export PYTHONPATH="$PWD/bindings/python/python"
cd benchmarks/pipecat
.venv/bin/python compare.py --calls 32 64 --frames 240 --rounds 4 --out .audio/current.jsonl
.venv/bin/python comparison.py .audio/current.jsonl
.venv/bin/python comparison.py .audio/current.jsonl --json
.venv/bin/python compare.py --calls 32 --frames 800 --rounds 2 --modes stock ready wait1 --out .audio/long.jsonl
.venv/bin/python compare.py --calls 1 8 --frames 160 --rounds 2 --modes stock ready wait1 --out .audio/small.jsonl
```

Supply a fresh output path. Each file contains one record per trial.
The report rejects missing controls, mismatched window counts or different
per-call state sequences. It runs on saved files with the Python standard
library. For example, run `uv run --no-project --python 3.13 python comparison.py results/compare-m2-max.jsonl`.

## Workload and controls

The [WebSocket workload](README.md) ran on a shared M2 Max with macOS
26.7.2, CPython 3.13.18, Pipecat 1.19.0 and ONNX Runtime 1.32.0. The Rust
extension was built in release mode. Stock and native workers use the same
Silero model, one intra-op thread and one inter-op thread per session.
Each trial warms up all calls with 800 ms of silence before measuring,
then drains every response. The client runs separately. Each server trial
uses one process with concurrent calls. The comparison rotates the mode
order and reverses the order of the call counts in alternate rounds.

- **stock** uses one Pipecat SileroVADAnalyzer with its own ONNX session
  and executor per call. The Python runtime runs in a separate interpreter
  from the Rust runtime. Both record the same counters without the optional
  per-thread CPU timers used in the earlier on/off experiment.
- **single** uses the shared Rust worker, one window per inference.
- **ready** groups up to eight distinct streams already queued.
- **wait1** waits up to 1 ms from the oldest request's arrival to collect
  up to eight distinct streams. A second window of a stream stops collection.

CPU/core is server process CPU time divided by elapsed time. 100% means
one logical CPU. CPU saved is the median of the within-round reductions
in process CPU time relative to stock at the same load. The other timing
columns show medians of individual trial statistics. Pipe p99 measures
decoded input to processor completion. RTT p99 includes client scheduling
lag and measures scheduled send to response receipt. All times below are
milliseconds. The final column counts trials with RTT p99 above 20 ms.
The mean batch is total scored windows divided by inference calls.

## Results

[Four rounds per load](results/compare-m2-max.jsonl), 4.8 seconds per call.

| Calls | Mode | Mean batch | CPU/core | CPU saved | Pipe p99 | RTT p99 | Above 20 ms |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 32 | stock | 1.00 | 82.40% | — | 18.32 | 58.32 | 2/4 |
| 32 | single | 1.00 | 67.33% | 19.35% | 17.46 | 25.84 | 3/4 |
| 32 | ready | 1.06 | 68.14% | 20.59% | 1.38 | 2.39 | 0/4 |
| 32 | wait1 | 2.17 | 61.21% | 24.92% | 2.46 | 3.36 | 0/4 |
| 64 | stock | 1.00 | 149.07% | — | 25.30 | 48.78 | 4/4 |
| 64 | single | 1.00 | 125.37% | 16.13% | 36.38 | 87.91 | 3/4 |
| 64 | ready | 1.35 | 117.21% | 21.65% | 13.61 | 21.45 | 3/4 |
| 64 | wait1 | 4.75 | 101.63% | 31.99% | 5.10 | 8.71 | 1/4 |

Compared directly with **single**, **wait1** saved a further 6.9% at
32 calls and 16.1% at 64 calls (median paired CPU reduction). Sharing
the session and changing executor dispatch account for part of the overall
effect. These trials do not isolate a language-only speedup.

[Two longer rounds](results/compare-m2-max-32-long.jsonl) replayed 16 seconds
per call at 32 calls. The median savings were 17.87% for ready and 21.62%
for wait1. RTT p99 medians were 19.31 ms for stock, 3.68 ms for ready
and 8.06 ms for wait1. Individually, the two stock runs measured 1.85
and 36.77 ms. The short 64-call wait1 trials ranged from 4.56 to 299.65 ms.
Treat the latency figures as noisy observations. They establish neither
a latency guarantee nor a sustainable call count.

[Two short rounds at low load](results/compare-m2-max-small.jsonl) used
3.2 seconds per call. At one call, ready saved 14.94% CPU but median RTT
p99 rose from 7.90 to 9.11 ms. Waiting 1 ms saved 2.78% with RTT p99 of
10.79 ms. At eight calls, ready and wait1 saved 7.05% and 3.78%, with
RTT p99 of 8.01 and 7.97 ms versus 8.57 ms for stock. These small samples
are exploratory. For all three datasets, compare the JSON Lines files
with the exact same recorded inputs using `comparison.py`.

## Compatibility

The replay checks every input chunk's VAD state, hashing the ordered state
bytes across all calls in each run. A separate `compatibility.py` test
compares scores, the full state sequence and quiet-period resets against
independent stock analyzers. It mixes silence, time offsets, volume changes,
a reopened call, odd byte boundaries and multi-window chunks. With the
Kyoko fixture each wait policy reproduced 2,439 scores (maximum absolute
difference 0 on this host), 3,422 decisions and 23 resets. The portable
score tolerance is 1e-5. Cleanup and cancellation are checked separately.

The fixture is a single synthetic Japanese utterance. The measurements cover
local audio processing and serial response handling. They exclude live
telephony, STT, language model calls and synthesis. The results measure
agreement with Pipecat, not accuracy against human labels.

## Detecting short stalls

For longer replays use e.g. `--calls 64 --frames 15000 --rounds 1`
(5 minutes per mode). Each JSONL record also includes p99.9, the maximum,
the number of frames above 20 ms, the worst one-second p99 and the number
of such intervals exceeding 20 ms. Intervals use scheduled frame indices,
including a final partial second. The 20 ms interval is a pacing reference.

`slowest_1pct` selects the slowest 1% of scheduled-to-reply frames and joins
their client and server timestamps by connection and frame number. Both
processes share a monotonic clock on one host. The means in milliseconds
cover sender lateness, ingress until the server handler starts, Pipecat
queue through VAD completion, other handler work including codecs, and
response through client receipt. `previous_busy_ms` is the part of ingress
spent waiting for the previous handler on this connection to finish. It
overlaps ingress. The join, sorting and reporting run after the stop barrier.

## Isolating completion delivery

`callback` uses the original Python callback with the same eight-window
limit and 1 ms collection setting as `wait1`. The latter uses the Unix
reader where available. Check the recorded `delivery` field. This replay
adds 150 microseconds of server thread CPU per call per frame for frame
indices 100–199 after warmup. That is 0.96 CPU seconds across 64 calls.
The client continues on the same 20 ms schedule. Every mode does the extra
work even when it spills past the scheduled two seconds. The load is
synthetic and disabled by default.

From the repository root on Linux with a prepared fixture:

```sh
./scripts/build-python
export PYTHONPATH="$PWD/bindings/python/python"
cd benchmarks/pipecat
uv sync --frozen --group soak
for loop in asyncio uvloop; do
    .venv/bin/python compare.py --calls 64 --frames 400 --modes callback wait1 --rounds 2 \
        --loop "$loop" --burst-us 150 --out ".audio/burst-$loop.jsonl"
    .venv/bin/python comparison.py ".audio/burst-$loop.jsonl" --reference callback
done
```

Only the server loop changes. The separate client always uses asyncio.
For a sustained load remove `--burst-us`, set `--frames 15000` and choose
a fresh output file. The summary requires the same loop, added CPU load,
window count and VAD state trace in paired trials. Keep the raw records
to inspect p99.9 and isolated stalls as well as the median.

## Two server processes

`split2` divides an even number of calls equally between two fresh Python
processes. Each owns an asyncio loop, a separate 1 ms pool, and its own
Silero session. One client sends all calls on the original timeline. Call
IDs and the input and output offsets remain global. The client waits for
both servers to warm up and for every reply before stopping the timers.

```sh
.venv/bin/python compare.py --calls 64 --frames 400 --rounds 3 --burst-us 150 \
    --modes callback wait1 split2 --out .audio/burst-three.jsonl
.venv/bin/python comparison.py .audio/burst-three.jsonl --reference callback
.venv/bin/python compare.py --calls 64 --frames 15000 --rounds 1 \
    --modes callback wait1 split2 --out .audio/soak.jsonl
.venv/bin/python comparison.py .audio/soak.jsonl --reference callback
```

The coordinator sums process CPU time across both workers. Elapsed time
spans the earliest start through the last stop. Pipeline p99 uses all
frame delays pooled across workers. The trace hash uses per-frame states
in call order. Startup, result transfer to the coordinator and sorting are
outside the timers. Under extra load, each entry in `burst_threads` contains
event-loop thread CPU and wall time from the first handler entering the
loaded frames through the last one sending its response for frame 199.
It includes backlog accumulated in that period.
