# One shared LiveKit job under matched settings

These trials predate the [streaming replay and PCM buffer changes](STREAMING.md).
The old harness allocated the whole input track before each run.

One shared job used less CPU time and peak PSS on continuous audio in
both orders with standard asyncio, one vCPU and a 12.48 s replay. The
memory saving was **131 KiB** on a roughly 258 MiB application. Results
varied with the event loop, duration and whether the VAD was reset.
Both sides received the same audio and boundaries. Neither side called
`malloc_trim` or Koetaba's `release_idle_pages()`.
The [earlier heap experiment](FIRST.md) is a separate measurement.

## Standard asyncio jobs

With one vCPU and **no flush**, the bundled detector took 0.77 CPU
seconds in both 12.48 s runs. Koetaba took 0.65 and 0.70 seconds,
including 0.16 and 0.14 seconds in the parent. The median paired CPU
saving was **12.3%**. Peak PSS fell by 134 and 128 KiB, about 0.05%.
Median event p99 increased from 8.27 to 9.14 ms. Both pairs passed
the 20 ms limit. Two short pairs cannot establish a lower memory
requirement for a deployment.

At eight vCPUs, both 12.48 s pairs used less CPU time. Peak PSS fell
by 179 KiB in the first pair and rose by 65 KiB in the reverse order.

Doubling the duration to 24.96 s on **one vCPU** still saved 11.5% CPU
time, but both pairs used more memory. At the first sample after warm-up
H already used 406 and 896 KiB more PSS. The increases from that sample
to each arm's peak were 60 and 148 KiB smaller for H. This left H's
absolute peaks **346 and 748 KiB higher**. The replay allocates the full
input track before warm-up. Each duration uses fresh processes, so the
difference between durations cannot be attributed to growth over time.

All six asyncio pairs met both latency limits. All 3,120 measured windows
matched on probabilities, speech flags, transition positions, recorded
durations and event audio. H served 3,360 requests including warm-up
on six connections with no resets.

The tables show median paired savings for each setting. **Both lower**
counts pairs saving CPU time and PSS out of those passing the latency
and correctness checks. D uses bundled Silero and H uses the shared
worker on the parent event loop.

| vCPUs | Seconds | Flushes | Both lower | CPU saved | PSS saved, MiB | Event p99, D to H, ms |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 12.48 | 0 | 2/2 | 12.3% | 0.13 | 8.27 to 9.14 |
| 8 | 12.48 | 0 | 1/2 | 4.7% | 0.06 | 9.85 to 7.93 |
| 1 | 24.96 | 0 | 0/2 | 11.5% | -0.53 | 8.38 to 8.05 |

## uvloop jobs

For **continuous input** at 8 vCPUs, Koetaba used less CPU time in
five of six pairs. Peak PSS increased in all six. At 24.96 s the
median paired change was 4.9% less CPU time and 0.61 MiB more PSS.

With **five explicit boundaries** at the same positions in a 24.96 s
call, Koetaba used less CPU time and peak PSS in both orders.
The median savings were **7.0% CPU time and 0.93 MiB of peak PSS**.
Median event p99 fell from 7.64 to 7.17 ms. Each worker served all
820 windows, including warm-up, on one socket. This is a result for
segmented input. Do not add flushes to a continuous call to reproduce it.

For 8.32 s with a single boundary, all four pairs saved memory. In the
three eligible pairs, Koetaba used 0.02 s more CPU time per run. The
fourth had a 22.12 ms event p99 and is shown in full below. The large
run-to-run variation and small number of pairs limit the conclusions.

With **one vCPU** shared by the entire application, the two continuous
12.48 s pairs reduced CPU time by 8.6% and 10.5%. Peak PSS fell by
121 KiB in one and rose by 66 KiB in the other. That small difference
does not establish a memory advantage. With two explicit boundaries,
PSS fell in both orders and CPU time fell in one.

Across the 16 uvloop pairs each detector returned the same probabilities,
speech flags, transition positions, durations at the recorded precision
and event audio for 6,760 measured windows. H completed 7,400 predictions
including warm-up on 16 connections with 18 resets. Fifteen pairs
passed both latency gates.

