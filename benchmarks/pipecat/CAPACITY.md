# How many Pipecat calls stay within a 20 ms budget?

This test uses one dedicated Linux ARM64 VM with 10 vCPUs and 10 GiB of
memory on a shared M2 Max. CPU affinity is set before importing Pipecat
and ONNX Runtime and is verified by the parent. All servers use guest
CPUs 0–7. Two traffic generators each use one of CPUs 8 and 9. There was
no Docker CPU quota. The VM does not reserve physical cores on macOS.

## Reconnect budget and capacity limits

Revision `8e1ff9c` adds a 20 ms p99 requirement across all first replies
after replacement. It also rotates slot assignments to spread simultaneous
replacements across processes while keeping the original frame deadlines.
At 256 slots, the historical four-worker result below fails the new check.
Versions [0.1.0](#version-010-at-128-and-256-calls),
[0.1.1](#version-011-at-128-and-256-calls) and
[0.1.2](#version-012-at-128-and-256-calls) pass it.

These [one-minute diagnostics](results/soak/8e1ff9c-loaded) ran on a busy
host using the same four-worker settings for both engines. Both completed
12,000 frames at 4 calls and 96,000 at 32 calls. The VAD state digests
matched at each load. Each row has only 4 or 31 replacements, so the
first-reply p99 is the slowest observed replacement.

| Engine | Calls | Send p99, ms | Reply p99, ms | First reply p99, ms |
| --- | ---: | ---: | ---: | ---: |
| Stock | 4 | 8.368 | 25.286 | 93.141 |
| Koetaba | 4 | 39.701 | 137.678 | 85.060 |
| Koetaba | 32 | 12.346 | 53.473 | 29.241 |
| Stock | 32 | 65.174 | 459.950 | 1,148.843 |

Sender p99 alone exceeded 20 ms in two runs. Neither engine has a
passing point in this series. The [capacity comparison](SOAK_REPORT.md#compare-call-limits)
returns `ratio: null`. There is no measured maximum or evidence of a
twofold increase in maximum call count from these trials.

## Version 0.1.2 at 128 and 256 calls

Five consecutive one-hour trials of the source of version 0.1.2 on 2 January 2027,
with the settings of version 0.1.1 below. The [native backend](../../docs/models.md#native-backend)
ran without a batch wait, as it then scores on the calling thread. The host was a
shared Mac. Each trial started right after the one before.

| | Stock, 128 calls | Koetaba, 128 calls | Koetaba, 256 calls | Native, 128 calls | Native, 256 calls |
| --- | ---: | ---: | ---: | ---: | ---: |
| Replies | 23,040,000 | 23,040,000 | 46,080,000 | 23,040,000 | 46,080,000 |
| Replacements | 7,677 | 7,677 | 15,355 | 7,677 | 15,355 |
| Server CPU seconds | 11,385.3 | 4,747.2 | 6,824.5 | 5,085.6 | 5,145.6 |
| Peak sampled RSS, MiB | 2,800.1 | 615.8 | 733.4 | 465.0 | 586.1 |
| Reply p99, ms | 4.763 | 6.990 | 6.332 | 3.421 | 3.759 |
| Reply p99.9, ms | 15.351 | 8.181 | 7.349 | 4.077 | 6.822 |
| Worst minute p99, ms | 25.979 | 7.451 | 6.541 | 3.510 | 4.675 |
| Worst second p99, ms | 141.696 | 73.487 | 171.792 | 61.075 | 113.954 |
| Replies over 20 ms | 17,780 | 1,276 | 10,922 | 1,438 | 9,202 |
| First reply p99, ms | 28.363 | 2.848 | 2.987 | 3.188 | 3.348 |
| First replies over 20 ms | 201 | 11 | 27 | 12 | 29 |
| Data | [raw](results/soak/v0.1.2/stock-128.jsonl) | [raw](results/soak/v0.1.2/koetaba-128.jsonl) | [raw](results/soak/v0.1.2/koetaba-256.jsonl) | [raw](results/soak/v0.1.2/native-128.jsonl) | [raw](results/soak/v0.1.2/native-256.jsonl) |

Koetaba meets every limit at both loads, with either backend. Single seconds were
still slow, between 8 and 20 in each run. At each load all engines returned the same
VAD states. At 128 calls Koetaba used 58.3% less server CPU time and 78.0% less peak
sampled RSS than stock. Stock had the lower p99 over all replies.

Stock missed 20 ms in minutes 33 and 34. Other programs became active on the Mac
around that time, which may be the reason. Its first reply p99 was above 20 ms, as in
the earlier trials.

### CPU time is not work on this host

The native backend used 7% more CPU time than ONNX Runtime at 128 calls, and about as
much at 128 as at 256. We repeated each setting three times for one minute, in
alternating order, while macOS counted the cycles of the whole VM:

| | Calls | Server CPU time | VM cycles per second | Average clock |
| --- | ---: | ---: | ---: | ---: |
| Stock | 128 | 3.03 cores | 12.31 billion | 3.13 GHz |
| Koetaba | 128 | 1.36 cores | 4.52 billion | 2.49 GHz |
| Native | 128 | 1.44 cores | 3.18 billion | 1.51 GHz |
| Koetaba | 256 | 1.87 cores | 7.82 billion | 3.20 GHz |
| Native | 256 | 1.46 cores | 5.27 billion | 2.56 GHz |

macOS lowers the clock for a lighter load, so the same work takes more CPU time. In
cycles the native backend needed 30% less than ONNX Runtime at 128 calls and 33% less
at 256. The VM's cycles include the traffic generators and Linux itself, which are the
same for each engine at one load. These are medians, and the
[single values](results/soak/v0.1.2/cycles.json) come from `proc_pid_rusage`.

For the same reason, CPU seconds understate what Koetaba saves here against stock.

## Version 0.1.1 at 128 and 256 calls

Three consecutive one-hour trials of the source of version 0.1.1 on 30 December
2026, with the settings of version 0.1.0 below. The host was a shared Mac. Each
trial started after its CPUs had been at least 80% idle for three minutes.

| | Stock, 128 calls | Koetaba, 128 calls | Koetaba, 256 calls |
| --- | ---: | ---: | ---: |
| Replies | 23,040,000 | 23,040,000 | 46,080,000 |
| Replacements | 7,677 | 7,677 | 15,355 |
| Server CPU seconds | 11,374.0 | 4,796.8 | 8,345.2 |
| Peak sampled RSS, MiB | 2,725.8 | 618.4 | 739.3 |
| Reply p99, ms | 4.627 | 6.848 | 6.524 |
| Reply p99.9, ms | 7.045 | 7.691 | 7.654 |
| Worst minute p99, ms | 4.855 | 7.041 | 6.909 |
| Worst second p99, ms | 73.378 | 83.800 | 173.561 |
| Replies over 20 ms | 2,002 | 2,184 | 16,146 |
| First reply p99, ms | 20.659 | 2.763 | 2.892 |
| First replies over 20 ms | 95 | 11 | 26 |
| Data | [raw](results/soak/v0.1.1/stock-128.jsonl) | [raw](results/soak/v0.1.1/koetaba-128.jsonl) | [raw](results/soak/v0.1.1/koetaba-256.jsonl) |

Koetaba meets every limit at both loads. The slow minute that failed the trial of
version 0.1.0 at 128 calls did not come back. Its cause is still not known, so this
is no proof that it cannot happen again. Single seconds were still slow, 10 at 128
calls and 17 at 256.

At 128 calls both engines returned the same VAD states. Koetaba used 57.8% less
server CPU time and 77.3% less peak sampled RSS. Stock had the lower p99 over all
replies, and its first reply p99 was just above 20 ms. At 256 calls Koetaba used
26.6% less CPU time than stock at 128.

## Version 0.1.0 at 128 and 256 calls

Three consecutive one-hour trials of the released code on 30 December 2026,
with the settings of the [historical trials](#four-workers-at-128-and-256-calls)
below and the new routing. The host was a shared Mac. Each trial started after
its CPUs had been at least 80% idle for three minutes.

| | Stock, 128 calls | Koetaba, 128 calls | Koetaba, 256 calls |
| --- | ---: | ---: | ---: |
| Replies | 23,040,000 | 23,040,000 | 46,080,000 |
| Replacements | 7,677 | 7,677 | 15,355 |
| Server CPU seconds | 11,617.8 | 4,776.1 | 8,541.2 |
| Peak sampled RSS, MiB | 2,751.7 | 624.3 | 729.0 |
| Reply p99, ms | 5.734 | 6.876 | 6.779 |
| Reply p99.9, ms | 22.517 | 9.173 | 11.734 |
| Worst minute p99, ms | 15.481 | **104.644** | 7.126 |
| Worst second p99, ms | 157.753 | 311.107 | 137.258 |
| Replies over 20 ms | 29,228 | 11,230 | 22,688 |
| First reply p99, ms | 42.578 | 2.850 | 3.143 |
| First replies over 20 ms | 335 | 19 | 31 |
| Data | [raw](results/soak/v0.1.0/stock-128.jsonl) | [raw](results/soak/v0.1.0/koetaba-128.jsonl) | [raw](results/soak/v0.1.0/koetaba-256.jsonl) |

Koetaba at 256 calls meets every limit. Its first reply p99 was 48.541 ms in
the historical trial. In the session at that percentile the new call was ready
16.0 ms before its first frame was due. The client sent that frame 2.5 ms late
and the reply came 0.7 ms later. The code, the routing and the activity on the
host all differ between the two trials, so they do not show which of these
caused the improvement.

**Koetaba at 128 calls fails.** The p99 of its 11th minute was 104.644 ms, with
late replies in five of its seconds. The delay came after the send. The other
59 minutes stayed below 7 ms. Another program was using the host during that
part of the trial, but the recorded CPU load was no higher than in the minutes
around it, so the cause is not known. The trial counts as failed. No minute was
left out.

At 128 calls both engines returned the same VAD states. Koetaba used 58.9% less
server CPU time and 77.3% less peak sampled RSS. Stock had the lower p99 over
all replies. Its first reply p99 exceeds 20 ms. In the session at that
percentile the server needed 34 ms to set up the new call.

## Four workers at 128 and 256 calls

The following three consecutive one-hour trials met the 20 ms
scheduled-to-reply p99 target overall and in all 60 minutes. They
used revision `3e65323` and the same eight server vCPUs, four worker
processes, two client vCPUs, audio files and 60-second turnover.
Both ends ran uvloop. We used direct VAD dispatch with turn tracking
off. Koetaba's batch wait was 3 ms. This is a VAD-only round trip.
It excludes STT, LLMs and speech synthesis.

| Engine | Calls | Replies | CPU seconds | p99, ms | Worst minute p99, ms | p99.9, ms | Peak RSS, MiB | Data |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| Koetaba | 128 | 23,040,000 | 6,615.2 | 7.386 | 7.603 | 8.246 | 668.5 | [raw](results/soak/128.jsonl) |
| Koetaba | 256 | 46,080,000 | 12,307.9 | 8.860 | 10.394 | 37.256 | 739.1 | [raw](results/soak/256.jsonl) |
| Stock | 128 | 23,040,000 | 15,197.6 | 7.984 | 13.607 | 43.274 | 2,831.8 | [raw](results/soak/3e65323-stock/128.jsonl) |

At 128 slots both engines processed 14,399,904 windows and 7,677
replacements with identical VAD state digests. Koetaba reduced peak
sampled server RSS by 76.394% and server CPU time by 56.472%. RSS
is the highest once-per-second sum across server processes. Shared
pages count in each process. Client memory is excluded.

At twice the tested stock load, Koetaba processed 28,799,808 windows
and 15,355 replacements using 19.014% less server CPU time than stock
at 128. We then [requested 256 calls with stock](results/soak/3e65323-stock/256.jsonl).
The first minute left 137,723 of 768,000 replies outstanding at the
five-second backlog cutoff, so there is no stock p99 at this load.
These load points do not establish either engine's exact limit.

At 256 calls, 69,988 replies (0.152%) exceeded 20 ms. The first
reply after a replacement reached 48.541 ms p99. The maximum latency
was 300.897 ms. Do not apply the steady-state p99 to reconnections.
The [preceding 256-call trial](results/soak/3e65323-first/256.jsonl)
processed the same workload with the same settings and state digest.
Its overall p99 was 9.235 ms, but minutes 57 and 58 reached 52.266
and 50.188 ms respectively. The quality score uses the subsequent
128 and 256 runs in full. Earlier failures are preserved.

For both loads the input hashes, VAD state digest and completed counts
matched the [eight-worker trials](#matched-hour-after-fixing-analyzer-lifetime).
Worker count, host activity and process placement affect these results.
Test a representative workload on your own host before sizing a service.

Follow the [VM setup](../../QUALITY.md#from-a-local-docker-host) and use
a fresh output directory for each run.

```sh
export WORKERS=4 SERVER_AFFINITY=shared SERVER_LOOP=uvloop CLIENT_LOOP=uvloop
export TURN_TRACKING=off VAD_DISPATCH=direct MAX_WAIT_US=3000
export VAD_ENGINE=koetaba DURATION=3600
unset CALLS
./scripts/linux-soak benchmarks/pipecat/.audio/four-workers
./scripts/quality --runs benchmarks/pipecat/.audio/four-workers
CALLS=128 VAD_ENGINE=stock ./scripts/linux-soak benchmarks/pipecat/.audio/stock-control
uv run --no-project --python 3.13 python benchmarks/pipecat/soak_report.py --pair \
  benchmarks/pipecat/.audio/stock-control/128.jsonl \
  benchmarks/pipecat/.audio/four-workers/128.jsonl
```

## Workload

Each occupied slot sends one 20 ms Twilio-style message every 20 ms over
loopback. A separate coroutine receives the responses. The server
deserializes, resamples, queues the frame through Pipecat, awaits VAD and
serializes the reply. One Rust worker per server batches up to eight
distinct streams, allowing 1 ms for collection unless a trial specifies
a different wait. The model, codecs and
[synthetic speech fixture](LINUX.md#reproduce) follow the 64-call study.

With turnover enabled, every slot closes its WebSocket and opens a new
one once a minute at a staggered offset. Each connection has a new ID,
pipeline, analyzer and model state. The original schedule continues
through the handoff. The nominal concurrency counts slots. Live sockets
can briefly fall below that number while a call is replaced. The first
generation has a 40-frame silent warmup before the measured interval.
Replacement calls do not get an unmeasured warmup.

We validate completed responses and the per-session VAD window counts,
including partial windows discarded at disconnect. Trace hashes follow
connection ID order. The two worker layouts gave identical VAD state
hashes at both 64 and 128 calls for the same one-minute turnover workload.
These checks do not establish human-labelled accuracy.

## One-hour turnover trials

Each target has one hour of scheduled traffic. To pass, all frames and
VAD windows must be accounted for, and scheduled-to-reply p99 must stay
at or below 20 ms both overall and in every minute. None of the initial
trials met that target.
All latencies are milliseconds. A dash means the trial did not finish.

| Slots | Workers | Minutes within budget / measured | Overall p99 | Join p99 | Worst minute p99 | Raw data |
| ---: | ---: | ---: | ---: | ---: | ---: | --- |
| 64 | 4 | 47/60 | 24.46 | 67.83 | 674.37 | [complete](results/soak/initial/64.jsonl) |
| 128 | 8 | 38/60 | 172.60 | 300.32 | 628.90 | [complete](results/soak/initial/128.jsonl) |
| 256 | 8 | 36/59 | — | — | 8,266.73 | [overloaded](results/soak/initial/256.jsonl) |

**64 slots.** The lower-load control completed 11,520,000 replies with
3,839 replacements. 128,208 replies (1.11%) exceeded 20 ms. The median
minute p99 was 5.49 ms. Server CPU averaged 1.59 cores.

The [CPU samples](results/soak/initial/64-cpu.csv) are specific to this
control. Across 13 failing minutes, mean host idle time was 54.84%,
compared with 65.10% in 47 passing minutes. Mean guest CPU pressure was
0.50% and 0.41% respectively. We sampled macOS `iostat` idle time and
the VM's `/proc/pressure/cpu` every five seconds. Each minute reports the
mean idle percentage and the increase in `some total` divided by the
sampled duration. This was a shared host with other development work.
The association does not establish which activity caused the stalls.

**128 slots.** All 23,040,000 replies and 14,399,904 model windows
matched the schedule across 7,805 sessions, including 7,677 replacements.
714,460 replies (3.10%) exceeded 20 ms. Overall p99.9 was 471.72 ms.
The eight server processes used 3.51 CPU cores on average. Their summed
RSS grew from 1.02 GB after one minute to 1.27 GB by the end. RSS includes
shared memory and allocator caches. It does not measure leaked objects.

**256 slots.** Five seconds past the final deadline, 46,073,242 of
46,080,000 scheduled replies had arrived. The trial stopped with 6,758
outstanding. There was no final session or window validation. Of the
45,312,000 replies in the first 59 full minutes, 3,278,416 (7.24%)
exceeded 20 ms. The worst minute was minute 11. A checkpoint limits
backlog at minute boundaries, so longer stalls can occur within a minute.
There is no valid whole-hour percentile for this trial.

| Slots | Minutes with sender p99 > 20 ms | Minutes with post-send p99 > 20 ms | Longest run of passing minutes |
| ---: | ---: | ---: | ---: |
| 64 | 6 | 12 | 34 |
| 128 | 12 | 21 | 29 |
| 256 | 11 | 23 | 29 |

The 128- and 256-slot trials stayed within budget from minute 14 through 42, each
starting near 17 minutes past the hour. The similar timing warrants
checking host scheduling. This observation does not establish a cause.
Post-send time includes both endpoints, WebSockets, Pipecat and model
work. Neither the counts nor the percentiles are additive. A good median
minute (9.17 ms at 128, 7.36 ms at 256) obscures substantial queueing.

Subsequent recordings also include CPU percentages and counts of late
frames by process. At 100% a process consumes one logical core on average.
Each server handles slots with the same remainder modulo the number of
workers. The same rule assigns clients independently. The two breakdowns
describe the same frames. An overloaded checkpoint saves both distributions
of outstanding replies before stopping.

## Recheck after splitting the Python adapter

Commit `19be890` used the same fixture, server and client CPU sets,
worker counts and turnover schedule. Each trial requested 3,600 seconds.
Both stopped at the five-second backlog limit. The initial set remains under
[`initial`](results/soak/initial) for comparison.

| Slots | Checkpoint | Replies outstanding | Minutes in budget / recorded | Raw data |
| ---: | ---: | ---: | ---: | --- |
| 128 | 40 min | 3,069 / 15,360,000 | 6/39 | [overload](results/soak/19be890/128.jsonl) |
| 256 | 1 min | 8,432 / 768,000 | 0 recorded | [overload](results/soak/19be890/256.jsonl) |

At 128 slots each server accounted for 283,947 to 288,280 late replies
over 39 full minutes. Sender p99 exceeded 20 ms in 25 minutes. In the
final backlog, 351 outstanding replies belonged to server 2 and 2,718
to server 7 (zero-based). At 256 slots all eight servers had outstanding
work. The earliest incomplete checkpoint has no minute percentile.
No full-run p99 or state parity can be inferred for either run.

The host was shared with development jobs, including local builds. The
second set cannot establish a regression from the code change. A useful
next experiment is to alternate the two revisions on a quiet host and
measure event-loop stalls alongside sender lag.

A [32-slot control](results/soak/32.jsonl) used the same source fingerprint
as the 128/256 recheck, four workers, server vCPUs 0–7, traffic vCPUs 8–9
and a 60-second turnover period. All 5,760,000 replies arrived over 1,919
replacements. Only 32 of 60 minutes met the 20 ms p99 target. Overall p99
was 1,874.627 ms and 344,680 replies exceeded 20 ms. In the final minute,
p99 reached 5,156.875 ms, with both sender lag and time after sending
elevated. The cause is unresolved. This run predates the checkpoint and
connection setup changes below. It does not establish a safe call count.

## Direct dispatch under sustained turnover

At `4448b9c` we extended the [one-minute comparison](DISPATCH.md) to
3,600 seconds per load. The replay fingerprint was the same. Eight
Koetaba workers used uvloop, direct VAD dispatch and a 1 ms batch wait.
Both asyncio clients retained their dedicated vCPUs.

| Slots | Minutes in budget / recorded | Overall p99, ms | Worst minute p99, ms | Raw data |
| ---: | ---: | ---: | ---: | --- |
| 128 | 46/60 | 157.983 | 577.461 | [complete](results/soak/4448b9c/128.jsonl) |
| 256 | 9/49 | unavailable | 6,283.918 | [overload](results/soak/4448b9c/256.jsonl) |

All 23,040,000 replies and 14,399,904 inference windows were accounted
for at 128 slots. There were 7,677 replacements and 671,195 late replies.
The peak sampled server RSS was 1,202 MiB. At 256 slots, 75,198 of
38,400,000 scheduled replies missed the five-second backlog deadline
at minute 50. The runner stopped before validating final model states.
Sender p99 exceeded 20 ms in 19 of the 49 recorded minutes. Time after
send exceeded the same budget at p99 in 40 minutes, including all 19.
This includes both endpoints and transport. The short result did not
hold for an hour on this shared host.

## VAD-only turnover with uvloop clients

Revision `b7f96c9` also used uvloop in both clients. Turn tracking was
off, direct VAD dispatch was on and the eight workers used a 3 ms batch
wait. The fixture, CPU sets, frame deadlines and 60-second replacement
schedule stayed the same. The shared host had other activity.

| Slots | Minutes in budget / recorded | Overall p99, ms | Worst minute p99, ms | Raw data |
| ---: | ---: | ---: | ---: | --- |
| 128 | 45/60 | 92.560 | 908.519 | [complete](results/soak/b7f96c9/128.jsonl) |
| 256 | 4/13 | unavailable | 6,251.248 | [overload](results/soak/b7f96c9/256.jsonl) |

At 128 calls, all counts and the state digest matched the completed
`4448b9c` run. Server CPU time fell from 11,867.7 to 9,689.4 seconds.
478,673 replies exceeded 20 ms. At 256 calls, the five-second backlog
threshold stopped the run at minute 14 with 172,987 of 10,752,000
scheduled replies outstanding. All nine recorded minutes over budget
had both sender and after-send p99 above 20 ms. The two percentiles
can describe different frames. These results do not identify one cause.

For this configuration run the [Linux reproduction](../../QUALITY.md#from-a-local-docker-host)
with the following environment.

```sh
export SERVER_LOOP=uvloop CLIENT_LOOP=uvloop TURN_TRACKING=off
export VAD_DISPATCH=direct MAX_WAIT_US=3000 WORKERS=8 SERVER_AFFINITY=shared
export VAD_ENGINE=koetaba DURATION=3600
unset CALLS
```

A [256-call repeat](results/soak/96eebdc/256.jsonl) at `96eebdc` used
the same source and fixture hashes. It stopped at minute 15 with 362
outstanding responses. All 14 preceding minutes missed the p99 budget,
including 13 where the sender alone missed it.

The [worker-count controls](results/dispatch/96eebdc) kept the same eight
server vCPUs at 256 calls for 60 seconds each. With a 3 ms wait,
four workers used 525.8 MiB peak sampled RSS and eight used about
1,000 MiB. Reply p99 was 959.024 ms with four workers and 1,008.367
and 883.739 ms with eight. With a 1 ms wait, one four-worker trial
aborted and the repeat reached 653.609 ms. All complete trials had
matching VAD states and 479,808 inference windows. None met the budget.

## Completed hour at both loads

Revision `bfda8f6` used the VAD-only configuration above. We waited
for three minutes of low host activity before starting the first load.
Neither trial dropped a minute, call replacement or reply. Both overall
p99s met 20 ms. Neither trial met that requirement in every minute.

| Calls | Replies | Replacements | Minutes in budget | Reply p99, ms | p99.9, ms | Worst minute p99, ms | Raw data |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| 128 | 23,040,000 | 7,677 | 57/60 | 7.814 | 1,636.629 | 3,135.973 | [complete](results/soak/bfda8f6/128.jsonl) |
| 256 | 46,080,000 | 15,355 | 45/60 | 16.913 | 82.601 | 86.186 | [complete](results/soak/bfda8f6/256.jsonl) |

The runs processed 14,399,904 and 28,799,808 model windows. At 128
calls the state digest matched the prior complete trials. At 256 calls
391,651 replies took over 20 ms and p99 for the first reply after a
replacement was 62.125 ms. Peak sampled server RSS was 1,195.5 and
1,412.7 MiB respectively. At 128 calls a large stall in minute 15
coincided with host CPU contention. No interval was excluded.

The matching [stock control](results/soak/bfda8f6-stock/128.jsonl)
at 128 calls stopped with 91,221 replies outstanding after 11 minutes.
Sampled RSS reached 9,294 MiB by minute 10. The incomplete run cannot
establish an hourly RSS reduction, a capacity ratio or VAD parity.

## Matched hour after fixing analyzer lifetime

The benchmark retained analyzers through a cycle involving the start
callback and the Pipecat pipeline. At `64608f6` each live call owns
its analyzer until shutdown. Releasing a completed call frees the
analyzer even before cyclic collection. This matters particularly for
stock Pipecat because each analyzer owns an ONNX session. Use this
revision or later when comparing memory. The replay used the VAD-only
configuration above, in the order shown, on the same shared Mac.

| Calls | Engine | Peak sampled RSS, MiB | CPU seconds | Reply p99, ms | Minutes in budget | Raw data |
| ---: | --- | ---: | ---: | ---: | ---: | --- |
| 128 | Stock | 3,964.7 | 15,836.0 | 26.863 | 37/60 | [complete](results/soak/64608f6-stock/128.jsonl) |
| 128 | Koetaba | 1,145.1 | 10,550.2 | 611.864 | 35/60 | [complete](results/soak/64608f6-eight/128.jsonl) |
| 256 | Koetaba | 1,331.4 | 16,277.0 | 121.748 | 18/60 | [complete](results/soak/64608f6-eight/256.jsonl) |

Both 128-call trials processed 23,040,000 frames and 14,399,904 inference
windows with 7,677 replacements and identical VAD states. Koetaba used
71.117% less peak sampled RSS and 33.378% less server CPU time. Reply
latency was worse. Sender p99 alone reached 61.303 ms on Koetaba and
2.538 ms on stock. These were separate hours on a shared host. The
control cannot isolate the source of the latency difference.

All 46,080,000 replies arrived at 256 calls. There were 28,799,808
model windows and 15,355 replacements. The state digest matched the
earlier complete hour. The 16.913 ms p99 did not repeat.

```sh
dir=benchmarks/pipecat/results/soak
uv run --no-project --python 3.13 python benchmarks/pipecat/soak_report.py --pair \
  "$dir/64608f6-stock/128.jsonl" "$dir/64608f6-eight/128.jsonl"
```

## One-minute screening

Each row is one 60-second trial. Latencies are in milliseconds. A late
response is measured from **scheduled send** to receipt, including time
spent waiting for the sender or a new connection. A join is the first
scheduled frame on a replacement connection.

| Slots | Processes | Replacements | Sender p99 | Reply p99 | Join p99 | Raw data |
| ---: | ---: | ---: | ---: | ---: | ---: | --- |
| 128 | 4 | 0 | 40.76 | 1,549.14 | — | [fixed](results/capacity/screen-128-4-0.jsonl) |
| 256 | 8 | 0 | 167.19 | 980.13 | — | [fixed](results/capacity/screen-256-8-0.jsonl) |
| 64 | 2 | 63 | 10.14 | 157.39 | 290.36 | [turnover](results/capacity/screen-64-2-60.jsonl) |
| 128 | 4 | 125 | 380.25 | 655.66 | 816.89 | [turnover](results/capacity/screen-128-4-60.jsonl) |
| 192 | 6 | 188 | 1.36 | 5.40 | 2.11 | [turnover](results/capacity/screen-192-6-60.jsonl) |
| 256 | 8 | 251 | 696.68 | 2,583.29 | 2,609.15 | [turnover](results/capacity/screen-256-8-60.jsonl) |
| 32 | 2 | 31 | 1.55 | 5.38 | 2.04 | [turnover](results/capacity/spread-32.jsonl) |
| 64 | 4 | 63 | 1.36 | 3.96 | 2.52 | [turnover](results/capacity/spread-64.jsonl) |
| 96 | 6 | 94 | 16.85 | 136.71 | 196.18 | [turnover](results/capacity/spread-96.jsonl) |
| 128 | 8 | 125 | 31.96 | 211.63 | 305.74 | [turnover](results/capacity/spread-128.jsonl) |

192 calls passed once, while smaller loads missed in other trials.
This is a noisy system measurement. The sender itself missed the budget
in multiple trials. The time after the actual send is recorded separately
in newer files. Host scheduling and simultaneous developer activity
could affect both sides. No production capacity guarantee follows from
these short runs.

## Changes to checkpoint accounting

The runs above used polling to count outstanding work. If the parent
resumed late, an overdue reply could be counted as on time at a checkpoint.
When the parent wakes at or after the deadline, the revised runner uses
the recorded receive delays and each slot's scheduled offset to reconstruct
which replies arrived by the fixed cutoff, to microsecond precision.
CPU percentages use actual elapsed time between samples for each process.
The original recordings remain unmodified. These fixes change the source
fingerprint and require fresh trials for scoring.

See the [report guide](SOAK_REPORT.md) for the terminal and JSON summaries.

## Preparing replacement connections

The current client encodes the 183-frame payload cycle once per client
process. It adds the connection ID and rotates the encoded messages at
each join. The regression test verifies identical wire bytes against
`traffic.media`. In a local Python 3.13 microbenchmark, CPU time for
preparing one connection fell from 434 to 11 microseconds, with 359
microseconds of additional setup per client process. Each value is a
median across ten alternating groups of 24 IDs (128 through 151) except
for the one-time setup, averaged across 24 constructions. Each cycle
used 183 synthetic frames of 160 identical bytes, with the byte value
equal to the frame index. These timings exclude sockets, VAD and Pipecat.

## Reproduce

Prepare the Linux environment as described in the [scoring guide](../../QUALITY.md).
To select a single configuration from the repository root:

```sh
export PYTHONPATH="$PWD/bindings/python/python"
export LOGURU_LEVEL=WARNING OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
cd benchmarks/pipecat
.venv/bin/python capacity.py --calls 128 --workers 8 --clients 2 \
    --seconds 60 --turnover 60 --out .audio/sample.jsonl
```

Set `--turnover 0` for a fixed population. Use a fresh path each time.
Run `./scripts/soak` from the repository root for the two one-hour trials.
A trial needs eight bytes of shared timing buffers per scheduled frame
(about 352 MiB for 256 calls for one hour), plus model and pipeline memory.
A minute checkpoint more than five seconds behind records overload and
aborts to bound the backlog. An interrupted run cannot pass the gate.
