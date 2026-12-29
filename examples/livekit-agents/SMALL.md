# LiveKit Agents with 1–16 jobs

Keep one process per room. For VAD-only applications, one thread in
the existing AgentServer parent can serve the SDK's Silero model to
every room. That removes the extra interpreter and its private pages.
Each socket still has its own model state. At very low concurrency,
also consider scoring directly in the job.

The [one-job follow-up](FIRST.md) keeps the same socket and job
boundary and serves requests on the parent event loop. The trials
below predate the change to metrics collection for shared streams.

## Results

With SDK preload disabled on both sides, the shared thread reduced
peak PSS in all eight pairs at 2, 4, 8 and 16 jobs. CPU time fell
in seven and tied in one. At one job, the thread raised PSS in both
pairs. Direct scoring with normal preload saved 0.34–0.50 MiB at one
job, a small difference on a process tree of about 573 MiB.

### VAD only, model preload disabled on both sides

For one job, the longer inline check saved a median of **16.9% CPU
time and 0.24% peak PSS (0.41 MiB)** over two pairs. The table below
shows the shared thread at every size, including its cost at one job.
Choose a mode before accepting jobs. The library does not move a
running call or switch automatically with load.

These medians use the two orders at each job count. A negative
percentage means the shared thread used more memory.

| Jobs | Shared thread CPU saved | Peak PSS saved | MiB saved | Median event p99, bundled to shared |
| ---: | ---: | ---: | ---: | ---: |
| 1 | 1.8% | -0.20% | -0.51 | 6.71 to 7.21 ms |
| 2 | 7.4% | 0.66% | 1.84 | 7.08 to 6.60 ms |
| 4 | 8.2% | 1.65% | 5.30 | 8.01 to 8.06 ms |
| 8 | 1.7% | 3.45% | 13.94 | 8.86 to 7.32 ms |
| 16 | 11.5% | 5.74% | 32.66 | 11.77 to 7.37 ms |

### Normal SDK preload on both sides

For 1–4 jobs, start with inline if the job loop can accommodate
one prediction. The shared thread increased PSS in every pair at
those sizes. At 8 jobs it saved PSS twice and CPU time once. At
16 it saved both twice, with event p99 increasing from a median
of 5.59 to 7.50 ms.

In the inline sweep with normal preload, the first 16-job pair
missed the publisher latency limit (20.87 ms on the inline side).
Event p99 reached 16.32 ms. That pair stays in the table and is
excluded from the savings summary. The 16-job inline follow-up
repeats both orders and is reported separately below.

Both follow-up pairs passed. This table gives median pairwise
reductions for all qualifying normal-preload pairs, including the
follow-up. **Both lower** counts pairs that saved CPU and PSS out of
those passing the latency checks. Negative savings indicate higher use.

| Jobs | Inline CPU saved | Inline PSS saved | Both lower | Shared thread CPU saved | Shared thread PSS saved | Both lower |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 22.0% | 0.07% | 2/2 | 6.6% | -0.29% | 0/2 |
| 2 | 18.9% | 0.16% | 2/2 | 1.5% | -0.26% | 0/2 |
| 4 | 18.4% | 0.24% | 2/2 | -3.0% | -0.10% | 0/2 |
| 8 | 34.4% | 0.42% | 2/2 | 8.2% | 0.20% | 1/2 |
| 16 | 23.9% | 0.84% | 3/3 | 6.8% | 0.46% | 2/2 |

## Choose a worker