| vCPUs | Seconds | Flushes | Both lower | CPU saved | PSS saved, MiB | Event p99, D to H, ms |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 8 | 8.32 | 0 | 0/4 | 19.2% | -0.14 | 8.94 to 7.41 |
| 8 | 8.32 | 1 | 0/3 | -3.7% | 1.56 | 7.27 to 7.35 |
| 8 | 24.96 | 0 | 0/2 | 4.9% | -0.61 | 7.08 to 7.07 |
| 8 | 24.96 | 5 | 2/2 | 7.0% | 0.93 | 7.64 to 7.17 |
| 1 | 12.48 | 0 | 1/2 | 9.5% | 0.03 | 6.80 to 6.48 |
| 1 | 12.48 | 2 | 1/2 | 9.6% | 1.50 | 6.83 to 6.71 |

## What changed

A `KoetabaVAD.shared` stream with `policy="builtin"` keeps its socket
through a hard flush. The next window tells the worker to reset its own
SDK VAD state using the v1 fresh-history flag. A second flush without
audio does no extra work. The sequence number on the wire keeps advancing
while the public sample index and timestamp restart. Other calls keep
their own recurrent state. A disconnected stream fails and must be
replaced.

On each remote stream a single timer watches the current request.
A newer request moves the deadline. When the timer fires, it either
expires that request, schedules the new deadline or stops if idle.
A short write retains its own deadline while waiting for writability.
These changes apply to continuous audio too.

The SDK 1.9.7 builtin stream clears its whole speech buffer on a hard
reset. At 16 kHz, 60.5 seconds of PCM16 occupy about 1.85 MiB. Clearing
even the unused part can make those pages resident. Koetaba drops the
history it accumulated and starts a new one. This difference matters
only when a stream is reset. It does not explain a benefit on continuous
audio.

Use a hard flush only when the application needs a real boundary.
It can discard an incomplete input window or active speech without
sending an end event. The SDK can use this operation when an STT end
arrives before the VAD has finished. The segmented replay below injects
the boundary in silence between complete utterances. It does not run STT
or assume that LiveKit flushes on every utterance. A separate test cuts
a stream during speech and compares events and PCM with the SDK.

## Use the shared worker

