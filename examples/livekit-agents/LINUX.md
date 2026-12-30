# Sharing Silero across LiveKit Agents jobs on Linux

**Check which VAD is running first.** The explicit Silero plugin creates
an ONNX session in each job. The bundled VAD benefits from the SDK's Linux
preload. These have different costs and speech policies. Use the
[matching policy](README.md#share-a-worker-across-jobs) when moving jobs
to a Koetaba worker.

The same jobs also run [in real rooms](ROOMS.md) with audio over WebRTC.
See the [matched job trials](MATCHED.md) for the inline path and the
Linux Rust worker. The [shared SDK trial](SHARED_SDK.md) keeps Silero in
one separate SDK process. The [earlier deployment comparison](BUILTIN.md)
also changes the SDK's model preload and event loop.

## Four configurations at 1–64 calls

Each cell shows **total CPU seconds / peak summed PSS in MiB / p99 in ms**.
One process per call, one 4.16 s synthetic utterance track per process,
16 kHz. Each row is one round. The last two columns are the same shared
worker configured to match each control's speech policy.

| Jobs | Bundled Silero (D) | Official plugin (A) | Local Koetaba (B) | Shared vs plugin (C) | Shared vs bundled (S) |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 0.21 / 571 / 7.52 | 0.26 / 618 / 8.77 | 0.23 / 616 / 9.73 | 0.29 / 631 / 8.32 | 0.33 / 631 / 8.74 |
| 2 | 0.40 / 589 / 7.57 | 0.54 / 655 / 8.38 | 0.39 / 659 / 7.78 | 0.53 / 649 / 9.46 | 0.59 / 649 / 10.04 |
| 4 | 0.74 / 625 / 8.97 | 1.24 / 728 / 13.83 | 0.91 / 745 / 8.31 | 1.00 / 684 / 8.83 | 1.03 / 684 / 10.10 |
| 8 | 1.22 / 697 / 7.35 | 1.66 / 874 / 8.50 | 1.56 / 915 / 7.72 | 1.73 / 755 / 8.91 | 1.91 / 755 / 9.78 |
| 16 | 2.12 / 839 / 5.49 | 2.86 / 1164 / 7.38 | 2.13 / 1255 / 5.73 | 2.59 / 897 / 11.70 | 2.37 / 896 / 6.88 |
| 32 | 3.05 / 1121 / 6.45 | 4.39 / 1745 / 4.65 | 5.33 / 1943 / 15.64 | 3.35 / 1179 / 4.43 | 3.40 / 1172 / 4.89 |
| 64 | 5.94 / 1689 / 7.01 | 9.88 / 2900 / 13.70 | 8.86 / 3293 / 13.25 | 6.87 / 1734 / 16.31 | 6.07 / 1740 / 6.18 |

- At 64 jobs, C used 30.5% less CPU time and 40.2% less PSS than A.
  It delivered 69 of 8,320 events over 20 ms late, compared with 33 for A.
  Its slowest event took 61.1 ms. At eight jobs C used more CPU than A.
  These short trials cannot establish a crossover point.
- D used less PSS and CPU than S throughout this sweep. Removing a per-job
  plugin session offers a different opportunity from replacing the bundled VAD.
- All five columns completed 16,510 measured windows each. For A/B/C
  and separately D/S, all speaking flags, start/end sample positions
  and six-decimal duration fields matched. B and C scores were identical.
  Maximum probability differences were 0.00001081 for A/C and 0.00000427
  for D/S (rounded up). Event agreement on this fixture does not measure
  accuracy on labeled human speech.
- At 64 jobs C scored 10,880 windows including warm-up in 8,115 batches.
  1,872 batches (23.1%) included multiple jobs. There is one stream per
  connection and one outstanding request per stream. The worker also
  performs one silent startup check, excluded from the size histogram.

[All load points and additional event-loop runs](results/linux-all.json)
include the plan, per-trial CPU and memory, counters, timing distributions,
input and source digests, failures of the comparison gates and negative deltas.

## Repeat at 64 jobs

Two [longer rounds](results/linux-repeat.json) used 8.32 seconds of
speech and silence per job, 16,640 measured windows per configuration
per round, and opposite execution orders. Units are the same as above.

| Configuration | Forward | Reverse |
| --- | ---: | ---: |
| Bundled (D) | 12.10 / 1704 / 5.94 | 15.01 / 1709 / 17.52 |
| Official plugin (A) | 17.63 / 2935 / 9.45 | 16.04 / 2935 / 6.59 |
| Local Koetaba (B) | 14.54 / 3330 / 5.70 | 14.54 / 3330 / 8.55 |
| Shared, plugin policy (C) | 12.51 / 1760 / 6.73 | 10.75 / 1769 / 30.70 |
| Shared, bundled policy (S) | 16.36 / 1759 / 16.45 | 14.89 / 1761 / 12.48 |
| C with uvloop 0.24.0 (U) | 16.64 / 1763 / 24.88 | 14.37 / 1762 / 13.88 |
| S with uvloop (V) | 15.23 / 1758 / 21.74 | 14.21 / 1765 / 16.03 |
| C with batch limit one (T) | 16.82 / 1754 / 39.08 | 16.97 / 1763 / 22.37 |

In the forward pair C reduced CPU by 29.0% and PSS by 40.0% vs A.
The reverse pair missed the latency budget with 249 late events on C.
Neither T run met the budget. The event-loop change helped in some
short trials and regressed in others. Keep it opt-in. The repeat build
adds the CLI switch to the worker module, changing its source digest.
The timed path calls the same server API in both builds.

### Should the worker wait for a larger batch?

In [four additional pairs](results/linux-wait.json) at 64 jobs the worker
used less CPU in every run with a 2 ms wait, but total CPU increased in
three. Two missed the p99 limit. Keep the default wait at zero.
Each cell shows **worker CPU seconds / total CPU seconds / p99 in ms**.

| Order | Immediate (C) | Maximum 2 ms wait (W) |
| --- | ---: | ---: |
| CW | 5.60 / 17.10 / 18.15 | 4.29 / 15.50 / 27.69 |
| WC | 5.08 / 15.53 / 19.97 | 4.75 / 18.56 / 38.12 |
| CW | 4.37 / 12.62 / 6.77 | 3.85 / 13.73 / 12.79 |
| WC | 3.96 / 11.12 / 4.07 | 3.47 / 12.03 / 15.36 |

### Reserve CPUs for the worker on Linux

At 64 jobs, [separating the CPU sets](../../docs/shared-worker.md#start-the-worker)
reduced p99 in all four [paired trials](results/linux-affinity.json).
Both arrangements used eight vCPUs in total. C allowed jobs and the
worker on CPUs 0–7. P put the jobs on 0–5 and the worker on 6–7.
Both used asyncio and zero extra batch wait. The runner checked each
process's affinity before timing. This additional check changes the
runner digest compared with the earlier series.

| Order | Same CPUs (C), CPU s / PSS MiB / p99 ms | Separate CPUs (P), CPU s / PSS MiB / p99 ms |
| --- | ---: | ---: |
| CP | 11.07 / 1765 / 9.45 | 11.47 / 1769 / 4.08 |
| PC | 16.38 / 1757 / 20.60 | 14.86 / 1767 / 9.91 |
| CP | 17.25 / 1769 / 22.06 | 14.38 / 1768 / 11.21 |
| PC | 13.98 / 1775 / 12.12 | 14.85 / 1775 / 7.56 |

Median trial p99 fell from 16.36 to 8.74 ms. Events over 20 ms fell
from 531 to 126 out of 66,560 per arrangement. Scores and events
matched. CPU time moved in both directions. Two C runs missed the
latency budget, so these pairs cannot support a CPU savings claim.
This tests placement within Koetaba. Do not combine the P latencies
with results from the separate plugin comparison.

## Check the resampler separately

In the [two-job 48 kHz trial](results/linux-resample.json) local and
shared Koetaba disagreed on one of 260 speaking flags. One onset
moved by 512 samples (32 ms). The source tracks were identical, but
each job ran an independent RTC resampler. All 48 kHz comparisons are
diagnostic only. Run the matched-input check below to compare the same
16 kHz samples at the model boundary. In the [matched-input check](results/linux-pcm.json),
both paths returned identical scores, flags, transitions and durations
for all 340 windows including warm-up. This check uses separate streams
on the same pool and retains audio only in memory.

## Measurement boundary

Linux arm64 VM on Apple M2 Max, kernel 6.8.0-117-generic, 10 vCPUs and
14 GiB of RAM. The VM had a local Docker daemon and the test container
had only loopback networking. Eight vCPUs were available to jobs, the
forkserver and worker. The controller sampled from the remaining two.
Host activity and VM scheduling can affect timings. The host was not
dedicated. Python 3.13.18, LiveKit Agents and Silero 1.9.7, RTC 1.3.0,
local inference 0.3.2, ONNX Runtime 1.32.0. Koetaba release-mode wheels
were built locally from development sources based on `079af70`.
The version fields describe those builds. The published 0.1.0 wheel
does not include the shared worker.

[jobs.py](src/livekit/plugins/koetaba/_replay/jobs.py) starts a fresh interpreter per trial and
uses Linux `forkserver` with the SDK preload and freeze modules.
`LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE` was unset. Each job starts
one real `AgentSession` with manual turn handling and recording off.
All jobs report ready before the common start. There is no idle pool,
AgentServer, media server, STT, LLM or TTS in timed replay.
[Room dispatch and recovery](../livekit-go/LOOPBACK.md) are separate
functional checks.

- D omits `vad` and requires the resolved detector to be
  `inference.VAD(model="silero")`. Its weights are SDK-managed.
  S uses `policy="builtin"` with raw scores and 250 ms minimum silence.
  A loads `livekit.plugins.silero.VAD` per job. B creates one local
  `VadPool` per job. B and C use the plugin policy with score smoothing
  and 550 ms minimum silence. A/B/C/S use the plugin's ONNX file.
  D/S measures the entire detector change.
- The shared configurations run `koetaba.shared.serve` in a separate
  process with native telemetry, one model, batch limit eight and zero
  intentional wait. Each job connects over a Unix socket. The replay
  checks client memory maps for unintended local ONNX Runtime loading.
  No arm falls back to another detector.
- Jobs publish 10 ms mono PCM16LE frames against a monotonic schedule.
  Speech starts at different offsets and job clocks are staggered across
  32 ms. Each job gets 40 silent warm-up windows (1.28 s), then 130
  measured windows per loop. The 48 kHz input has one extra packet
  for resampling. Event p99 starts at the scheduled arrival of the
  packet completing each 512-sample window and ends when the session
  receives the inference event. It includes late input and IPC.
  Publisher lag is also measured independently.
- CPU includes input generation, event checks, forkserver, resource
  tracker, jobs and shared worker, from the end of warm-up to drain.
  Startup and serialization are excluded. Linux process CPU tick resolution
  limits precision on small workloads. The controller samples
  `/proc/PID/smaps_rollup` roughly every 500 ms and at drain. Peak summed
  PSS apportions shared pages across processes. Summed RSS double-counts
  them. Neither value is a cloud bill.
- A pair must complete all work with matching decisions and both event and
  publisher p99 at most 20 ms. Same-engine comparisons also require score
  differences at most 1e-6. A passing pair can still cost more. The JSON
  files retain failed latency checks. Timing histograms inside the worker
  include warm-up. Never add the phase percentiles together.

## Reproduce

From the repository root, [build both wheels](README.md#build-the-wheels).
Use a Linux host with CPUs 0–9 available and readable process PSS.
Prepare the same synthetic 24 kHz fixture as for the [macOS comparison](JOBS.md#reproduce).
The measured input came from Kyoko. A different synthesizer changes
the workload. Use a single utterance no longer than 2.7 seconds.

```sh
./scripts/ci speech
work="$PWD/target/linux-jobs"
uv venv --python 3.13 "$work/env"
py="$work/env/bin/python"
uv pip install --python "$py" "$dist"/koetaba-*.whl \
  "$dist"/koetaba_livekit_agents-*.whl livekit-agents==1.9.7 \
  livekit-plugins-silero==1.9.7 onnxruntime==1.32.0 uvloop==0.24.0
for rate in 16000 48000; do
  ffmpeg -nostdin -loglevel error -y -ar 24000 -ac 1 -f s16le \
    -i benchmarks/pipecat/.audio/out.raw -ar "$rate" -f s16le "$work/$rate.raw"
done
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1
unset LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE
series=examples/livekit-agents/linux_series.py
"$py" "$series" "$work/all" --data "$work" --calls 64 32 16 8 4 2 1 \
  --uvloop 64 32 16 8 --rounds 1
"$py" "$series" "$work/repeat" --data "$work" --calls 64 --uvloop 64 \
  --single 64 --rounds 2 --loops 2
"$py" "$series" "$work/resample" --data "$work" --calls 2 --rate 48000 --rounds 1
"$py" examples/livekit-agents/linux_resample.py --data "$work"
"$py" "$series" "$work/wait" --data "$work" --calls 64 --rounds 4 --loops 2 --tune-wait
"$py" "$series" "$work/affinity" --data "$work" --calls 64 --rounds 4 --loops 2 --tune-affinity
for name in all repeat resample wait affinity; do
  "$py" "$series" "$work/$name" --summarize > "$work/$name.json"
done
```

The driver creates a new directory for every series. It stores the plan
before launch and keeps the detailed per-job results locally. Keep these
files for verification. The compact summaries omit per-job scores and
audio. Use a fresh output directory for each rerun.

For the [release comparison](../../RELEASING.md), use a dedicated host
and the default five detectors. Run the following after preparing the
inputs above, with the SDK's default preload.

```sh
"$py" "$series" "$work/release" --data "$work" --rounds 6 --loops 29 --warm 188
"$py" "$series" "$work/release" --summarize > "$work/livekit-jobs.json"
```

Each job warms up for 30.08 seconds and then receives 120.64 seconds
of paced audio. At each load the six orders are `DSABC`, `ACBSD`,
`DSBAC`, `BCASD`, `DSCAB` and `CBASD`. The plugin, local and shared
detectors each occupy every position in their group twice. D and S
alternate between the start and the end. The plan records this cycle
for runs of six or more rounds. Shorter runs, specialized comparisons
and saved plans without a cycle keep the original alternating order.
