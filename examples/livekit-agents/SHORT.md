# Repeated short utterances in one LiveKit call

In four 24.96 second calls with six short turns each, the shared worker
saved a median **8.0% of total CPU time and 123.5 KiB of peak PSS**
against bundled Silero. All four pairs used less memory. Three also used
less CPU time. Event p99 went from 8.57 to 8.37 ms at the median.
The memory saving is about 0.05% of a 257 MiB application.

On the same one-vCPU workload the previous build used 266 and 5 KiB
more peak PSS than the bundled detector. The final build saved 48–293 KiB.
The median increase from the first memory sample to the peak was 404 KiB
for bundled Silero and 168 KiB for the final worker. These growth figures
exclude startup differences. All reported savings use absolute peaks.
The first pair of the final build took 0.21 more CPU seconds and had
a higher event p99. A reduction in both resources is not guaranteed.

With three turns and uvloop, peak PSS fell in two of four pairs and
CPU time fell in three. Only one pair saved both. The median saving
was 5.2% in CPU time, with a 1.5 KiB **increase** in peak PSS on a
roughly 259 MiB process tree. Median event p99 rose from 7.93 to 8.37 ms.
In this setting, a lower increase in memory during the call did not
consistently offset the cost already present at the first sample.

With twelve short turns on one vCPU, both orders saved CPU time and
peak PSS. Median savings were 2.1% and 187 KiB. Median event p99 rose
from 8.27 to 8.49 ms. Two pairs are too few to predict a deployment.

## What changed

- The AgentServer parent imports the listener and v1 framing. The job
  forkserver imports the VAD adapter and remote client. Neither path
  needs Koetaba's local ONNX pool. Importing `VadPool` still loads it
  through the public package.
- The shared builtin policy queues owned 16 kHz mono PCM. The client
  sends the window for inference and the job wraps the same buffer in
  the LiveKit event. Other input formats retain the SDK conversion path.
- At speech onset the buffer can reserve the size of the previous short
  turn, including prefix and trailing silence. During silence only the
  500 ms prefix and the size estimate carry over. A turn over four
  seconds clears the estimate. Longer speech can still grow to the SDK
  limit. A shorter turn gives the consumer only the recorded samples.
  Each completed frame keeps its own storage.

## Paired results

The previous build matches the [earlier streaming replay](STREAMING.md).
The intermediate build adds lazy imports and the PCM path. The final
build also estimates the buffer size. Use the bundled detector in
**the same pair** as the control. Host load varied between runs.
Differences across builds do not isolate individual optimizations.

Each asyncio pair used one vCPU and six turns in 24.96 seconds, except
the twelve-turn test at 49.92 seconds. Each uvloop pair used eight vCPUs
and three turns in 12.48 seconds. The parent loop was asyncio throughout.
These are separate workloads. Within each pair, both arms used identical
input, job loop, CPU mask, SDK model, heap settings and warm-up.

Medians include every eligible pair, including ties and regressions.
Positive savings favor Koetaba. **Both lower** counts eligible pairs
with strictly lower total CPU time and sampled peak PSS.

| Build | Job loop | Eligible | Both lower | CPU saved | Peak PSS saved, KiB | Event p99, bundled to shared, ms |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| Previous | asyncio | 2/2 | 0 | 22.0% | -135.5 | 7.47 to 7.67 |
| Previous | uvloop | 2/2 | 0 | 4.2% | -214.5 | 6.42 to 6.36 |
| Lazy imports and PCM | asyncio | 3/4 | 2 | 5.8% | 74 | 7.74 to 7.92 |
| Lazy imports and PCM | uvloop | 4/4 | 1 | 15.3% | -80.5 | 8.81 to 6.60 |
| With size hint | asyncio | 4/4 | 3 | 8.0% | 123.5 | 8.57 to 8.37 |
| With size hint | uvloop | 4/4 | 1 | 5.2% | -1.5 | 7.93 to 8.37 |
| With size hint, 12 turns | asyncio | 2/2 | 2 | 2.1% | 187 | 8.27 to 8.49 |