Start from the [AgentServer example](SHARED_SDK.md#install-and-run).
Keep its private socket, request handler, job setup and shutdown.
Replace the worker import and construction with these two lines.

```python
from livekit.plugins.koetaba.worker import LoopSileroWorker

model = LoopSileroWorker(path)
```

For the standard asyncio comparison, keep the default event loop and
set `LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE=0` before starting either
server. This setting also disables eager loading of the SDK's end-of-turn
model. The parent loop handles one prediction at a time. Check dispatch
latency under load before using this setup at higher concurrency.

## Matched conditions

Each pair ran on Linux arm64 with Python 3.13.18, LiveKit Agents 1.9.7
and livekit-local-inference 0.3.2. D resolves bundled Silero by omitting
`vad` in a real `AgentSession`. H uses
[LoopSileroWorker](FIRST.md#use-the-parent-loop) on the parent loop
and `KoetabaVAD.shared(path, policy="builtin", on_error=failed)` in
the isolated job. Every prediction, even the first one, crosses the
Unix socket. Keep both calls to `release_idle_pages()` out of this setup.

- Both arms use a single job process on the same loop (standard asyncio
  or uvloop 0.24.0), an asyncio parent with an unconnected AgentServer,
  the SDK forkserver and the resource tracker. Count all four PIDs.
  The shared worker uses the parent's CPU budget. The replay controller
  starts the host and job separately.
- Both sides use manual turn handling, disable model preload with
  `LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE=0` and leave the allocator alone.
  The one-vCPU trials give all four processes CPU 0 and the controller
  CPUs 1–2. In the eight-vCPU trials the corresponding masks are 0–7 and
  8–9. The 10-vCPU VM shares an Apple M2 Max host with other workloads.
- The same synthetic mono PCM16 track is delivered at 16 kHz in 10 ms
  packets. There are 40 silent warm-up windows and 130 measured windows
  per 4.16 s period. Continuous runs never inject a flush. Segmented runs
  flush both detectors immediately before each subsequent period. Raw
  counters and sample indices must match the scheduled boundaries.
- Require one accepted connection, one active stream, one successful
  prediction per window including warm-up and exactly one native reset
  per boundary. Compare probabilities exactly, speaking flags,
  transition positions, durations to six decimals and event PCM.
  The [timing checks](LINUX.md#measurement-boundary) require publisher
  and event p99 at or below 20 ms in both arms.
- CPU time includes user and system time. Per-process counters have
  10 ms resolution. Peak PSS is the largest sampled sum of proportional
  set sizes, measured every 500 ms and at completion. Startup, network
  traffic and the controller are excluded. These replays cannot establish
  accuracy against human labels, infrastructure savings or capacity.

## All pairs

DH runs the bundled detector first, HD runs Koetaba first. Cells show
**total CPU seconds / peak PSS in MiB / event p99 in ms**. H host CPU is
already part of H's total. A negative saving means higher usage. Each
link includes the plan, input and code digests, worker counters and
the publisher and event latency summaries.

| Series | Order | Bundled | Koetaba | H host CPU s | CPU saved | PSS saved, MiB | Gate |
| --- | --- | ---: | ---: | ---: | ---: | ---: | --- |
| [steady](results/linux-equal-steady.json) | DH | 0.71 / 259.09 / 10.38 | 0.56 / 259.25 / 7.30 | 0.14 | 21.1% | -0.16 | Pass |
| [steady](results/linux-equal-steady.json) | HD | 0.52 / 259.04 / 8.06 | 0.43 / 259.24 / 7.53 | 0.11 | 17.3% | -0.20 | Pass |
| [steady](results/linux-equal-steady.json) | DH | 0.51 / 259.11 / 8.94 | 0.38 / 259.16 / 6.59 | 0.09 | 25.5% | -0.05 | Pass |
| [steady](results/linux-equal-steady.json) | HD | 0.41 / 259.03 / 8.94 | 0.38 / 259.14 / 9.00 | 0.09 | 7.3% | -0.11 | Pass |
| [split](results/linux-equal-split.json) | DH | 0.54 / 261.10 / 7.03 | 0.56 / 259.38 / 7.35 | 0.16 | -3.7% | 1.72 | Pass |
| [split](results/linux-equal-split.json) | HD | 0.55 / 260.98 / 7.69 | 0.57 / 259.41 / 7.80 | 0.15 | -3.6% | 1.56 | Pass |
| [split](results/linux-equal-split.json) | DH | 0.51 / 260.84 / 7.27 | 0.53 / 259.34 / 6.92 | 0.15 | -3.9% | 1.50 | Pass |
| [split](results/linux-equal-split.json) | HD | 0.54 / 260.86 / 16.44 | 0.47 / 259.25 / 22.12 | 0.12 | 13.0% | 1.62 | Excluded |
| [continuous](results/linux-equal-continuous.json) | DH | 1.47 / 259.63 / 7.13 | 1.52 / 260.20 / 7.18 | 0.37 | -3.4% | -0.57 | Pass |
| [continuous](results/linux-equal-continuous.json) | HD | 1.59 / 259.40 / 7.02 | 1.38 / 260.05 / 6.96 | 0.36 | 13.2% | -0.65 | Pass |
| [segmented](results/linux-equal-segmented.json) | DH | 1.63 / 261.06 / 7.90 | 1.50 / 260.36 / 7.54 | 0.44 | 8.0% | 0.70 | Pass |
| [segmented](results/linux-equal-segmented.json) | HD | 1.48 / 261.35 / 7.38 | 1.39 / 260.20 / 6.80 | 0.36 | 6.1% | 1.15 | Pass |
| [single-stream](results/linux-equal-single-stream.json) | DH | 0.70 / 259.10 / 6.30 | 0.64 / 258.98 / 6.66 | 0.16 | 8.6% | 0.12 | Pass |
| [single-stream](results/linux-equal-single-stream.json) | HD | 0.76 / 259.14 / 7.31 | 0.68 / 259.20 / 6.29 | 0.17 | 10.5% | -0.06 | Pass |
| [single](results/linux-equal-single.json) | DH | 0.71 / 260.95 / 6.99 | 0.72 / 259.44 / 6.90 | 0.20 | -1.4% | 1.51 | Pass |
| [single](results/linux-equal-single.json) | HD | 0.78 / 260.88 / 6.68 | 0.62 / 259.38 / 6.53 | 0.16 | 20.5% | 1.50 | Pass |
| [asyncio-1](results/linux-equal-asyncio-1.json) | DH | 0.77 / 257.85 / 8.48 | 0.65 / 257.72 / 7.62 | 0.16 | 15.6% | 0.13 | Pass |
| [asyncio-1](results/linux-equal-asyncio-1.json) | HD | 0.77 / 257.81 / 8.06 | 0.70 / 257.69 / 10.66 | 0.14 | 9.1% | 0.12 | Pass |
| [asyncio-8](results/linux-equal-asyncio-8.json) | DH | 0.76 / 258.07 / 11.26 | 0.73 / 257.89 / 7.97 | 0.16 | 3.9% | 0.17 | Pass |
| [asyncio-8](results/linux-equal-asyncio-8.json) | HD | 0.73 / 257.82 / 8.44 | 0.69 / 257.88 / 7.89 | 0.15 | 5.5% | -0.06 | Pass |
| [asyncio-long](results/linux-equal-asyncio-long.json) | DH | 1.54 / 258.45 / 8.39 | 1.34 / 258.79 / 8.30 | 0.34 | 13.0% | -0.34 | Pass |
| [asyncio-long](results/linux-equal-asyncio-long.json) | HD | 1.49 / 258.06 / 8.37 | 1.34 / 258.79 / 7.81 | 0.29 | 10.1% | -0.73 | Pass |

## Reproduce

Build the [two wheels](README.md#build-the-wheels) from the same tree.
Prepare the [Linux replay environment](LINUX.md#reproduce) and fixtures
with a 10-vCPU VM. Run one series at a time in new output directories.

```sh
export LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE=0
export OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1
run_pair_series() {
  out="$work/equal-$1"
  shift
  "$py" "$series" "$out" --data "$work" --loop-sdk \
    --trim off --calls 1 "$@"
  "$py" "$series" "$out" --summarize > "$out.json"
}
run_pair_series split --job-uvloop --loops 2 --rounds 4 --flush-between
run_pair_series steady --job-uvloop --loops 2 --rounds 4
run_pair_series segmented --job-uvloop --loops 6 --rounds 2 --flush-between
run_pair_series continuous --job-uvloop --loops 6 --rounds 2
run_pair_series single --job-uvloop --cpus 1 --loops 3 --rounds 2 --flush-between
run_pair_series single-stream --job-uvloop --cpus 1 --loops 3 --rounds 2
run_pair_series asyncio-1 --cpus 1 --loops 3 --rounds 2
run_pair_series asyncio-8 --cpus 8 --loops 3 --rounds 2
run_pair_series asyncio-long --cpus 1 --loops 6 --rounds 2
```

Run the room checks separately. They exercise dispatch and listener
recovery without using room traffic for timed comparisons. Omit
`--trim` so the parent and jobs keep the same heap policy as the replay.

```sh
PYTHONPATH="$PWD/examples/livekit-go" "$py" examples/livekit-agents/check_worker.py \
  "$(command -v livekit-server)" "$work/48000.raw" --loop-sdk --disable-preload
PYTHONPATH="$PWD/examples/livekit-go" "$py" examples/livekit-agents/check_worker.py \
  "$(command -v livekit-server)" "$work/48000.raw" --loop-sdk --disable-preload --job-uvloop
```