With [both wheels from this checkout](README.md#build-the-wheels), follow
the [AgentServer example](SHARED_SDK.md#install-and-run) and change the
owner's constructor.

```python
model = SharedSileroWorker(path, in_process=True)
```

Keep `await model.start()` in the parent's request handler before
`await request.accept()`. All jobs use the same private socket path and
`KoetabaVAD.shared(path, policy="builtin", on_error=failed)`. A single
selector serves all connections outside the event loop. Each native
prediction handles 512 samples. The worker runs them sequentially.
Drain jobs before calling `await model.aclose()`.

- A stopped thread can be replaced on the next request. Its interrupted
  streams must fail. The thread cannot be killed independently and a
  native crash can take down AgentServer. Use the default
  [separate worker](SHARED_SDK.md) for fault isolation.
- Normal Linux preload already shares the model weights across jobs.
  The parent thread can then load an additional copy in AgentServer.
  If you use only VAD, test `LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE=0`
  before starting the application. This also affects the local end-of-turn
  model. [Keep normal preload](BUILTIN.md#when-to-use-it) when using that
  model, including as a fallback.
- For a single active room, [inline](README.md#reuse-the-bundled-model)
  avoids the socket and worker entirely. A prediction runs synchronously
  on the job loop. Check its effect on other tasks. It does not pool
  predictions from different jobs.
- Neither path needs Koetaba's ONNX pool. Importing the plugin for
  inline inference no longer imports the pool. A successful SDK worker
  request also leaves the Koetaba native extension unloaded. Using
  `VadPool`, querying the native version, or importing native exception
  classes can still load the extension.
- To return to bundled Silero, omit `vad` for new sessions and drain
  the old ones before stopping their worker.

## Measurement

These are paced Linux arm64 replays of real `AgentSession` instances.
D omits `vad`. G is the shared thread. E runs inline. Every job has
a separate PID. Both sides of each pair use the same 8 vCPUs (0–7),
including any worker, the same uvloop 0.24.0 job loops, the same
SDK preload, manual turn handling and input tracks. The controller
uses CPUs 8–9. The 10-vCPU VM shares an Apple M2 Max host with
other workloads. Python 3.13.18, Agents 1.9.7 and
livekit-local-inference 0.3.2 were used.

The shared-thread comparison counts an additional host PID **on both
sides**. This process constructs an idle AgentServer. G starts the
production worker in that process. For measurement the controller
launches this host and the jobs separately. The host column shows
the entire host process's CPU time, already included in the total.
Both sides also count the jobs, forkserver and resource tracker
(N + 3 processes). Inline trials omit the idle host on both sides
(N + 2). Compare within each pair only.

Each sweep has 1.28 seconds of warm-up per run followed by 8.32 seconds of
staggered synthetic speech and silence at 16 kHz. Each job receives
832 measured 10 ms packets and must deliver 260 measured windows.
G must score all 300 windows per job including warm-up. A separate
inline check at one job uses 16.64 seconds and 520 measured windows,
with SDK preload disabled on both sides. The driver
rejects missing processes, incomplete work and inconsistent totals.
It checks the probability, speaking flag, transition positions,
durations rounded to six decimals and event PCM for each job.
Both event and publisher p99 must be at most 20 ms on both sides.
See the [timing boundary](LINUX.md#measurement-boundary).

The tables show **total CPU seconds / peak sampled sum of PSS in
MiB / event p99 in ms**. Positive savings favor Koetaba. Each load
runs in both orders. CPU time comes from per-process user and
system counters with 10 ms resolution in this VM. Small differences
can reflect counter rounding, the allocator or host load. These short
runs exclude startup and network traffic. Agreement on a repeated
synthetic utterance cannot establish accuracy on labeled human calls,
sustained capacity or cloud costs.

The 34 pairs delivered 57,720 measured windows per side with identical
probabilities, flags, transitions, durations at the stated precision
and event audio. Of these pairs, 33 passed the latency checks. D runs
first in DG and DE, second in GD and ED. The links include the individual
publisher and event tails, counts and source fingerprints.

### [Shared thread, preload disabled on both sides](results/linux-small-off.json)

| Jobs | Order | Bundled | Koetaba | Host CPU s in Koetaba | CPU saved | PSS saved | Gate |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | --- |
| 1 | DG | 0.50 / 258.89 / 6.75 | 0.45 / 259.56 / 7.01 | 0.09 | 10.0% | -0.26% | Pass |
| 1 | GD | 0.47 / 259.12 / 6.66 | 0.50 / 259.48 / 7.41 | 0.12 | -6.4% | -0.14% | Pass |
| 2 | DG | 0.96 / 280.46 / 7.22 | 0.86 / 278.44 / 6.53 | 0.21 | 10.4% | 0.72% | Pass |
| 2 | GD | 0.91 / 279.91 / 6.95 | 0.87 / 278.25 / 6.67 | 0.21 | 4.4% | 0.60% | Pass |
| 4 | DG | 1.63 / 321.13 / 8.41 | 1.59 / 315.61 / 9.10 | 0.38 | 2.5% | 1.72% | Pass |
| 4 | GD | 1.80 / 321.16 / 7.60 | 1.55 / 316.07 / 7.02 | 0.38 | 13.9% | 1.59% | Pass |
| 8 | DG | 3.03 / 403.07 / 9.91 | 3.03 / 390.39 / 7.93 | 0.72 | 0.0% | 3.15% | Pass |
| 8 | GD | 2.96 / 405.72 / 7.81 | 2.86 / 390.53 / 6.71 | 0.65 | 3.4% | 3.75% | Pass |
| 16 | DG | 5.24 / 568.94 / 8.70 | 4.57 / 534.60 / 6.41 | 1.00 | 12.8% | 6.04% | Pass |
| 16 | GD | 5.07 / 568.83 / 14.84 | 4.55 / 537.85 / 8.33 | 1.14 | 10.3% | 5.45% | Pass |

### [Inline, normal preload](results/linux-small-inline.json)

| Jobs | Order | Bundled | Koetaba | Host CPU s in Koetaba | CPU saved | PSS saved | Gate |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | --- |
| 1 | DE | 0.45 / 572.79 / 13.79 | 0.35 / 572.44 / 5.97 | – | 22.2% | 0.06% | Pass |
| 1 | ED | 0.46 / 572.89 / 6.78 | 0.36 / 572.39 / 6.08 | – | 21.7% | 0.09% | Pass |
| 2 | DE | 0.81 / 592.47 / 6.84 | 0.64 / 591.57 / 5.71 | – | 21.0% | 0.15% | Pass |
| 2 | ED | 0.77 / 592.55 / 7.16 | 0.64 / 591.53 / 5.75 | – | 16.9% | 0.17% | Pass |
| 4 | DE | 1.47 / 631.06 / 6.52 | 1.20 / 629.73 / 6.13 | – | 18.4% | 0.21% | Pass |
| 4 | ED | 1.47 / 631.18 / 7.78 | 1.20 / 629.50 / 6.29 | – | 18.4% | 0.27% | Pass |
| 8 | DE | 2.76 / 707.68 / 12.34 | 1.65 / 703.48 / 9.50 | – | 40.2% | 0.59% | Pass |
| 8 | ED | 2.45 / 706.58 / 9.12 | 1.75 / 704.89 / 6.11 | – | 28.6% | 0.24% | Pass |
| 16 | DE | 4.34 / 858.87 / 6.12 | 3.07 / 851.77 / 16.32 | – | 29.3% | 0.83% | Excluded |
| 16 | ED | 4.48 / 860.22 / 6.89 | 3.06 / 852.02 / 4.99 | – | 31.7% | 0.95% | Pass |

### [Shared thread, normal preload](results/linux-small-normal.json)

| Jobs | Order | Bundled | Koetaba | Host CPU s in Koetaba | CPU saved | PSS saved | Gate |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | --- |
| 1 | DG | 0.45 / 659.45 / 7.29 | 0.42 / 661.27 / 7.29 | 0.10 | 6.7% | -0.28% | Pass |
| 1 | GD | 0.46 / 659.24 / 6.97 | 0.43 / 661.29 / 11.06 | 0.09 | 6.5% | -0.31% | Pass |
| 2 | DG | 0.82 / 678.83 / 6.84 | 0.88 / 680.41 / 6.67 | 0.20 | -7.3% | -0.23% | Pass |
| 2 | GD | 0.96 / 678.36 / 7.70 | 0.86 / 680.36 / 7.43 | 0.21 | 10.4% | -0.29% | Pass |
| 4 | DG | 1.52 / 717.35 / 13.47 | 1.58 / 718.03 / 9.57 | 0.36 | -3.9% | -0.09% | Pass |
| 4 | GD | 1.50 / 717.13 / 8.52 | 1.53 / 717.90 / 7.28 | 0.38 | -2.0% | -0.11% | Pass |
| 8 | DG | 2.91 / 794.42 / 6.38 | 2.24 / 791.88 / 7.32 | 0.58 | 23.0% | 0.32% | Pass |
| 8 | GD | 2.40 / 793.54 / 8.97 | 2.56 / 792.85 / 16.63 | 0.64 | -6.7% | 0.09% | Pass |
| 16 | DG | 4.14 / 944.60 / 4.91 | 4.00 / 939.69 / 7.29 | 0.92 | 3.4% | 0.52% | Pass |
| 16 | GD | 4.31 / 942.50 / 6.26 | 3.87 / 938.76 / 7.71 | 0.93 | 10.2% | 0.40% | Pass |

### [Inline, preload disabled](results/linux-small-solo.json)

| Jobs | Order | Bundled | Koetaba | Host CPU s in Koetaba | CPU saved | PSS saved | Gate |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | --- |
| 1 | DE | 0.92 / 173.17 / 6.90 | 0.76 / 172.60 / 6.58 | – | 17.4% | 0.33% | Pass |
| 1 | ED | 0.98 / 172.75 / 6.65 | 0.82 / 172.50 / 6.59 | – | 16.3% | 0.15% | Pass |

### [Inline at 16 jobs, normal preload, follow-up](results/linux-small-extra.json)

| Jobs | Order | Bundled | Koetaba | Host CPU s in Koetaba | CPU saved | PSS saved | Gate |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | --- |
| 16 | DE | 3.83 / 861.19 / 5.91 | 2.94 / 853.95 / 13.49 | – | 23.2% | 0.84% | Pass |
| 16 | ED | 4.44 / 859.85 / 6.59 | 3.38 / 853.48 / 5.44 | – | 23.9% | 0.74% | Pass |

## Reproduce

Prepare the [Linux replay environment](LINUX.md#reproduce), including
`py`, `work`, `series` and the fixture files, with the current wheels.
Use new output directories for each run.

```sh
unset LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE
small_jobs() {
  out="$work/small-$1"
  "$py" "$series" "$out" --data "$work" --job-uvloop --loops 2 \
    --calls 1 2 4 8 16 --rounds 2 "$2"
  "$py" "$series" "$out" --summarize > "$out.json"
}
LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE=0 small_jobs off --parent-sdk
small_jobs inline --inline
small_jobs normal --parent-sdk
LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE=0 "$py" "$series" "$work/small-solo" \
  --data "$work" --inline --job-uvloop --loops 4 --calls 1 --rounds 2
"$py" "$series" "$work/small-solo" --summarize > "$work/small-solo.json"
"$py" "$series" "$work/small-extra" --data "$work" --inline --job-uvloop \
  --loops 2 --calls 16 --rounds 2
"$py" "$series" "$work/small-extra" --summarize > "$work/small-extra.json"
```

Exercise the lifecycle in actual rooms separately. On a local Linux
LiveKit server, two independent job processes used one thread in
AgentServer. A third room detected speech with a replacement after
the original thread stopped. This passed with asyncio and normal
preload, and with uvloop and preload disabled. The separate process
also recovered after SIGKILL in its own test.

```sh
"$py" examples/livekit-agents/check_sdk_worker.py
PYTHONPATH="$PWD/examples/livekit-go" "$py" examples/livekit-agents/check_worker.py \
  "$(command -v livekit-server)" "$work/48000.raw" --parent-sdk
PYTHONPATH="$PWD/examples/livekit-go" "$py" examples/livekit-agents/check_worker.py \
  "$(command -v livekit-server)" "$work/48000.raw" --parent-sdk --job-uvloop --disable-preload
```
