# Shared Silero with streaming input on Linux

These trials predate the [short-turn replay](SHORT.md) with separate
imports for the worker, the remote client and the local pool.

A single shared worker can serve the first call on the AgentServer
event loop. In this replay **one call did not reliably use less CPU
time and peak memory together**. Keeping the completed utterance for
another consumer also changes the memory cost. Test the workload your
application actually runs.

## One to 64 jobs

In the 4.16 s sweep on eight vCPUs, both sides used uvloop in each job.
CPU time fell in all 14 pairs. At 2, 4, 8, 16, 32 and 64 jobs all 12
pairs also saved peak PSS. At one job the worker cost 170 and 194 KiB
more. At 64 jobs the median savings were **18.6% CPU time and 142.99 MiB
of peak PSS (9.2%)**. Median event p99 went from 9.50 to 8.86 ms.

Latency rose at several intermediate call counts. For example, at 16
jobs median event p99 went from 5.17 to 6.60 ms. All 14 pairs stayed
within both latency limits and matched exactly on 33,020 measured
windows per arm. The worker completed 43,180 requests including warm-up
on 254 connections. With only one utterance per call these results do
not identify a reliable switching threshold.

## One job with repeated short utterances

Each pair replays 24.96 seconds of continuous input without a VAD reset.
The one-vCPU series use standard asyncio. Each pair includes all four
processes. D uses bundled Silero and H uses the Koetaba worker.

- In the previous implementation (`base`), H used 1.23 and 1.22 CPU
  seconds. The first two runs after the update (`candidate`) used
  1.10 and 1.17 seconds. The paired CPU savings relative to D rose from
  5.4% to 14.9%. Peak PSS increased by 1,076 and 114 KiB relative to D.
  At the first memory sample H already used 1,284 and 134 KiB more.
- Repeating the test without reinstalling (`warm`) saved 253 and 80 KiB
  but CPU time rose by 0.03 s in one order and fell by 0.05 s in the
  other. The spread exceeds the change in CPU time between builds.
  These short trials cannot isolate the speedup from any one change.
- With eight vCPUs and uvloop on both sides (`uvloop`), one pair tied on
  CPU time and the other saved 5.1%. PSS increased in both orders.

## One long turn in one job

Each 24.96 s call on one vCPU includes a 22.88 s train of synthetic
speech with just one speech end. Standard asyncio runs on both sides.
The first two pairs (`long`) saved 988 and 694 KiB of peak PSS.
H used 0.18 fewer CPU seconds in the first pair and 0.01 more in the
reverse order. A 0.01 s difference is one tick per process, so we ran
two further pairs (`repeat`) with the same settings. Both repeats saved
CPU time and peak PSS.

Across all **four** pairs without a consumer holding the frame, PSS fell
in all four and CPU time fell in three. Median paired savings were
**11.9% CPU time and 0.82 MiB of peak PSS**. Median event p99 went from
7.79 to 7.61 ms. The four memory savings ranged from 568 to 1,319 KiB.

The `handoff` pairs replay the very same audio with a consumer holding
the completed speech frame through the end of the trial. Each side held
756,352 bytes. **CPU time and peak PSS fell in both orders**, by a
median of **9.5% and 0.84 MiB**. Median event p99 went from 8.37 to
7.93 ms. Peak PSS fell by 1,178 and 535 KiB respectively, about 0.32%
of the whole application at the median. The shared worker handled
all 820 windows per job, including warm-up, on one socket with no
resets. This is a synthetic long turn and the consumer only holds
the frame. Do not extend event lifetimes to reproduce the result.

## Reading the tables

All 28 pairs including the two previous-build controls met the checks.
Each detector processed 43,940 measured windows. The worker processed
54,660 windows including warm-up on 268 connections.

Each setting uses two pairs with reversed order. **Eligible** counts
pairs meeting the correctness and latency checks. **Both lower** counts
eligible pairs with strictly lower total CPU time and peak PSS.