All ten pairs on the final build passed. Both detectors returned
identical scores and events on 7,800 measured windows per side.
The shared worker completed 8,200 requests including warm-up on ten
connections, with no errors or resets.

Across all three builds, the 22 pairs matched on 14,820 windows per
side. One intermediate pair (`confirm`, DH) missed the latency limit
with 22.01 ms event p99 on D. The medians exclude only that pair.

## What was measured

This is a paced `AgentSession` replay on Linux arm64 with Python 3.13.18,
LiveKit Agents 1.9.7 and livekit-local-inference 0.3.2. D resolves the
bundled Silero detector by omitting `vad`. H uses
[`LoopSileroWorker`](SHARED_SDK.md#install-and-run) in the AgentServer
parent. Even the first call sends all 512-sample windows over one Unix
socket. The worker makes a synchronous prediction on the parent loop,
which can delay other work there. Each arm starts fresh.

- A 4.16 second period contains one synthetic utterance and silence.
  After 40 silent warm-up windows, both jobs receive the same 10 ms
  packets at 16 kHz. Both use manual turn handling, with local model
  preload disabled and no heap trimming. There are no flushes, synthetic
  resets or retained end frames for a downstream consumer.
- Total user and system CPU time includes the parent, job, forkserver
  and resource tracker, with 10 ms resolution per process. PSS counts
  shared pages proportionally. The peak is the largest sum over those
  four processes sampled every 500 ms and at completion. This can miss
  short spikes. The isolated controller, startup, room traffic and any
  downstream speech recognition are outside the measurement.
- The replay checks every score, speech flag, transition index, recorded
  duration and event audio digest. Event and publisher p99 must each
  stay within 20 ms on both sides. A failed pair remains in the table.
  Matching Silero on synthetic audio does not measure human-labeled
  accuracy, sustained capacity or infrastructure cost.

## All pairs

DH runs D first. HD runs H first. The two result columns give **CPU
seconds / peak PSS in MiB / event p99 in ms**. Parent CPU time is
already included in H. JSON files include source, input and trial
digests, the initial PSS, worker counters and both p99 measurements.

| Series | Jobs | Order | Bundled | Koetaba | H host CPU s | CPU saved | PSS saved, KiB | Gate |
| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | --- |
| [before](results/linux-short-before.json) | 1 | DH | 1.08 / 257.13 / 7.57 | 0.97 / 257.39 / 7.60 | 0.26 | 10.2% | -266 | Pass |
| [before](results/linux-short-before.json) | 1 | HD | 1.27 / 257.27 / 7.37 | 0.84 / 257.28 / 7.74 | 0.21 | 33.9% | -5 | Pass |
| [before-uv](results/linux-short-before-uv.json) | 1 | DH | 0.60 / 258.79 / 6.29 | 0.57 / 258.91 / 6.19 | 0.16 | 5.0% | -118 | Pass |
| [before-uv](results/linux-short-before-uv.json) | 1 | HD | 0.58 / 258.76 / 6.56 | 0.56 / 259.06 / 6.53 | 0.18 | 3.4% | -311 | Pass |
| [primary](results/linux-short-primary.json) | 1 | DH | 1.38 / 257.40 / 7.74 | 1.30 / 257.26 / 7.92 | 0.32 | 5.8% | 146 | Pass |
| [primary](results/linux-short-primary.json) | 1 | HD | 1.25 / 257.29 / 7.67 | 1.17 / 257.21 / 7.77 | 0.28 | 6.4% | 74 | Pass |
| [confirm](results/linux-short-confirm.json) | 1 | DH | 1.96 / 257.28 / 22.01 | 1.43 / 257.38 / 9.85 | 0.31 | 27.0% | -108 | Excluded |
| [confirm](results/linux-short-confirm.json) | 1 | HD | 1.57 / 257.29 / 8.86 | 1.71 / 257.43 / 17.36 | 0.37 | -8.9% | -144 | Pass |
| [uv](results/linux-short-uv.json) | 1 | DH | 0.79 / 258.86 / 6.55 | 0.70 / 259.01 / 6.53 | 0.16 | 11.4% | -147 | Pass |
| [uv](results/linux-short-uv.json) | 1 | HD | 0.83 / 258.76 / 11.06 | 0.67 / 258.88 / 6.26 | 0.15 | 19.3% | -128 | Pass |
| [confirm-uv](results/linux-short-confirm-uv.json) | 1 | DH | 0.72 / 259.00 / 6.17 | 0.65 / 258.69 / 6.67 | 0.16 | 9.7% | 322 | Pass |
| [confirm-uv](results/linux-short-confirm-uv.json) | 1 | HD | 0.93 / 258.76 / 16.95 | 0.69 / 258.79 / 9.30 | 0.17 | 25.8% | -33 | Pass |
| [sized](results/linux-short-sized.json) | 1 | DH | 1.57 / 257.43 / 8.40 | 1.78 / 257.15 / 15.19 | 0.35 | -13.4% | 293 | Pass |
| [sized](results/linux-short-sized.json) | 1 | HD | 1.65 / 257.22 / 8.80 | 1.56 / 257.07 / 8.35 | 0.36 | 5.5% | 146 | Pass |
| [repeat](results/linux-short-repeat.json) | 1 | DH | 1.60 / 257.22 / 8.39 | 1.43 / 257.12 / 8.40 | 0.35 | 10.6% | 101 | Pass |
| [repeat](results/linux-short-repeat.json) | 1 | HD | 1.64 / 257.20 / 8.75 | 1.44 / 257.16 / 8.27 | 0.32 | 12.2% | 48 | Pass |
| [sized-uv](results/linux-short-sized-uv.json) | 1 | DH | 0.90 / 258.86 / 11.77 | 0.75 / 258.84 / 6.66 | 0.18 | 16.7% | 19 | Pass |
| [sized-uv](results/linux-short-sized-uv.json) | 1 | HD | 0.77 / 258.86 / 7.76 | 0.70 / 258.88 / 7.09 | 0.17 | 9.1% | -22 | Pass |
| [repeat-uv](results/linux-short-repeat-uv.json) | 1 | DH | 0.73 / 258.80 / 6.76 | 0.72 / 258.94 / 10.38 | 0.16 | 1.4% | -144 | Pass |
| [repeat-uv](results/linux-short-repeat-uv.json) | 1 | HD | 0.73 / 258.88 / 8.11 | 0.79 / 258.72 / 9.65 | 0.21 | -8.2% | 170 | Pass |
| [twelve](results/linux-short-twelve.json) | 1 | DH | 3.11 / 257.65 / 8.36 | 3.03 / 257.48 / 8.82 | 0.67 | 2.6% | 182 | Pass |
| [twelve](results/linux-short-twelve.json) | 1 | HD | 2.99 / 257.65 / 8.18 | 2.94 / 257.47 / 8.16 | 0.64 | 1.7% | 192 | Pass |

## Reproduce the final build

The measured build is commit `25d0e7d`, before integrating the shared
client with the 8 kHz and worker status changes on main. Build both
wheels from that commit for the recorded source digests. Follow the
[Linux setup](LINUX.md#reproduce) and use a fresh folder for new builds.
Keep the controller on CPUs 1–2 for the one-vCPU replay or 8–9 for
the eight-vCPU replay. The driver sets those masks. Run sequentially
with fresh output directories. The previous and intermediate builds
are historical controls. Their file digests differ from the final build.

```sh
export LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE=0
export OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1
run_short_pair() {
  out="$work/short-$1"
  shift
  "$py" "$series" "$out" --data "$work" --loop-sdk --trim off --calls 1 --rounds 2 "$@"
  "$py" "$series" "$out" --summarize > "$out.json"
}
run_short_pair sized --cpus 1 --loops 6
run_short_pair sized-uv --cpus 8 --job-uvloop --loops 3
run_short_pair repeat --cpus 1 --loops 6
run_short_pair repeat-uv --cpus 8 --job-uvloop --loops 3
run_short_pair twelve --cpus 1 --loops 12
```
