# Benchmark results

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
| `--policies` | `ready` | `ready` scores the windows that are waiting, up to eight at once. `single` scores one at a time. `wait1000us` waits up to 1,000 us for more, as [`max_wait_us=1000`](tuning.md#batch-wait) does. `budget10ms` stands for [`latency_budget_ms=10`](tuning.md#let-the-pool-choose). |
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

## Measure your own service

Choose a process count and batch wait for your workload before sizing a
service. The [replay harness](../benchmarks/pipecat/README.md) and the
[Linux capacity guide](../QUALITY.md#reproduce-the-linux-evidence) describe
the setup.