| Series | Jobs | Eligible | Both lower | CPU saved | PSS saved, MiB | Event p99, D to H, ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| base | 1 | 2/2 | 1 | 5.4% | -0.09 | 8.11 to 7.99 |
| candidate | 1 | 2/2 | 0 | 14.9% | -0.58 | 8.22 to 7.97 |
| warm | 1 | 2/2 | 1 | 0.7% | 0.16 | 8.54 to 9.31 |
| uvloop | 1 | 2/2 | 0 | 2.6% | -0.17 | 6.47 to 6.54 |
| scale | 1 | 2/2 | 0 | 12.3% | -0.18 | 6.27 to 5.95 |
| scale | 2 | 2/2 | 2 | 7.7% | 2.39 | 6.03 to 6.38 |
| scale | 4 | 2/2 | 2 | 16.4% | 5.64 | 6.06 to 8.28 |
| scale | 8 | 2/2 | 2 | 19.1% | 14.69 | 5.77 to 5.80 |
| scale | 16 | 2/2 | 2 | 11.3% | 32.95 | 5.17 to 6.60 |
| scale | 32 | 2/2 | 2 | 5.9% | 74.52 | 4.00 to 4.17 |
| scale | 64 | 2/2 | 2 | 18.6% | 142.99 | 9.50 to 8.86 |
| long | 1 | 2/2 | 1 | 5.7% | 0.82 | 8.00 to 7.89 |
| repeat | 1 | 2/2 | 2 | 14.4% | 0.92 | 7.57 to 7.40 |
| handoff | 1 | 2/2 | 2 | 9.5% | 0.84 | 8.37 to 7.93 |

## What changed

The client builds each 16 kHz mono window in an owned bytearray. The
scorer and inference event use the same samples. A normal socket write
releases the serialized packet before the client waits for its reply.
The SDK worker offsets the seven-byte request header in its receive
buffer so that the following int16 samples are aligned. The wire format
and the native prediction function are unchanged.

A speech end hands the accumulated PCM to the event as a read-only view.
The next turn keeps only a 500 ms prefix. A speech start still needs a
snapshot because that utterance is still growing. A regression test
checks the buffer identity, prefix and complete event PCM at the 60.5 s
cap. For 1,936,000 bytes of audio, the old code duplicated the whole
utterance. The new code copies 16,000 bytes of prefix. This difference
in allocation can be much larger than a change in process PSS.

## Conditions

