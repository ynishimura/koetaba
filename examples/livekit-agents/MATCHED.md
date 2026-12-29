# LiveKit Agents with matching job settings

For the newer comparison using the SDK model in a **separate process**,
see [the shared SDK worker](SHARED_SDK.md). The shared arm here
uses the matrix ONNX graph and the earlier client.

For a single real-time call in each Linux job, start with
[`KoetabaVAD.inline(on_error=failed)`](README.md#reuse-the-bundled-model)
when LiveKit already preloads Silero. The SDK still owns the model.
Koetaba assembles the input, scores one complete window on the job
loop and publishes the events. The change removes the per-stream
executor handoff and the duplicate audio assembly in the bundled VAD.
Keep the existing event loop and preload configuration.

With normal SDK preloading and asyncio, inline scoring saved **21.3%
CPU time and 1.35% peak PSS** at the median of five qualifying pairs.
Four of those pairs used less of both resources. The fifth used 10.5%
more CPU. Three other pairs missed the latency budget. This is a small
memory change relative to the size of a complete job.

If a synchronous prediction can interfere with other work in the job,
test [a shared worker](README.md#share-a-worker-across-jobs). This
moves inference out of the process, adds a socket round trip and
keeps one ONNX Runtime instance on the host. The cost depends on
whether the SDK also keeps its own model loaded.

## Comparison

- **D** uses `AgentSession` with the VAD argument omitted. The harness
  checks that the active detector is the bundled Silero.
- **E** uses the inline Koetaba adapter and the same LiveKit native model.
  The SDK can share weights across Linux jobs by copy-on-write. Each job
  runs its own predictions with independent state. There is no batching
  across jobs in this mode.
- **N** uses the experimental [Rust worker](../shared_worker.rs), a
  converted Silero model and `KoetabaVAD.shared(..., policy="builtin")`.
  Python clients use the same v1 protocol as `koetaba serve`.

Each pair uses the same 64 tracks, job loop, SDK preload, Linux
forkserver, manual turn handling and **same CPU set 0–7**. This includes
the worker for N. CPUs 8–9 run the controller. Each process runs
one real SDK session, receiving 10 ms packets of mono 16 kHz audio.
The 1.28 s warm-up is followed by 8.32 s of measured audio per job,
or 16,640 scored windows across all jobs per trial. Order alternates.
The [measurement boundary](LINUX.md#measurement-boundary) includes
the input driver, job processes, forkserver, resource tracker and any
worker, excluding startup and the controller.

The tables show **CPU seconds / peak summed PSS in MiB / event p99
in ms**. Positive percentages mean savings relative to D. Report the
median of per-pair savings only for pairs passing both 20 ms p99
limits (publisher and event) and the decision checks. Retain the
other trials, including regressions. PSS counts shared pages
proportionally. The event timer starts when the last packet needed
for a complete window is due. It excludes the time to collect the
window.

This is a short local replay on a shared Apple M2 Max host with a
10-vCPU Linux arm64 VM, Python 3.13.18, LiveKit Agents 1.9.7 and
livekit-local-inference 0.3.2. Other work on the host affected
scheduling. The controller does not generate WebRTC traffic.
The fixture repeats staggered versions of the same synthetic utterance.
Agreement with the SDK measures consistency on that input. It cannot
establish accuracy on labeled human calls or production cost savings.

## Inline results at 64 jobs

The initial asyncio series coincided with other load on the host.
Both sides missed the latency limit in two pairs. The repeat used
the same plan. The asyncio medians above combine the five eligible
pairs across both series. Their median event p99 was 4.72 ms with
the bundled detector and 4.29 ms with inline scoring. In those pairs,
the inline scoring step had p99 of 0.23–0.37 ms, including the yield
to the event loop. A stall inside the synchronous prediction still
stalls that job's loop.

With uvloop on both sides, three out of eight pairs qualified.
Median savings were 17.0% CPU and 0.70% peak PSS. Two saved both
resources. In the other pair inline scoring cost 48.5% more CPU.
Four excluded pairs exceeded the latency budget on the bundled
side and one on the inline side. Variation on this host is too
large to recommend switching event loops based on these trials.

Across all four series, **266,240 measured windows per detector**
had identical scores, speaking flags, transition positions and duration
fields rounded to six decimals. Per-job hashes also matched for the
sample count and PCM returned with every event, including the 500 ms
prefix at speech onset. This check is specific to 16 kHz mono.
Each series repeats the same 64 tracks four times.

### [inline-sdk](results/linux-inline-sdk.json)

| Order | Bundled | Koetaba | CPU saved | PSS saved | Gate |
| --- | ---: | ---: | ---: | ---: | --- |
| DE | 10.37 / 1737.2 / 3.75 | 11.46 / 1707.7 / 4.94 | -10.5% | 1.70% | Pass |
| ED | 25.71 / 1744.6 / 39.95 | 12.40 / 1704.7 / 86.08 | 51.8% | 2.29% | Excluded |
| DE | 32.01 / 1731.0 / 89.12 | 21.57 / 1709.3 / 39.75 | 32.6% | 1.25% | Excluded |
| ED | 17.55 / 1738.5 / 17.60 | 8.63 / 1708.1 / 3.69 | 50.8% | 1.75% | Pass |

### [inline-repeat](results/linux-inline-repeat.json)

| Order | Bundled | Koetaba | CPU saved | PSS saved | Gate |
| --- | ---: | ---: | ---: | ---: | --- |
| DE | 22.34 / 1733.2 / 21.84 | 9.50 / 1715.9 / 3.63 | 57.5% | 1.00% | Excluded |
| ED | 10.12 / 1733.7 / 4.72 | 7.96 / 1710.3 / 4.29 | 21.3% | 1.35% | Pass |
| DE | 10.88 / 1729.0 / 3.69 | 8.75 / 1721.7 / 3.38 | 19.6% | 0.42% | Pass |
| ED | 11.74 / 1732.8 / 13.29 | 9.19 / 1710.9 / 6.41 | 21.7% | 1.26% | Pass |

### [inline-uv](results/linux-inline-uv.json)

| Order | Bundled | Koetaba | CPU saved | PSS saved | Gate |
| --- | ---: | ---: | ---: | ---: | --- |
| DE | 18.50 / 1743.0 / 21.65 | 10.58 / 1724.5 / 7.19 | 42.8% | 1.06% | Excluded |
| ED | 11.96 / 1745.6 / 12.73 | 8.42 / 1725.9 / 3.47 | 29.6% | 1.13% | Pass |
| DE | 10.53 / 1735.8 / 8.36 | 8.74 / 1728.4 / 2.74 | 17.0% | 0.43% | Pass |
| ED | 19.17 / 1738.4 / 88.98 | 8.59 / 1729.0 / 4.20 | 55.2% | 0.54% | Excluded |

### [inline-uv-repeat](results/linux-inline-uv-repeat.json)

| Order | Bundled | Koetaba | CPU saved | PSS saved | Gate |
| --- | ---: | ---: | ---: | ---: | --- |
| DE | 21.95 / 1740.1 / 120.08 | 12.34 / 1725.8 / 9.74 | 43.8% | 0.82% | Excluded |
| ED | 19.67 / 1746.2 / 66.97 | 11.47 / 1732.1 / 8.70 | 41.7% | 0.81% | Excluded |
| DE | 14.42 / 1735.4 / 15.57 | 11.90 / 1725.5 / 29.67 | 17.5% | 0.57% | Excluded |
| ED | 7.13 / 1757.7 / 2.19 | 10.59 / 1745.4 / 11.34 | -48.5% | 0.70% | Pass |

## Shared results at 64 jobs

Both sides used uvloop. With SDK preload disabled in both arms,
all four pairs qualified. The worker saved 6.42% PSS at the median
but cost 4.1% more CPU time. Only one pair saved both. With normal
SDK preloading the worker increased PSS in every pair. The two
qualifying pairs disagreed on CPU direction, with a median increase
of 0.6%. This test does not support choosing a dedicated worker
to minimize both costs against bundled Silero.

In each trial the Rust worker counted 19,200 successful windows
including warm-up, 64 active streams and zero queued windows, queue
rejections or inference errors at drain. Across 133,120 measured
windows per side the greatest score difference from bundled Silero
was below 0.00000513. All flags, transitions, durations and event
audio matched. A separate [single-stream reference check](results/linux-native-references.json)
replayed the original ONNX graph with a batch limit of one, using
independent history per track. It found zero score differences
against the converted worker in either series.

### [native-off](results/linux-native-off.json)

| Order | Bundled | Koetaba | CPU saved | PSS saved | Gate |
| --- | ---: | ---: | ---: | ---: | --- |
| DN | 8.43 / 1456.6 / 2.13 | 8.91 / 1359.8 / 9.10 | -5.7% | 6.64% | Pass |
| ND | 8.10 / 1458.9 / 2.18 | 9.53 / 1363.6 / 6.91 | -17.7% | 6.53% | Pass |
| DN | 8.59 / 1450.8 / 5.93 | 8.80 / 1365.2 / 4.33 | -2.4% | 5.90% | Pass |
| ND | 8.99 / 1449.1 / 3.98 | 8.66 / 1357.7 / 4.26 | 3.7% | 6.30% | Pass |

### [native-default](results/linux-native-default.json)

| Order | Bundled | Koetaba | CPU saved | PSS saved | Gate |
| --- | ---: | ---: | ---: | ---: | --- |
| DN | 8.12 / 1735.6 / 2.78 | 9.60 / 1764.3 / 5.43 | -18.2% | -1.65% | Pass |
| ND | 10.33 / 1749.7 / 4.25 | 8.57 / 1764.0 / 4.26 | 17.0% | -0.82% | Pass |
| DN | 12.98 / 1740.3 / 8.42 | 14.95 / 1757.4 / 20.84 | -15.2% | -0.98% | Excluded |
| ND | 17.21 / 1736.7 / 20.64 | 14.11 / 1759.4 / 19.33 | 18.0% | -1.30% | Excluded |

## Reproduce

Prepare the [Linux replay](LINUX.md#reproduce) and its variables
`work`, `py` and `series`. Use this checkout's wheels. Keep the
raw output under `target/`. Run one series at a time.

```sh
unset LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE
paired() {
  name=$1
  shift
  "$py" "$series" "$work/$name" --data "$work" --calls 64 \
    --rounds 4 --loops 2 "$@"
  "$py" "$series" "$work/$name" --summarize > "$work/$name.json"
}
paired inline-uv --inline --job-uvloop
paired inline-sdk --inline
paired inline-repeat --inline
paired inline-uv-repeat --inline --job-uvloop
```

To exercise the inline adapter in two actual rooms on a local server,
run the following from the repository root.

```sh
PYTHONPATH="$PWD/examples/livekit-go" "$py" examples/livekit-agents/check_worker.py \
  "$(command -v livekit-server)" "$work/48000.raw" --inline
```

## Experimental Rust worker

Build on Linux and prepare the [matrix model](BUILTIN.md#setup).
Use absolute paths for the runtime and model. Start the worker on the
same CPU set as the jobs. Neither side uses the earlier two-core
reservation.

```sh
cargo build --locked --release --example shared_worker
native="$PWD/target/release/examples/shared_worker"
site="$work/env/lib/python3.13/site-packages"
runtime="$site/onnxruntime/capi/libonnxruntime.so.1.32.0"
mkdir -m 700 -p "$HOME/.koetaba"
ORT_LIBRARY="$runtime" SILERO_MODEL="$matrix" \
  taskset -c 0-7 "$native" "$HOME/.koetaba/vad.sock"
```

Use [the same job client](README.md#share-a-worker-across-jobs)
with `policy="builtin"`. This example uses a single inference thread,
up to eight streams per batch, a maximum batch wait of 1,800 µs and
one blocking socket thread per connection. It accepts 64 clients with
one pending window each. The socket is local to one trusted user.
Only use an owner-only directory. The process exits if inference stops
or stalls. Stop it with SIGTERM after draining jobs. Shutdown interrupts
remaining streams and leaves a stale socket that the next start checks
and removes. Reconnect new sessions with fresh history.

For the replay, stop any manually started worker first. The controller
starts and counts its own worker. Use the same job loop and preload
on both sides. Disabling local inference preload also affects the SDK's
turn model. Keep normal preload if the job can use that model.

```sh
LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE=0 paired native-off \
  --native "$native" --builtin-matrix "$matrix" --job-uvloop
paired native-default --native "$native" --builtin-matrix "$matrix" --job-uvloop
for name in native-off native-default; do
  "$py" examples/livekit-agents/linux_reference.py "$work/$name" --data "$work"
done
```

The [room recovery check](BUILTIN.md#reproduce-the-three-comparisons)
also accepts `--native "$native"` with `--matrix "$matrix"` to restart
on the same socket using this executable.

For a separate test of connection limits and unclean shutdown, run
this with the worker binary and model prepared above.

```sh
ORT_LIBRARY="$runtime" SILERO_MODEL="$matrix" \
  "$py" examples/livekit-agents/check_native.py "$native"
```
