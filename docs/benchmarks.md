# Benchmark results

For process-per-job deployments, see the LiveKit Agents replays on
[Linux](../examples/livekit-agents/LINUX.md) and [macOS](../examples/livekit-agents/JOBS.md).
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

These recordings predate the optional matrix model and the simplified
Pipecat replay pipeline. Both engines used the original Silero model with
four processes sharing eight server vCPUs on Linux ARM64,
with two more vCPUs for traffic. Calls reconnected every minute. All three
runs met the 20 ms reply p99 target overall and in every minute. “Stock” is
Pipecat's own Silero analyzer.

![Server cost of 128 calls for one hour, as in the table below.](assets/results.svg)

| | Stock, 128 calls | Koetaba, 128 calls | Koetaba, 256 calls |
| --- | ---: | ---: | ---: |
| Replies | 23,040,000 | 23,040,000 | 46,080,000 |
| Server CPU time | 15,197.6 s | 6,615.2 s | 12,307.9 s |
| Average cores | 4.2 | 1.8 | 3.4 |
| Peak sampled server RSS | 2,831.8 MiB | 668.5 MiB | 739.1 MiB |
| Reply p99 | 7.984 ms | 7.386 ms | 8.860 ms |
| Worst minute p99 | 13.607 ms | 7.603 ms | 10.394 ms |
| First reply after a reconnect, p99 | 68.381 ms | 3.332 ms | 48.541 ms |

![Reply p99 in each of the 60 minutes. All three runs stay below the 20 ms target.](assets/minutes.svg)

At 128 calls both engines produced identical VAD states. Koetaba used 76.4%
less peak server memory and 56.5% less server CPU time. At 256 calls it used
19% less CPU time than stock at 128. Stock at 256 calls hit the backlog
limit in the first minute.

These runs have limits.

- They do not establish the maximum capacity of either engine.
- At 256 calls the first reply after a reconnect took 48.5 ms at p99, above
  the 20 ms the [current check](../QUALITY.md) requires.
- An earlier 256-call run exceeded the per-minute budget twice. The host
  was shared with other work.
- With [eight processes](../benchmarks/pipecat/CAPACITY.md#matched-hour-after-fixing-analyzer-lifetime)
  Koetaba had worse latency than stock.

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
p99 is the maximum. The 256-call reconnect target still needs a full replay.

The [Linux report](../QUALITY.md#reproduce-the-linux-evidence) records
`join_p99_sample` for the session at that percentile. In this example the
session was ready 15.241 ms **before** the deadline, the client sent
2.770 ms late and the reply arrived 0.661 ms later. Server setup took
0.665 ms and finished before the session was ready. Adding it again
would double-count time.
Use offsets from this one session to locate delays.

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

## Redraw the figures

`benchmarks/pipecat/figures.py` draws every chart from the recordings in this
repository, and a test fails when a chart and its recording disagree.

## Measure your own service

Choose a process count and batch wait for your workload before sizing a
service. The [replay harness](../benchmarks/pipecat/README.md) and the
[Linux capacity guide](../QUALITY.md#reproduce-the-linux-evidence) describe
the setup.
