# Benchmark results

For process-per-job deployments, see the LiveKit Agents replays on
[Linux](../examples/livekit-agents/LINUX.md), [in real rooms](../examples/livekit-agents/ROOMS.md)
and on [macOS](../examples/livekit-agents/JOBS.md).
They measure the VAD path through `AgentSession` including local socket overhead.
The Linux replay separates the bundled VAD from the explicit Silero plugin.
The [shared SDK results](../examples/livekit-agents/SHARED_SDK.md)
count the CPU and PSS of a dedicated Silero process alongside all room
processes. They compare identical native predictions under matched
job settings.
The [1–16 job trials](../examples/livekit-agents/SMALL.md) include
the parent process when comparing a shared worker thread against
the default. They also measure direct scoring within individual jobs.
The [single-job follow-up](../examples/livekit-agents/FIRST.md) keeps
the socket even with one job. It separates parent-loop performance from
the effect of releasing unused heap pages.
The [matched one-job trials](../examples/livekit-agents/EQUAL.md) disable
heap trimming on both sides and report continuous streams separately from
streams with explicit resets.
The [streaming replay](../examples/livekit-agents/STREAMING.md) reuses
one input block across periods. It measures initial and peak PSS, including
the parent, and checks how long a consumer retains event audio.
The [repeated short utterances](../examples/livekit-agents/SHORT.md)
use a single continuous call and count every prediction on the parent loop.
The [matched job trials](../examples/livekit-agents/MATCHED.md) keep
the same CPU mask, job loop and SDK preload within each pair and
compare the audio returned with the events.
See [the VAD-only trial](../examples/livekit-agents/BUILTIN.md#results-at-64-jobs)
for the cost of changing job loops, model preload and inference together,
and for controls that keep the SDK settings matched.

The call counts and reply times come from paced WebSocket replays through
Pipecat. Reply time runs from the scheduled send to the reply and includes
WebSockets, codecs and VAD. It excludes transcription, LLMs and speech
synthesis. Commit IDs in these reports refer to the development history
before the first public release, which is not published. Each raw recording
names a fingerprint of the source it measured.

## One hour at 128 and 256 calls

Trials of the source of version 0.1.2 on 2 January 2027. Both engines used the
original Silero model with four processes sharing eight server vCPUs on Linux ARM64,
with two more vCPUs for traffic. Calls reconnected every minute. “Stock” is
Pipecat's own Silero analyzer.

![Server cost of 128 calls for one hour, as in the table below.](assets/results.svg)

| | Stock, 128 calls | Koetaba, 128 calls | Koetaba, 256 calls |
| --- | ---: | ---: | ---: |
| Replies | 23,040,000 | 23,040,000 | 46,080,000 |
| Server CPU time | 11,385.3 s | 4,747.2 s | 6,824.5 s |
| Average cores | 3.2 | 1.3 | 1.9 |
| Peak sampled server RSS | 2,800.1 MiB | 615.8 MiB | 733.4 MiB |
| Reply p99 | 4.763 ms | 6.990 ms | 6.332 ms |
| Worst minute p99 | 25.979 ms | 7.451 ms | 6.541 ms |
| First reply after a reconnect, p99 | 28.363 ms | 2.848 ms | 2.987 ms |

![Reply p99 in each of the 60 minutes. Both Koetaba runs stay below the 20 ms target. Stock exceeds it in two minutes.](assets/minutes.svg)

Koetaba met [every limit](../QUALITY.md) at both loads: 20 ms at p99 overall, in
every minute and for the first reply after a reconnect. At 128 calls both engines
produced identical VAD states. Koetaba used 58.3% less server CPU time and 78.0%
less peak server memory, and stock had the lower reply p99. Koetaba waits up to
3 ms for a batch in these trials. At 256 calls Koetaba used 40% less CPU time than
stock at 128.

The experimental [native backend](#native-backend) met the same limits without a
batch wait:

| | Native, 128 calls | Native, 256 calls |
| --- | ---: | ---: |
| Server CPU time | 5,085.6 s | 5,145.6 s |
| Peak sampled server RSS | 465.0 MiB | 586.1 MiB |
| Reply p99 | 3.421 ms | 3.759 ms |
| Worst minute p99 | 3.510 ms | 4.675 ms |
| First reply after a reconnect, p99 | 3.188 ms | 3.348 ms |

At 128 calls it used 7% more CPU time than ONNX Runtime but needed
[30% fewer processor cycles](../benchmarks/pipecat/CAPACITY.md#cpu-time-is-not-work-on-this-host)
in a shorter test, because macOS lowers the clock for a lighter load.

These runs have limits.

- There is one run per engine and load, on a Mac shared with other work. Other programs
  became active around the two slow minutes of stock.
- They do not establish the maximum capacity of either engine.
- With [eight processes](../benchmarks/pipecat/CAPACITY.md#matched-hour-after-fixing-analyzer-lifetime)
  Koetaba had worse latency than stock.

[Full report and raw data](../benchmarks/pipecat/CAPACITY.md#version-012-at-128-and-256-calls)

### Version 0.1.1

The same three trials with the source of version 0.1.1, on 30 December 2026.

| | Stock, 128 calls | Koetaba, 128 calls | Koetaba, 256 calls |
| --- | ---: | ---: | ---: |
| Server CPU time | 11,374.0 s | 4,796.8 s | 8,345.2 s |
| Peak sampled server RSS | 2,725.8 MiB | 618.4 MiB | 739.3 MiB |
| Reply p99 | 4.627 ms | 6.848 ms | 6.524 ms |
| Worst minute p99 | 4.855 ms | 7.041 ms | 6.909 ms |
| First reply after a reconnect, p99 | 20.659 ms | 2.763 ms | 2.892 ms |

Koetaba met every limit at both loads. VAD states were identical at 128 calls, with
57.8% less server CPU time and 77.3% less peak memory than stock.

[Full report and raw data](../benchmarks/pipecat/CAPACITY.md#version-011-at-128-and-256-calls)

### Version 0.1.0

The same three trials with the released code of version 0.1.0.

| | Stock, 128 calls | Koetaba, 128 calls | Koetaba, 256 calls |
| --- | ---: | ---: | ---: |
| Server CPU time | 11,617.8 s | 4,776.1 s | 8,541.2 s |
| Peak sampled server RSS | 2,751.7 MiB | 624.3 MiB | 729.0 MiB |
| Reply p99 | 5.734 ms | 6.876 ms | 6.779 ms |
| Worst minute p99 | 15.481 ms | 104.644 ms | 7.126 ms |
| First reply after a reconnect, p99 | 42.578 ms | 2.850 ms | 3.143 ms |

Koetaba at 256 calls met every limit. Koetaba at 128 calls did not. One minute
of 60 had a p99 of 104.6 ms, and we do not know why. It did not happen again with
versions 0.1.1 and 0.1.2. VAD states were identical at 128 calls. Koetaba used 58.9% less
server CPU time and 77.3% less peak memory there, and stock had the lower reply p99.

[Full report and raw data](../benchmarks/pipecat/CAPACITY.md#version-010-at-128-and-256-calls)

### Before the first release

These recordings predate the optional matrix model and the simplified Pipecat
replay pipeline.

| | Stock, 128 calls | Koetaba, 128 calls | Koetaba, 256 calls |
| --- | ---: | ---: | ---: |
| Server CPU time | 15,197.6 s | 6,615.2 s | 12,307.9 s |
| Peak sampled server RSS | 2,831.8 MiB | 668.5 MiB | 739.1 MiB |
| Reply p99 | 7.984 ms | 7.386 ms | 8.860 ms |
| Worst minute p99 | 13.607 ms | 7.603 ms | 10.394 ms |
| First reply after a reconnect, p99 | 68.381 ms | 3.332 ms | 48.541 ms |

At 256 calls the first reply after a reconnect took 48.5 ms at p99, above the
20 ms that the check requires today. An earlier 256-call run exceeded the
per-minute budget twice. Stock at 256 calls hit the backlog limit in the first
minute.

[Full report and raw data](../benchmarks/pipecat/CAPACITY.md#four-workers-at-128-and-256-calls)

## Reading a reconnect

Check the first reply after each replacement separately. A minute of
on-time audio can hide a slow first packet. The replay now uses the source
and sink supplied by Pipecat's `PipelineWorker` for both engines. This
removes redundant setup in the replay harness.

For example, a five-second Linux ARM64 check with the original model used
four calls and eight replacements. Koetaba returned 1,000 replies, scored
620 windows and matched stock Pipecat's speech states. The slowest first
reply arrived 3.431 ms after its scheduled send. With only eight samples,
p99 is the maximum. The [one-hour replay](#one-hour-at-128-and-256-calls) at 256 calls has 15,355.

The [Linux report](../QUALITY.md#reproduce-the-linux-evidence) records
`join_p99_sample` for the session at that percentile. In this example the
session was ready 15.241 ms **before** the deadline, the client sent
2.770 ms late and the reply arrived 0.661 ms later. Server setup took
0.665 ms and finished before the session was ready. Adding it again
would double-count time.
Use offsets from this one session to locate delays.

## Native backend

The [native backend](models.md#native-backend) against ONNX Runtime 1.32.0 within
Koetaba, with Silero v6.2.3. Both ran the same windows in alternating order. All runs
are short. One machine was a shared Apple M2 Max with macOS 26.7, the other a Linux
VM with six vCPUs on an Intel Core i7-7700K.

One thread at 16 kHz:

| | M2 Max, ONNX Runtime | M2 Max, native | i7-7700K, ONNX Runtime | i7-7700K, native |
| --- | ---: | ---: | ---: | ---: |
| One window, alone | 101 µs | 12 to 14 µs | 106 µs | 13 to 15 µs |
| One window, in a batch of eight | 68 µs | 11 µs | 52 µs | 11 µs |
| Load the model | 39 ms | 1.0 ms | 59 ms | 3.0 ms |
| Memory added by loading | 50 MB | 4.2 MB | 47 MB | 4.2 MB |

The native time depends on the audio, as it skips inputs that are zero. Silence takes
longest.

Real Pipecat pipelines with `koetaba benchmark --policies ready,native`, 10 seconds
per call. Savings are against Pipecat's own analyzer. Each row is the median of four
rounds on the M2 Max and of six on the i7-7700K.

| Machine | Calls | Processes | CPU saved, ONNX Runtime | CPU saved, native | Peak memory, stock / ONNX Runtime / native | Reply p99, stock / ONNX Runtime / native |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| i7-7700K | 1 | 1 | 24.0% | 54.6% | 119 / 119 / 80 MiB | 4.07 / 3.88 / 3.28 ms |
| | 16 | 1 | 34.7% | 57.6% | 271 / 118 / 80 MiB | 3.34 / 2.69 / 2.22 ms |
| | 64 | 1 | 60.9% | 69.7% | 767 / 121 / 85 MiB | 10,660 / 3.06 / 2.24 ms |
| | 64 | 4 | 33.0% | 62.2% | 1085 / 474 / 319 MiB | 22.85 / 3.72 / 1.56 ms |
| M2 Max | 1 | 1 | 19.0% | 46.5% | 117 / 117 / 84 MiB | 7.12 / 6.25 / 4.96 ms |
| | 16 | 1 | 4.0% | 13.3% | 272 / 119 / 86 MiB | 1.33 / 2.39 / 2.80 ms |
| | 64 | 1 | 38.3% | 61.2% | 768 / 129 / 97 MiB | 1.29 / 0.51 / 0.33 ms |
| | 128 | 1 | 36.7% | 60.9% | 1427 / 144 / 112 MiB | 1,638 / 0.77 / 0.49 ms |
| | 128 | 4 | 43.2% | 64.0% | 1754 / 496 / 361 MiB | 0.88 / 0.60 / 0.42 ms |
| | 256 | 8 | 40.8% | 66.2% | 3532 / 998 / 727 MiB | 6.98 / 0.92 / 0.56 ms |

Where the reply p99 of stock Pipecat exceeds a second, one process could not keep up
with the calls. With 16 calls on the M2 Max the lighter process got a lower clock and
partly ran on efficiency cores, which takes longer for the same work. Its p99 was
higher there.

One `koetaba serve` process on the M2 Max for clients in four other processes, median
of three runs of 10 seconds:

| Calls | Server CPU, ONNX Runtime / native | Peak memory | Score p99 |
| ---: | ---: | ---: | ---: |
| 1 | 0.51 / 0.24 s | 71 / 37 MiB | 2.2 / 1.3 ms |
| 16 | 3.72 / 1.27 s | 72 / 37 MiB | 3.0 / 1.4 ms |
| 128 | 8.63 / 4.82 s | 73 / 38 MiB | 1.4 / 1.2 ms |
| 256 | 10.47 / 5.53 s | 74 / 39 MiB | 1.0 / 0.5 ms |

All 3,242,000 speech decisions in the Pipecat runs were the same as Pipecat's own.
So were all decisions on 84 streams of synthetic voices with noise, echo and packet
loss. Human calls have not been tested.

## Matrix model on eight streams

We compared two models **within Koetaba** on a shared Apple M2 Max with
ONNX Runtime 1.32.0. Only the model changed within each pair. Both paths
used the same audio and completed the same number of windows. The table
shows the median of eight paired reductions in process CPU time.

| Path | Batch wait | Windows per run | Median reduction | Pairs using less CPU |
| --- | ---: | ---: | ---: | ---: |
| Direct Python stream scoring | 1 ms | 512 | 31.5% | 8 of 8 |
| Pipecat media processing | 0 ms | 800 | 11.7% | 7 of 8 |
| Pipecat media processing | 1 ms | 800 | 14.0% | 7 of 8 |

The media path includes codecs and the Pipecat pipeline. Both tests ran
in process without WebSockets or pacing. They measure CPU cost and give
no estimate of reply p99 or maximum simultaneous calls. The one-hour
comparison above uses a different baseline, so the percentages cannot be
combined.

The largest observed score difference was zero. A separate comparison
against stock Pipecat across 84 streams also matched all 32,755 speech
decisions over 21,369 windows and 183 resets. Check the
[paired measurements](../benchmarks/pipecat/MATRIX.md) and
[verify the model on your own CPU](models.md#optional-matrix-model).

## Smaller loads

In a [32-call replay](../benchmarks/pipecat/COMPARISON.md) the shared worker
used 20.6% less server CPU time, or 24.9% less with a 1 ms batch wait. With
fewer calls, waiting for a batch can add latency.

| Linux ARM64, 64 calls | Callback, 1 process | Reader, 1 process | Reader, 2 processes |
| --- | ---: | ---: | ---: |
| Five minutes, reply p99 | 5.97 ms | 10.78 ms | 6.13 ms |
| Injected CPU burst, median reply p99 | 224.88 ms | 111.54 ms | 7.02 ms |

These [64-call measurements](../benchmarks/pipecat/LINUX.md) used a 1 ms
batch wait. In the burst test, two processes used 5.6% more CPU time than
the callback in one process.

## Fixed waits and latency budgets

A pool can wait a fixed time for more windows, or [choose the wait within a
latency budget](tuning.md#let-the-pool-choose). On two shared GitHub runners
with four vCPUs each, every configuration ran five times in alternating order,
with six seconds of audio per call and one server process. All 300 trials
returned every reply, and their speech states matched stock Pipecat. Each cell
shows the median on an AMD EPYC 7763, then on an EPYC 9V45.

CPU time of the server per window, in µs. It includes WebSockets, codecs and
Pipecat.

| Calls | No wait | 1 ms | 3 ms | Budget 5 ms | Budget 10 ms |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 1072 / 660 | 1021 / 638 | 1102 / 534 | 1083 / 521 | 1121 / 620 |
| 8 | 821 / 408 | 804 / 380 | 743 / 366 | 762 / 354 | 730 / 326 |
| 16 | 766 / 362 | 768 / 361 | 674 / 306 | 659 / 305 | 639 / 288 |
| 32 | 737 / 367 | 647 / 324 | 581 / 283 | 580 / 290 | 560 / 270 |
| 64 | 641 / 350 | 563 / 278 | 520 / 261 | 521 / 271 | 519 / 269 |

Windows per inference

| Calls | No wait | 1 ms | 3 ms | Budget 5 ms | Budget 10 ms |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 1.0 / 1.0 | 1.0 / 1.0 | 1.0 / 1.0 | 1.0 / 1.0 | 1.0 / 1.0 |
| 8 | 1.0 / 1.0 | 1.0 / 1.0 | 1.7 / 1.6 | 1.5 / 1.9 | 2.7 / 2.7 |
| 16 | 1.0 / 1.0 | 1.2 / 1.0 | 2.8 / 2.7 | 2.9 / 2.9 | 4.4 / 4.4 |
| 32 | 1.0 / 1.0 | 2.6 / 2.1 | 6.0 / 5.5 | 4.8 / 4.8 | 8.0 / 8.0 |
| 64 | 1.3 / 1.0 | 4.8 / 4.7 | 7.7 / 8.0 | 7.9 / 8.0 | 8.0 / 8.0 |

Reply p99, in ms

| Calls | No wait | 1 ms | 3 ms | Budget 5 ms | Budget 10 ms |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 2.9 / 2.4 | 4.0 / 3.6 | 5.2 / 4.7 | 3.0 / 1.9 | 3.0 / 2.3 |
| 8 | 1.9 / 1.6 | 2.9 / 2.6 | 5.1 / 4.6 | 4.5 / 4.0 | 11.3 / 11.1 |
| 16 | 1.8 / 1.4 | 3.0 / 2.4 | 5.4 / 4.7 | 6.0 / 6.0 | 11.1 / 10.9 |
| 32 | 1.6 / 1.5 | 3.5 / 2.7 | 6.6 / 5.2 | 6.4 / 5.5 | 7.2 / 6.3 |
| 64 | 6.9 / 1.6 | 7.1 / 3.1 | 7.5 / 4.1 | 7.2 / 5.3 | 7.3 / 4.5 |

Reply p99.9, in ms

| Calls | No wait | 1 ms | 3 ms | Budget 5 ms | Budget 10 ms |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 3.1 / 3.0 | 4.1 / 3.8 | 5.4 / 5.0 | 3.2 / 2.0 | 3.2 / 2.9 |
| 8 | 2.0 / 2.1 | 2.9 / 3.5 | 5.2 / 4.9 | 4.7 / 4.7 | 11.6 / 11.3 |
| 16 | 1.9 / 2.4 | 3.2 / 3.5 | 5.7 / 5.2 | 6.6 / 6.3 | 11.7 / 11.3 |
| 32 | 1.9 / 2.4 | 3.8 / 3.0 | 7.0 / 6.2 | 7.4 / 6.0 | 7.6 / 7.1 |
| 64 | 9.6 / 3.8 | 8.3 / 4.9 | 9.8 / 4.5 | 9.8 / 10.6 | 8.5 / 7.0 |

What repeated on both machines:

- With one call, a budget added no wait. Its reply p99 was 2 to 3 ms below that
  of the fixed 3 ms wait.
- From 32 calls, a budget and the fixed 3 ms wait cost about the same CPU time.
  Neither was better in every round.

Where a budget loses:

- With 8 and 16 calls, a budget of 10 ms saved 4% to 11% CPU time over the fixed
  3 ms wait, but the reply p99 rose by about 6 ms, to 11 ms. On the second machine
  single rounds also cost more CPU time.
- No wait had the lowest p99 with 8 or more calls. It used 13% to 34% more CPU
  time than the fixed 3 ms wait with 16 or more.
- With 64 calls on the second machine, a budget of 5 ms raised the reply p99 from
  4.1 to 5.3 ms and saved nothing. 43 of its 96,000 replies took over 20 ms,
  against 0 with the fixed 3 ms wait, 5 with a budget of 10 ms and 61 with a
  1 ms wait.

Every trial had a constant number of calls, so this does not show a load that
rises and falls. Shared runners are noisy, and six seconds say nothing about
capacity. The [recordings](../benchmarks/pipecat/results/waits) hold every
trial. To repeat them, run

```sh
benchmarks/pipecat/.venv/bin/python benchmarks/pipecat/compare.py --calls 1 8 16 32 64 \
  --frames 300 --rounds 5 --modes stock ready wait1 wait3 budget5 budget10 --out trials.jsonl
```

## Redraw the figures

`benchmarks/pipecat/figures.py` draws every chart from the recordings in this
repository, and a test fails when a chart and its recording disagree.

## Compare on your machine

From version 0.1.1, one command compares Koetaba with stock Pipecat on the
machine it runs on. It needs no audio files, microphone or API keys.

```console
$ pip install "koetaba[pipecat]"
$ koetaba benchmark --calls 1,8,16,32
```

It needs Pipecat 1.16 or later. Earlier versions return the audio of several
packets at once, so the reply to one packet cannot be timed.

Each trial starts new server processes and sends every call one 20 ms packet
at a time over local WebSockets from another process. Both engines get the
same generated speech, the same Silero model and ONNX Runtime, and 0.8
seconds of warm-up. ONNX Runtime's telemetry is off for both. The order
changes from round to round.

| Option | Default | Meaning |
| --- | --- | --- |
| `--calls` | `1,8,16,32` | Simultaneous calls |
| `--processes` | `1` | Server processes that share the calls |
| `--policies` | `ready` | `ready` scores the windows that are waiting, up to eight at once. `single` scores one at a time. `wait1000us` waits up to 1,000 us for more, as [`max_wait_us=1000`](tuning.md#batch-wait) does. `budget10ms` stands for [`latency_budget_ms=10`](tuning.md#let-the-pool-choose). `native` is `ready` with the experimental [native backend](models.md#native-backend). |
| `--seconds` | `5` | Audio per call in a trial |
| `--rounds` | `3` | Trials of each configuration |
| `--sample-rate` | `16000` | Rate at which both engines hear the calls. With `8000`, Pipecat does not convert them to 16 kHz. |
| `--smoke` | | Only check that both engines agree on two calls |
| `--json`, `--html` | | Files for [a report](#save-and-share-a-report) |
| `--from` | | Show trials that `--json` saved instead of running new ones |

| Result | What it measures |
| --- | --- |
| CPU s, Cores | CPU time of all server processes after the warm-up, and that time divided by the elapsed time. Traffic is excluded. |
| CPU saved, Range | Median of the savings in each round, then the lowest and highest. A negative number means that Koetaba used more. |
| Peak MiB | Highest resident memory of each server process, added up. Memory that processes share is counted in each. Unknown on Windows. |
| Reply | From the scheduled send of a packet to its reply, including WebSockets, codecs and VAD |
| Pipeline | From queueing a packet in Pipecat until its last stage has processed it |
| Batch | Windows scored per run of the model |

Before it reports a saving, the command checks that every reply arrived,
every window was scored, and every speech decision equals stock Pipecat's.
If a trial fails one of these checks, its configuration shows the reason
instead of numbers, and the exit status is 1.

A few seconds on a busy laptop cannot show how many calls a server can hold.
Use this command to compare settings, then replay your real load for longer.

### What it suggests

After the tables the command names one tested configuration for each number of
calls, or tells you to keep the current analyzer.

```text
1 call: keep the current analyzer, because ready in 1 process did not save 5% CPU time in every round.
4 calls: VadPool(max_batch_size=8, max_wait_us=0) in 1 process. It saved 19.1% CPU time (11.7 to 27.9) with a reply p99 of 3.90 ms.
```

A configuration is suggested only if all of these hold in at least three rounds:

- every reply, window and speech decision matched stock Pipecat,
- the reply p99 stayed within 20 ms, the time between two packets,
- it saved at least 5% CPU time against stock Pipecat with as many processes,
- stock Pipecat with another tested number of processes did not use less.

If several configurations are within 5% of the least CPU time, the one with
the lowest reply p99 is named. The command never suggests settings that it did
not run, and it lists what it tested.

### Save and share a report

```console
$ koetaba benchmark --calls 8,32 --policies ready,wait1000us --json result.json --html report.html
```

`result.json` has every trial with its order, raw counters and errors, the
settings, the versions and the SHA-256 of the model and the audio. A value
that the system cannot tell is `null`. `report.html` shows the same numbers
with a dot for each round. It is one file without scripts that loads nothing.
Neither contains audio, host names or directories.

`koetaba benchmark --from result.json` prints the saved trials again and can
write the page later. The field `schema` changes when the format does, and
the command refuses a schema that it does not know.

### LiveKit Agents jobs

LiveKit Agents runs every call as a job in a process of its own. On Linux, the
same command compares the detectors that such jobs can use. Install Koetaba
with the [LiveKit Agents plugin](../examples/livekit-agents/README.md#install-in-an-existing-application)
and its `silero` extra.

```console
$ koetaba benchmark --profile livekit --calls 1,8,32
```

| Setup | Detector of each job |
| --- | --- |
| LiveKit's bundled detector | What `AgentSession` uses if you do not pass `vad` |
| livekit-plugins-silero | `silero.VAD.load()`, with a model in every job |
| Koetaba in every job | `KoetabaVAD.silero_defaults(VadPool(...))` |
| Shared worker, bundled or plugin rules | `KoetabaVAD.shared(...)` and one worker for the host, with the speech rules of the detector that it is compared with |

Every job is a real `AgentSession` that hears generated speech in real time,
at another moment than the other jobs. There are no rooms, network, turn
detection or AI services. CPU time and memory cover all jobs, the worker and
the processes that start them. Memory counts a page that several processes
share once. The latency runs from the moment a 32 ms window is complete to its
event in the session.

The command compares the shared worker with each of the other three setups and
says for each load whether it saved or cost CPU time and memory. It calls that a
difference only if at least three rounds agree and each shows 5% or more. It
does not recommend a shared worker with an event p99 above 20 ms, and shows no
result for one with other speech decisions. If a trial fails or you stop the
command, the report says that it is incomplete.

`--calls` takes 1, 2, 4, 8, 16, 32 and 64. `--seconds`, `--rounds`, `--smoke`,
`--json`, `--html` and `--from` work as above. The profile needs LiveKit Agents
1.9.6 or 1.9.7 and three CPUs, and refuses a load for which the memory is not
free. The longer [Linux trials](../examples/livekit-agents/LINUX.md) use the
same code. In [six rounds with version 0.1.1](../examples/livekit-agents/LINUX.md#six-rounds-with-version-011),
the shared worker used less CPU time than the plugin from 8 jobs and more than the
bundled detector at every load.

## Measure your own service

Choose a process count and batch wait for your workload before sizing a
service. The [replay harness](../benchmarks/pipecat/README.md) and the
[Linux capacity guide](../QUALITY.md#reproduce-the-linux-evidence) describe
the setup.