The Linux arm64 VM ran Python 3.13.18, LiveKit Agents 1.9.7 and
livekit-local-inference 0.3.2. Each fresh process tree includes an
unconnected AgentServer host, the SDK forkserver, resource tracker and
one job process per call. D uses the SDK's bundled Silero in a real
AgentSession. H uses [LoopSileroWorker](EQUAL.md#use-the-shared-worker)
in the parent with a separate model history for each job. Every window,
even with one caller, crosses a Unix socket. Both arms use the same
manual turn handling, model preload disabled, no heap trimming and the
same job loop and CPU mask within a pair. The 10-vCPU VM shares its
Apple M2 Max host with other workloads.

- Both sides receive 10 ms mono PCM16 packets at 16 kHz. Each job gets
  40 silent warm-up windows, followed by 130 windows per 4.16 s period.
  No flushes are inserted. The replay now reuses one audio block for
  repeated periods. Previously it created a complete input track per
  job before starting the measurement. The new reports retain the first
  PSS sample alongside the peak. They still accumulate per-window scores
  and timings for validation.
- A short-turn run repeats one synthetic utterance with silence between
  repetitions. The one-job long-turn runs repeat a 2.08 s clip without
  gaps, followed by 2.08 s of silence. Both require one speaking and one
  listening transition. The handoff run keeps the speech-end audio until
  the last memory sample on both sides, as a batch consumer could. The
  other long-turn run releases it normally. No STT service is involved.
- The controller occupies CPUs 1–2 or 8–9 outside the application mask
  of CPU 0 or CPUs 0–7. Total user and system CPU seconds include the
  shared worker. CPU counters have 10 ms resolution per process. Peak
  PSS is the maximum summed proportional memory across all those PIDs
  sampled every 500 ms and at completion. It can miss brief allocations.
  Network traffic, process startup and the controller are excluded.
- Compare window counts, exact scores, speech flags, transition indices,
  recorded durations and event PCM. Require one connection per call,
  every prediction including warm-up, zero worker errors and zero resets.
  Both publisher and event p99 must be at most 20 ms on both sides.
  Medians use eligible paired differences. These short replays do not
  measure human-labeled accuracy, capacity or cloud costs.

## All pairs

DH runs the bundled detector first, HD runs Koetaba first. Each result
lists **CPU seconds / peak PSS in MiB / event p99 in ms**. The CPU time
of H's host is already included. Positive savings favor H. Excluded rows
remain visible with their latency values in the JSON.

| Series | Jobs | Order | Bundled | Koetaba | H host CPU s | CPU saved | PSS saved, KiB | Gate |
| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | --- |
| [base](results/linux-stream-base.json) | 1 | DH | 1.31 / 257.30 / 8.15 | 1.23 / 257.29 / 7.85 | 0.29 | 6.1% | 12 | Pass |
| [base](results/linux-stream-base.json) | 1 | HD | 1.28 / 257.08 / 8.07 | 1.22 / 257.28 / 8.14 | 0.30 | 4.7% | -203 | Pass |
| [candidate](results/linux-stream-candidate.json) | 1 | DH | 1.36 / 257.31 / 8.25 | 1.10 / 258.36 / 7.95 | 0.29 | 19.1% | -1076 | Pass |
| [candidate](results/linux-stream-candidate.json) | 1 | HD | 1.31 / 257.16 / 8.19 | 1.17 / 257.27 / 7.99 | 0.27 | 10.7% | -114 | Pass |
| [warm](results/linux-stream-warm.json) | 1 | DH | 1.52 / 257.24 / 9.14 | 1.55 / 256.99 / 7.90 | 0.35 | -2.0% | 253 | Pass |
| [warm](results/linux-stream-warm.json) | 1 | HD | 1.44 / 257.21 / 7.95 | 1.39 / 257.13 / 10.73 | 0.29 | 3.5% | 80 | Pass |
| [uvloop](results/linux-stream-uvloop.json) | 1 | DH | 1.16 / 258.85 / 6.57 | 1.16 / 259.12 / 6.34 | 0.28 | 0.0% | -277 | Pass |
| [uvloop](results/linux-stream-uvloop.json) | 1 | HD | 1.36 / 259.01 / 6.38 | 1.29 / 259.08 / 6.75 | 0.32 | 5.1% | -78 | Pass |
| [scale](results/linux-stream-scale.json) | 1 | DH | 0.20 / 258.80 / 6.36 | 0.17 / 258.97 / 6.23 | 0.04 | 15.0% | -170 | Pass |
| [scale](results/linux-stream-scale.json) | 1 | HD | 0.21 / 258.70 / 6.17 | 0.19 / 258.89 / 5.67 | 0.06 | 9.5% | -194 | Pass |
| [scale](results/linux-stream-scale.json) | 2 | DH | 0.41 / 280.14 / 6.11 | 0.37 / 277.52 / 6.40 | 0.11 | 9.8% | 2689 | Pass |
| [scale](results/linux-stream-scale.json) | 2 | HD | 0.35 / 279.55 / 5.95 | 0.33 / 277.40 / 6.37 | 0.09 | 5.7% | 2202 | Pass |
| [scale](results/linux-stream-scale.json) | 4 | DH | 0.79 / 319.77 / 6.12 | 0.63 / 315.17 / 6.07 | 0.18 | 20.3% | 4709 | Pass |
| [scale](results/linux-stream-scale.json) | 4 | HD | 0.72 / 320.42 / 6.01 | 0.63 / 313.73 / 10.49 | 0.16 | 12.5% | 6850 | Pass |
| [scale](results/linux-stream-scale.json) | 8 | DH | 1.40 / 402.80 / 5.75 | 1.14 / 386.93 / 5.60 | 0.29 | 18.6% | 16243 | Pass |
| [scale](results/linux-stream-scale.json) | 8 | HD | 1.37 / 401.19 / 5.79 | 1.10 / 387.67 / 5.99 | 0.28 | 19.7% | 13847 | Pass |
| [scale](results/linux-stream-scale.json) | 16 | DH | 2.61 / 565.59 / 4.57 | 2.16 / 534.44 / 5.49 | 0.53 | 17.2% | 31894 | Pass |
| [scale](results/linux-stream-scale.json) | 16 | HD | 2.84 / 568.41 / 5.77 | 2.69 / 533.66 / 7.72 | 0.65 | 5.3% | 35584 | Pass |
| [scale](results/linux-stream-scale.json) | 32 | DH | 3.64 / 898.40 / 4.61 | 3.52 / 827.05 / 4.15 | 0.74 | 3.3% | 73065 | Pass |
| [scale](results/linux-stream-scale.json) | 32 | HD | 3.67 / 900.41 / 3.38 | 3.36 / 822.71 / 4.19 | 0.68 | 8.4% | 79557 | Pass |
| [scale](results/linux-stream-scale.json) | 64 | DH | 8.23 / 1559.19 / 8.47 | 6.72 / 1410.64 / 7.31 | 1.17 | 18.3% | 152120 | Pass |
| [scale](results/linux-stream-scale.json) | 64 | HD | 7.48 / 1548.19 / 10.54 | 6.07 / 1410.76 / 10.42 | 1.09 | 18.9% | 140724 | Pass |
| [long](results/linux-stream-long.json) | 1 | DH | 1.48 / 258.71 / 7.98 | 1.30 / 257.74 / 8.00 | 0.30 | 12.2% | 988 | Pass |
| [long](results/linux-stream-long.json) | 1 | HD | 1.23 / 258.64 / 8.02 | 1.24 / 257.96 / 7.79 | 0.28 | -0.8% | 694 | Pass |
| [repeat](results/linux-stream-repeat.json) | 1 | DH | 1.20 / 258.24 / 7.55 | 1.06 / 257.69 / 7.42 | 0.29 | 11.7% | 568 | Pass |
| [repeat](results/linux-stream-repeat.json) | 1 | HD | 1.28 / 258.48 / 7.59 | 1.06 / 257.19 / 7.39 | 0.29 | 17.2% | 1319 | Pass |
| [handoff](results/linux-stream-handoff.json) | 1 | DH | 1.23 / 258.55 / 7.94 | 1.08 / 257.40 / 7.96 | 0.28 | 12.2% | 1178 | Pass |
| [handoff](results/linux-stream-handoff.json) | 1 | HD | 1.32 / 258.39 / 8.81 | 1.23 / 257.86 / 7.91 | 0.34 | 6.8% | 535 | Pass |

## Reproduce

Build the [wheels](README.md#build-the-wheels) and follow the
[Linux setup](LINUX.md#reproduce) for the VM, fixture, environment and
paths. Run one command at a time in fresh output directories. The
`base` series used the previous product code and the same block replay.
Its product digests match the [previous comparison](EQUAL.md).
`candidate` starts immediately after reinstalling both updated wheels.
`warm` repeats the same test after `uvloop` without another installation.
The first trial can include Python import and bytecode cache effects in
its resident memory. Every process still starts fresh.

The short-turn series ran before the optional long-turn input and
handoff counters were added to the harness. Their script digests differ
from those of the later series. The product files are identical across
all updated series. The JSON records source, input and per-trial digests.
The optional ONNX file is fingerprinted by the common harness, but both
arms use the same native SDK model.

```sh
export LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE=0
export OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1
run_stream_pair() {
  out="$work/stream-$1"
  shift
  "$py" "$series" "$out" --data "$work" --loop-sdk --trim off --rounds 2 "$@"
  "$py" "$series" "$out" --summarize > "$out.json"
}
run_stream_pair candidate --calls 1 --cpus 1 --loops 6
run_stream_pair uvloop --job-uvloop --calls 1 --cpus 8 --loops 6
run_stream_pair warm --calls 1 --cpus 1 --loops 6
run_stream_pair scale --job-uvloop --calls 1 2 4 8 16 32 64 --cpus 8 --loops 1
run_stream_pair long --turn long --calls 1 --cpus 1 --loops 6
run_stream_pair handoff --turn handoff --calls 1 --cpus 1 --loops 6
run_stream_pair repeat --turn long --calls 1 --cpus 1 --loops 6
```
