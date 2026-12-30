# LiveKit Agents jobs in real rooms on Linux

The [replay](LINUX.md) hands audio to `AgentSession` directly. This trial sends
it over WebRTC. Every call is a room with a caller who publishes speech and a
job that AgentServer starts in a process of its own. Callers leave at staggered
moments, one per slot and minute, and a new room with a new job takes the place.
Use it to choose a number of calls for one host, and to hold that load for an hour.

With version 0.1.1 and an undisturbed network, every setup stayed far below the 20 ms
limit. The worker inside AgentServer usually needed less CPU time than LiveKit's bundled
detector: less in [44 of 48 pairs](#six-pairs-on-hosted-machines) on small hosted machines,
and 9 to 10% less [with 48 calls and paired requests](#five-setups-with-48-calls) on a
larger one. `koetaba serve` needed more, 12.8% [in an hour with 32 calls](#one-hour-with-32-calls).
Peak memory differed by less than 3% on the larger machine.

## Short feedback loop

After the [Linux setup](#run-it), keep the VM and Python environment running.
Reinstall the adapter after editing it. Rebuild the base wheel too if its
sources changed. The driver imports the installed packages in each child.

For a first pass without a server, run the unpaced comparison on Linux
with uvloop and one available CPU per call. Use the same installed wheels
and dependencies as for the room trial.

```sh
LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE=0 "$py" examples/livekit-agents/linux_burst.py \
  --calls 8 --rounds 2 --output "$work/burst.json"
```

This reuses one process per call, resets every stream and reverses the
order in the second round. It compares LiveKit's built-in detector (D)
with one (T) and, by default, two (M) worker threads. Add
`--worker-threads 4` to try four threads in M. Add `--inline` to
include Koetaba running in the job (I). Use `--calls 1` for D and T.
The driver saves one practice pass per detector under `warmup`, separate
from the measured rounds in `runs`. Each process sends 16 warm-up
packets and then 416 packets of 50 ms, waiting for each packet's
events before sending the next one. Each
call must produce 650 timed windows. The driver checks each call's
event types, positions, speaking flags, probabilities, duration fields
rounded to six decimals and event audio against its first D run.
Timing and CPU exclude warm-up, hashing and shutdown.

This deliberately creates a backlog at the shared worker. Its p99
measures the time from handing over a packet to reading the event.
Use the WebRTC trial below for room latency, memory and job turnover.

```sh
uv pip install --python "$py" --reinstall --no-deps ./examples/livekit-agents
rooms=examples/livekit-agents/linux_rooms.py
server=$(command -v livekit-server)
export OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1

# Smoke test the parent worker on its own.
"$py" "$rooms" --server "$server" --quick --seconds 5 --arms L --calls 8 \
  --output "$work/loop-smoke.json"

# Compare the built-in detector and the parent worker in both orders.
"$py" "$rooms" --server "$server" --quick --calls 8 --rounds 2 \
  --output "$work/quick.json"
```

`--quick` still sends audio over WebRTC and dispatches one job per room.
It defaults to D and L, holds the same jobs for 12.48 seconds (three
speech periods), and samples PSS once per second. Each job must cover
the entire measurement and hear at least one complete utterance. Startup
and shutdown add to the wall time reported in `elapsed_s`. A container
needs a network interface besides loopback for local WebRTC. An isolated
Docker internal network works.

Keep the same event loop and preload setting on both sides. The default
uses asyncio and the SDK's normal preload. For jobs that only use VAD,
`export LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE=0` disables eager loading
of **both** Silero and the end-of-turn model. This can move work to the
start of a call. Unset the variable to restore the SDK default. The driver
forwards only this SDK setting to AgentServer and records it in the plan.
Use `--job-uvloop` with uvloop installed to change every job's loop.
The parent keeps asyncio.

Use the short run to screen changes. Compare completed windows, speech
errors and p99 alongside CPU and peak PSS. With L the parent already
includes inference CPU. Its worker counters include warm-up and drain.
Confirm promising results with turnover on the same CPU budget. For
example, to test eight VAD-only jobs on two agent CPUs, run both commands
below. LiveKit Server and the callers need separate CPUs. Changing
`--cpus` also changes the CPUs available to those processes.

```sh
export LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE=0
"$py" "$rooms" --server "$server" --quick --arms D L --cpus 2 --calls 8 \
  --rounds 2 --output "$work/quick-two-cpus.json"
"$py" "$rooms" --server "$server" --arms L D --cpus 2 --calls 8 \
  --rounds 2 --seconds 60 --output "$work/turnover-two-cpus.json"
unset LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE
```

## Eight rooms on eight agent CPUs

To test whether keeping each job on one CPU helps, use `--job-cpus 1`.
The driver assigns the eight call slots to eight different CPUs. Each
replacement job uses the same CPU as its predecessor. The parent, including
the shared model in L, can use all eight. LiveKit Server and the callers
used two additional CPUs here.

```sh
export LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE=0
"$py" "$rooms" --server "$server" --quick --arms D L --cpus 8 --calls 8 \
  --job-cpus 1 --job-uvloop --rounds 2 --output "$work/quick-eight.json"
"$py" "$rooms" --server "$server" --arms L D --cpus 8 --calls 8 \
  --job-cpus 1 --job-uvloop --rounds 3 --seconds 60 --output "$work/eight.json"
unset LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE
```

By default each job can use the full agent CPU set. With `--job-cpus N`,
the driver takes groups of N CPUs in order, wrapping at the end of the set.
Groups can overlap. On Linux, affinity applies per thread. The job sets it on
existing threads before connecting to the room. New threads inherit it.
The driver records the groups in `plan.job_groups` and checks every job,
including replacements. A deployment needs its own way to allocate slots.
Recheck latency with the other work your jobs do before limiting their CPUs.

On a Linux arm64 VM with a shared Apple M2 Max host, the parent worker
used less peak PSS in each complete pair with turnover. CPU time went
in both directions. Both arms ran VAD-only jobs with preload disabled,
uvloop 0.24.0 in jobs and asyncio in the parent. The VM ran Python
3.13.18, LiveKit Agents 1.9.7 and LiveKit Server 1.14.1.

One replacement job in the [first series](results/linux-rooms-eight.json)
received no windows with the bundled detector. It left only 125 scored
utterances against 128 on the other side. We excluded that pair and
[repeated both arms](results/linux-rooms-eight-retry.json) in the original
order. In the three complete pairs, all 384 scored utterances per side
matched. The median change in CPU time was +4.7% and in peak PSS
was −2.6%. Although every event p99 met the 20 ms limit, individual
events crossed it 180 times with L and six times with D.

| Run order | CPU seconds D / L | Peak PSS MiB D / L | Event p99 ms D / L |
| --- | ---: | ---: | ---: |
| D then L | 23.93 / 30.35 | 588.40 / 573.96 | 2.059 / 7.389 |
| L then D | 26.53 / 25.19 | 589.35 / 574.06 | 2.210 / 4.555 |
| L then D (repeat) | 25.89 / 27.10 | 588.76 / 573.46 | 2.319 / 10.114 |

The callers and LiveKit Server also used more CPU time in the run with
30.35 agent CPU seconds. The measurements cannot separate host load from
the effect of changing the detector. The short runs alone would have
given a different impression. L used 2.1% and 4.8% less CPU time in the
two pairs without turnover.

## Compare socket requests

To measure [paired requests](SHARED_SDK.md#send-two-ready-windows-together),
install the adapter and the Python client from the same checkout. Compare
L and P to keep the model on the parent loop. T puts it on a dedicated
thread in the same parent. All three use the same SDK model. The CPU and
memory measurements include the parent in full.

```sh
export LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE=0
"$py" "$rooms" --server "$server" --quick --arms D T P L --cpus 8 --calls 8 \
  --job-cpus 1 --job-uvloop --output "$work/paired-screen.json"
"$py" "$rooms" --server "$server" --arms T D --cpus 8 --calls 8 \
  --job-cpus 1 --job-uvloop --seconds 60 --rounds 3 --output "$work/paired-rooms.json"
unset LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE
```

The driver rejects a P or T run if the worker did not combine any
windows. Its counters include startup and drain. Divide `worker.paired`
by `worker.succeeded` for the fraction of requests saved compared with
one request per window.

In the [12.48-second screen](results/linux-rooms-paired-screen.json) T
made 2,865 requests for 4,474 windows, including startup and drain. P
made 2,874 requests for 4,491 windows. Both saved about 36% of socket
round trips. Every window still needed its own model prediction. The
screen measured each detector once. T had the lowest event p99, so we
compared it with D under turnover.

| Detector | CPU seconds | Peak PSS MiB | Event p99 ms |
| --- | ---: | ---: | ---: |
| D | 4.77 | 584.55 | 2.383 |
| T | 4.75 | 576.27 | 1.914 |
| P | 4.82 | 574.48 | 2.704 |
| L | 4.91 | 574.72 | 2.714 |

With [turnover in three pairs](results/linux-rooms-paired.json), T used
less CPU time in two pairs and less peak PSS in all three. The median
paired changes were −0.55% in CPU time and −2.27% in peak PSS. CPU times
overlap. These results do not establish a consistent CPU saving. Event
p99 increased in all three pairs. Neither detector had a single event over
20 ms. Each matched all 384 scored utterances across the three runs.

| Run order | CPU seconds D / T | Peak PSS MiB D / T | Event p99 ms D / T |
| --- | ---: | ---: | ---: |
| T then D | 24.37 / 24.55 | 590.91 / 576.22 | 2.218 / 2.906 |
| D then T | 25.12 / 24.58 | 589.34 / 575.98 | 2.205 / 2.865 |
| T then D | 25.32 / 25.18 | 589.48 / 576.38 | 2.137 / 3.133 |

T handled 57,504 windows in 36,803 requests including startup and drain.
The runs used the same VM, software versions and CPU settings as the
eight-CPU trial above. Host load varies between series. Compare D and T
within this series to evaluate the trade-off.

## Worker placement

Use `--worker-cpu 0` to keep T's selector thread on the first CPU
available to the agents. The argument is a zero-based index into the
sorted agent CPU set. The report records the actual ID in
`plan.worker_cpu`. For example, with CPUs 4–11, index 0 selects CPU 4.
The [worker API](SHARED_SDK.md#keep-the-selector-on-one-linux-cpu)
takes the actual ID. The jobs still occupy all eight CPUs in both
arms, so one job shares the selected CPU with the worker.

```sh
export LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE=0
"$py" "$rooms" --server "$server" --quick --arms D T --cpus 8 --calls 8 \
  --job-cpus 1 --job-uvloop --worker-cpu 0 --rounds 2 --output "$work/placement.json"
unset LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE
```

Use the same command without `--worker-cpu 0` to allow migration. To
include turnover, replace `--quick` with `--seconds 60` and change the
output path. The driver checks the thread's CPU mask after draining
and rejects a parent worker with streams still active.

`usage.parent_cpu_s` includes every AgentServer thread, including
T's worker. `usage.children_cpu_s` includes the jobs, idle processes
and other descendants. Both are parts of `usage.agents_cpu_s`. Add
only `usage.worker_cpu_s` for an external ONNX worker when computing
the total. The model timer covers warm-up and drain as well, so its
interval differs from the process CPU counters.

### Compare one and two worker threads

Use M to split the same calls across threads in AgentServer. With
the default of two, even slots connect to the first socket and odd
slots to the second. A replacement job opens a new connection on the
same socket, with fresh model state. Each thread serves its requests in order without
waiting to fill a batch.

```sh
LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE=0 "$py" "$rooms" --server "$server" \
  --quick --arms D T M --cpus 8 --calls 8 --job-cpus 1 --job-uvloop \
  --worker-cpu 0 --rounds 2 --output "$work/threads.json"
```

The worker threads share the eight agent CPUs with the jobs. With
`--worker-cpu 0`, T uses the first CPU and M starts on the first CPU
and uses consecutive CPUs in the allowed set. Omit the flag to let
the scheduler place them. Use `--worker-threads N` with M to choose
from two threads up to the smaller of the call count and agent CPU
count. Slot `i` goes to thread `i % N`. Check `plan.worker_cpus` against
the observed masks in `worker.threads`. The totals include all threads.
See [how to route jobs](SHARED_SDK.md#split-the-calls-across-threads).
The SDK worker still defaults to one separate process.

### Four and eight threads in eight rooms

The [four-thread screen](results/linux-rooms-threads4-screen.json) used
`--quick --arms M D I --worker-threads 4 --rounds 2`. The
[eight-thread screen](results/linux-rooms-threads8-screen.json) used
`--quick --arms D M --worker-threads 8 --rounds 2`. Both used the same
eight agent CPUs and two load CPUs on Linux arm64, LiveKit Agents 1.9.7,
one CPU per job, uvloop, preload off and `--worker-cpu 0`. Each job
in the second screen shared a CPU with its parent-side listener. Both
screens used the working Python sources with an existing native extension.

Each cell lists D first, followed by the named detector in the same
round. The inline detector (I) runs the SDK model inside each job
without a worker or socket.

| Detector | Order | CPU seconds | Peak PSS MiB | Event p99 ms |
| --- | --- | ---: | ---: | ---: |
| M, 4 threads | M D I | 4.61 / 4.93 | 604.54 / 592.89 | 1.972 / 2.021 |
| M, 4 threads | I D M | 4.37 / 4.41 | 607.32 / 593.06 | 1.894 / 2.002 |
| I, inline | M D I | 4.61 / 4.23 | 604.54 / 605.08 | 1.972 / 1.351 |
| I, inline | I D M | 4.37 / 4.07 | 607.32 / 604.55 | 1.894 / 1.465 |
| M, 8 threads | D M | 4.64 / 4.58 | 608.87 / 592.79 | 1.850 / 1.680 |
| M, 8 threads | M D | 4.83 / 4.95 | 604.27 / 591.98 | 2.030 / 1.728 |

Each run scored 24 utterances with no misses, splits or events over
20 ms. With eight threads the median paired change was −12.0% in p99
and −2.3% in peak PSS. CPU changes ranged from −1.3% to +2.5%.
Inline used less CPU in both rounds and had lower p99, with mixed PSS.
These 12.48-second runs held all eight jobs open.

### Eight threads with job turnover

We repeated the [eight-thread comparison](results/linux-rooms-threads8.json)
with a new job in each room slot once a minute. The VM, CPU placement and
model settings matched the short runs. Both detectors used the same SDK
Silero model. The shared parent also handled the socket traffic.

```sh
LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE=0 "$py" "$rooms" --server "$server" \
  --arms D M --cpus 8 --calls 8 --job-cpus 1 --job-uvloop --worker-cpu 0 \
  --worker-threads 8 --seconds 60 --rounds 3 --output "$work/turnover-eight.json"
"$py" "$rooms" --summarize "$work/turnover-eight.json"
```

| Order | CPU seconds D / M | Peak PSS MiB D / M | Event p95 ms D / M | Event p99 ms D / M | Events over 20 ms D / M |
| --- | ---: | ---: | ---: | ---: | ---: |
| D M | 24.23 / 22.45 | 606.33 / 595.07 | 1.221 / 1.029 | 1.936 / 1.682 | 0 / 0 |
| M D | 25.45 / 23.29 | 603.74 / 593.48 | 1.315 / 1.064 | 2.076 / 1.827 | 0 / 0 |
| D M | 25.21 / 25.00 | 604.22 / 594.53 | 1.276 / 1.140 | 1.920 / 2.036 | 0 / 0 |

Both detectors matched all 384 scored utterances. D emitted 44,748
events and M emitted 44,759 during measurement. M used less CPU time
and peak PSS in all three pairs. The median paired changes were −7.35%
in CPU time, −1.70% in peak PSS and −11.99% in event p99. The CPU and
p99 ranges overlap. In the last pair p99 rose by 6.04%, and the median
paired changes in event p99.9 and speech start p99 were +8.62% and
+3.43%. Three pairs on a shared host leave the tail improvement uncertain.

Under continuous unpaced input the same eight threads used more CPU.
In [four rounds](results/linux-burst-threads8.json) with eight jobs, the
median paired CPU change was +106%. All 5,200 windows per run matched
the control's event and audio hashes. Use the room trial to choose
placement for live calls and check backlog separately.

### Two threads in eight rooms

In the [12.48-second runs](results/linux-rooms-threads-screen.json) with D, T and M,
both threads handled four calls each. The Linux arm64 VM had eight agent
CPUs and two CPUs for the callers and LiveKit Server. We used LiveKit
Agents 1.9.7, Python 3.13.18 and the Python sources under test over
the existing native wheel. These runs used a shared Apple M2 Max host.

| Order | CPU seconds D / T / M | Peak PSS MiB D / T / M | Event p99 ms D / T / M |
| --- | ---: | ---: | ---: |
| D, T, M | 4.53 / 4.59 / 4.50 | 607.70 / 592.79 / 591.47 | 2.040 / 2.327 / 2.454 |
| M, T, D | 4.96 / 4.59 / 4.44 | 604.95 / 591.84 / 591.84 | 1.986 / 2.110 / 1.856 |

M used 0.7% and 10.5% less CPU time than D. Its peak PSS fell by 2.7%
and 2.2%. Event p99 rose by 20.3% in the first round and fell by 6.5%
in the second. No detector missed or split any of its 48 scored
utterances or delivered an event over 20 ms. The first CPU difference
was only 0.03 seconds. Check turnover before choosing a deployment.

For [two rounds with turnover](results/linux-rooms-threads.json) we used
`--arms M D T --rounds 2 --seconds 60` without `--quick` and kept the
same CPU and job settings. This put D between the two candidates in
both rounds. Every call slot changed jobs once. Each thread of M served
eight connections and had no active streams left after drain.

| Order | CPU seconds D / T / M | Peak PSS MiB D / T / M | Event p99 ms D / T / M |
| --- | ---: | ---: | ---: |
| M, D, T | 26.79 / 24.64 / 22.37 | 606.41 / 594.30 / 593.26 | 2.037 / 2.773 / 1.988 |
| T, D, M | 26.06 / 25.18 / 25.07 | 608.23 / 591.94 / 591.84 | 2.113 / 3.002 / 2.897 |

M used 47.44 CPU seconds in total, compared with 52.85 for D and
49.82 for T. Relative to D, the CPU reduction for M ranged from
3.8% to 16.5% and the peak PSS reduction from 2.2% to 2.7%. M had
a lower p95 in both rounds. Its p99 fell by 2.4% in one and rose
by 37.1% in the other. Four of its 29,819 events took more than
20 ms, all in the second round, with a maximum of 27.829 ms.
Neither D nor T had an event over 20 ms. All three matched all
256 scored utterances per detector. Two rounds on this host leave
the size of the CPU saving and the effect on tail latency uncertain.

### Short runs without turnover

Both series used 12.48 seconds per arm on the same Linux arm64 VM.
Each pair used the same eight agent CPUs and two load CPUs, with
one job per room. The job masks, uvloop and preload settings matched.
The shared client decoded both scores in one operation and the
adapter used a single queue for each direction.

| T placement | Order | CPU seconds D / T | Peak PSS MiB D / T | Event p99 ms D / T |
| --- | --- | ---: | ---: | ---: |
| [CPU 0](results/linux-rooms-steady-screen.json) | D then T | 4.91 / 4.50 | 590.78 / 576.23 | 2.074 / 2.303 |
| CPU 0 | T then D | 5.09 / 4.58 | 591.17 / 575.95 | 2.272 / 2.732 |
| [Any agent CPU](results/linux-rooms-steady-free.json) | T then D | 5.06 / 5.36 | 590.61 / 575.84 | 2.065 / 3.323 |
| Any agent CPU | D then T | 5.18 / 4.64 | 591.06 / 577.40 | 2.192 / 3.092 |

With the worker pinned, T used 8.35% and 10.02% less CPU time than D.
Without pinning, CPU time rose by 5.93% in one pair and fell by 10.42%
in the other. T had lower peak PSS and higher event p99 in all four
pairs. Neither arm missed or split an utterance in these runs. The
two series ran at different times on a shared host. The results alone
cannot isolate the effect of CPU placement.

### One replacement per room

For [three 60-second pairs](results/linux-rooms-steady.json) we used
`--arms T D --seconds 60 --rounds 3 --worker-cpu 0` with the same CPU,
job, preload and loop settings. Each run covered 16 jobs in eight slots.

| Order | Total CPU seconds D / T | Parent D / T | Descendants D / T | Peak PSS MiB D / T | Event p99 ms D / T |
| --- | ---: | ---: | ---: | ---: | ---: |
| T then D | 25.30 / 24.52 | 1.05 / 3.23 | 24.25 / 21.29 | 590.64 / 577.55 | 2.246 / 2.745 |
| D then T | 26.73 / 23.73 | 1.04 / 3.04 | 25.69 / 20.69 | 591.97 / 578.96 | 2.471 / 2.597 |
| T then D | 21.13 / 27.22 | 0.91 / 3.81 | 20.22 / 23.41 | 587.73 / 576.62 | 1.976 / 2.950 |

The CPU changes were −3.08%, −11.22% and +28.82%. The median was
−3.08%, but T used **75.47 CPU seconds in total versus 73.16 for D**.
CPU ranges overlapped. In the final pair, callers also used 16.67 CPU
seconds in T and 13.16 in D, on their own CPUs. This series cannot
establish consistent CPU savings. Peak sampled PSS fell in every pair
with a median change of −2.20%. Event p99 rose in every pair, with a
median change of +22.22%.

D and T delivered 44,735 and 44,728 measured windows respectively.
Neither had a window over 20 ms or missed or split any of the 384
utterances evaluated per arm. Including warm-up and drain, T sent
36,789 requests for 57,478 windows. Every connection closed and the
worker recorded zero inference errors.

## Eight rooms on two agent CPUs

In [two pairs with turnover](results/linux-rooms-loop.json), the parent
worker (L) used 1.5% and 6.2% less CPU time than the bundled detector
(D). Peak PSS fell by 15.4 and 13.8 MiB. Each run lasted 60 seconds and
served 16 jobs. Each detected all 128 scored utterances without splitting
any. The table always shows D first, regardless of which ran first.

| Run order | CPU seconds D / L | Peak PSS MiB D / L | Event p99 ms D / L |
| --- | ---: | ---: | ---: |
| L then D | 25.13 / 24.76 | 593.17 / 577.76 | 2.324 / 2.177 |
| D then L | 25.16 / 23.59 | 592.10 / 578.34 | 3.712 / 1.477 |

These are the VAD-only settings above, with asyncio and model preload
disabled on both sides. The Linux arm64 VM had eight more CPUs for
LiveKit Server 1.14.1 and callers. It ran Python 3.13.18 and LiveKit
Agents 1.9.7 on a host shared with other workloads. In short screens
with eight agent CPUs, CPU time sometimes went up. Two pairs on one
machine cannot establish a cost saving for a deployment.

## One hour with 32 calls

Two trials of one hour each with the source of version 0.1.1 on 31 December 2026,
one after the other. Every minute each of the 32 rooms was replaced by a new one
with a new job. The Linux arm64 VM had eight CPUs for the agents and two for
LiveKit Server and the callers, on a shared Apple M2 Max. The jobs used asyncio
and the SDK's normal preload.

| | Bundled detector (D) | `koetaba serve` (S) |
| --- | ---: | ---: |
| Jobs, all finished | 1,952 | 1,952 |
| Windows in the hour | 3,575,220 | 3,575,041 |
| Utterances missed or split | 0 of 25,095 | 0 of 25,095 |
| Event p99 | 0.615 ms | 0.938 ms |
| Worst minute p99 | 0.702 ms | 1.020 ms |
| Longest event | 71.1 ms | 18.1 ms |
| CPU time | 3,492.5 s | 3,940.0 s (+12.8%) |
| Peak memory | 1,765 MiB | 1,815 MiB (+2.8%) |

Both met the 20 ms limit in every minute. Memory did not grow over the hour with
either. **`koetaba serve` cost more CPU time and memory than the bundled detector**,
as in the other series with it on this page. It scored 1.03 windows per batch, so
almost nothing was shared.

The first attempt at D [stopped in its 54th minute](results/linux-rooms-hour-stalled.json)
and counts as incomplete. The driver read the callers' reports only after the
measurement. Once they filled the pipe, all callers waited. The driver now reads
them all the time, and both hours were run again. [Data](results/linux-rooms-hour.json).

## Five setups with 48 calls

Four rounds of two minutes with the source of version 0.1.1 on 31 December 2026, on
the same machine and with the same settings as the hour above. Every second round
ran in the reverse order. `paired=True` sends
[two windows in one request](SHARED_SDK.md#send-two-ready-windows-together) when one
packet completes both.

| Detector | CPU time | Change in four pairs | Memory | Change | Event p99 | Highest |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| LiveKit's bundled detector (D) | 175.1 s | | 2,273 MiB | | 0.64 ms | 0.64 ms |
| Worker on AgentServer's loop (L) | 164.0 s | -6.4% (-7.1 to -5.0) | 2,266 MiB | -0.3% (-0.4 to 0.0) | 0.53 ms | 0.53 ms |
| The same with `paired=True` (P) | 158.2 s | -9.1% (-9.9 to -8.4) | 2,263 MiB | -0.4% (-0.6 to -0.1) | 0.45 ms | 0.46 ms |
| Worker on a thread of AgentServer, `paired=True` (T) | 157.5 s | -9.9% (-10.0 to -9.2) | 2,264 MiB | -0.3% (-0.6 to -0.3) | 0.46 ms | 0.47 ms |
| `koetaba serve` (S) | 195.3 s | +11.8% (+11.0 to +13.0) | 2,315 MiB | +1.8% (+1.7 to +2.6) | 1.04 ms | 1.12 ms |

All 20 runs were complete, and none of 30,075 utterances was missed or split. Paired
requests saved 36% of the requests and 3.1% of the CPU time, P against L, and less in
every round. The thread made no clear difference (T against P: -1.8 to +0.2%).
All of these savings are of the CPU time of a job that only listens. Speech
recognition, a language model and speech output add to both sides and make the share
smaller. [Data](results/linux-rooms-pairs.json).

The set was run twice. In [the first one](results/linux-rooms-pairs-incomplete.json)
one run of `koetaba serve` was incomplete, because LiveKit Server
[kept a caller who had left](#what-is-measured). Its 19 complete runs agree: medians
of -6.2% (L), -9.4% (P), -10.0% (T) and +11.5% (S).

## First results with a separate ONNX worker

One run of two minutes per cell, D and S with the decision rules of LiveKit's
bundled detector. Ten vCPUs of an Apple M2 Max run Linux arm64: eight for the
agents, two for LiveKit Server and the callers. Python 3.13.18, LiveKit Agents
1.9.7, LiveKit Server 1.14.1.

| Calls | Jobs | CPU time, bundled (D) | Shared (S) | Memory D | Memory S | Event p99 D | Event p99 S | Windows per batch |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 16 | 48 | 60.1 s | 66.6 s (+10.9%) | 1,227 MiB | 1,274 MiB (+3.8%) | 0.67 ms | 1.09 ms | 1.02 |
| 32 | 96 | 116.3 s | 132.0 s (+13.5%) | 1,705 MiB | 1,746 MiB (+2.4%) | 0.67 ms | 1.06 ms | 1.05 |
| 48 | 144 | 181.6 s | 204.2 s (+12.4%) | 2,185 MiB | 2,232 MiB (+2.2%) | 0.72 ms | 1.64 ms | 1.05 |

**On this host sharing did not pay off against the bundled detector.** With so
many CPUs the worker is rarely busy when a window arrives, so it scores almost
every window alone, and the socket comes on top. The bundled detector already
shares its model's memory between jobs. Both stayed far below the 20 ms limit,
and no utterance was missed. With 64 calls the program that plays the callers
fell more than 2 s behind real time on its two CPUs, and utterances were missed
with either detector. Those runs were incomplete, so 48 is the most that this
host could show, and not a limit of the detectors.

One run per cell shows no spread, and the host was in light use. [Every
minute](results/linux-rooms-first.json) of these runs is recorded. The
[replay](LINUX.md) compares more detectors.

## Six pairs on hosted machines

Three GitHub-hosted x86_64 machines ran the bundled detector, `koetaba serve`
and the [worker on AgentServer's event loop](EQUAL.md#use-the-shared-worker)
twice each, two minutes at a time. Two of the four vCPUs were for the agents.

| Calls | Detector | CPU time | Change in six pairs | Memory | Change | Event p99 | Highest |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 4 | LiveKit's bundled detector | 19.2 s | | 818 MiB | | 0.90 ms | 1.04 ms |
| 4 | Worker on AgentServer's loop | 18.1 s | -7.2% (-15.6 to -1.7) | 810 MiB | -0.9% (-2.1 to +0.1) | 0.76 ms | 0.83 ms |
| 4 | `koetaba serve` | 21.9 s | +14.8% (+8.1 to +18.0) | 869 MiB | +6.3% (+4.8 to +7.4) | 1.67 ms | 1.78 ms |
| 12 | LiveKit's bundled detector | 54.3 s | | 1,044 MiB | | 1.76 ms | 1.99 ms |
| 12 | Worker on AgentServer's loop | 50.6 s | -6.4% (-12.3 to -1.6) | 1,041 MiB | -0.2% (-0.7 to 0.0) | 1.57 ms | 1.68 ms |
| 12 | `koetaba serve` | 61.2 s | +14.5% (+12.4 to +22.4) | 1,100 MiB | +5.4% (+5.0 to +5.6) | 2.93 ms | 3.49 ms |

CPU time and memory are medians, and so are the changes within a pair. All 36
runs were complete, and none of 8,334 utterances was missed or split. In every
pair the worker on the loop needed less CPU time than the bundled detector, and
`koetaba serve` more. Use `koetaba serve` with LiveKit Agents for another reason
than cost, for example a model of your own. A crash of the model on the loop ends
AgentServer and with it every job. The [data](results/linux-rooms-hosted.json) has every minute.

The same comparison ran again on three later revisions. The last two have the Python
code of version 0.1.1. Each cell is the median change in CPU time of six pairs, with
the smallest and the largest.

| Calls | Detector | [First](results/linux-rooms-hosted.json) | [Second](results/linux-rooms-hosted-2.json) | [Third](https://github.com/ynishimura/koetaba/actions/runs/52732506887) | [Fourth](results/linux-rooms-hosted-3.json) |
| ---: | --- | ---: | ---: | ---: | ---: |
| 4 | Worker on AgentServer's loop | -7.2% (-15.6 to -1.7) | -3.1% (-11.0 to +6.7) | -10.6% (-19.2 to -5.0) | -6.9% (-9.9 to +15.8) |
| 4 | `koetaba serve` | +14.8% (+8.1 to +18.0) | +15.8% (+12.0 to +22.6) | +12.7% (+2.7 to +16.2) | +16.8% (+12.7 to +22.4) |
| 12 | Worker on AgentServer's loop | -6.4% (-12.3 to -1.6) | -5.8% (-11.9 to -0.6) | -10.7% (-14.3 to -4.7) | -7.4% (-13.0 to +14.0) |
| 12 | `koetaba serve` | +14.5% (+12.4 to +22.4) | +15.4% (+8.4 to +27.3) | +4.9% (-0.9 to +19.3) | +13.2% (+9.4 to +18.2) |

All 144 runs were complete and within the limit. The worker on the loop needed less
CPU time than the bundled detector in 44 of 48 pairs, and `koetaba serve` more in 47
of 48. The third comparison kept only its log.

## Lose the worker

The worker was killed after one minute. Every job had
[`fallback=True`](README.md#when-the-worker-fails). Half of the jobs after that
moment were in a call and lost their connection, and the others started without
a worker. Each load ran three times for two minutes.

| Calls | Host | Jobs that moved, of those in a call at that moment or later | Missed or split | Event p99 before | After | Memory of the jobs before | After |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 16 | Hosted x86_64, two vCPUs for the agents | 96 of 96 | 0 of 1,407 | 3.98 to 4.33 ms | 0.74 to 0.80 ms | 1,156 to 1,197 MiB | 1,157 to 1,199 MiB |
| 32 | M2 Max VM, eight vCPUs | 192 of 192 | 0 of 2,902 | 1.78 to 14.40 ms | 0.40 to 0.48 ms | 1,695 to 1,708 MiB | 1,701 to 1,710 MiB |

CPU time and memory of the worker itself are not in these runs. No event took
longer than 81 ms, and none after the first minute more than 16 ms. The first
minute includes the start of all jobs. The jobs needed about as much memory as
before. LiveKit Agents preloads its [local models](BUILTIN.md) on Linux in any case.
A kill does not show how long callers wait for a worker that hangs. That is the
`timeout` of the detector.

With 32 calls on the hosted machine the callers fell up to 0.7 s behind real
time, so those runs were incomplete. All jobs still moved. The
[data](results/linux-rooms-loss.json) includes them.

## What is measured

| Value | Definition |
| --- | --- |
| Event latency | From the audio frame that completes a 512-sample window in the job until the session gets the inference event. This includes the socket, the queue and the event loop of the job, and leaves out the network, the jitter buffer and the 32 ms that a window takes to fill. |
| CPU time | User and system time of AgentServer, its helpers and all jobs, also those that have ended, plus the shared worker. LiveKit Server and the callers are not included and have other CPUs. |
| Memory | Sum of PSS over the same processes every 10 seconds (every second with `--quick`). PSS counts a page that several processes share once. The highest sum is reported in KiB and whole MiB. |
| Windows per batch | From the counters of the worker. A job has at most one window waiting, so windows in one batch belong to different jobs. |
| Speech start | From the first loud sample at the caller until the session says that the user speaks. |

The limit was fixed before the first run: the p99 event latency is at most 20 ms
in total and in every minute.

A run is **incomplete**, and no evidence for any detector, if

- a call had no job, a job had no call, or a job failed,
- a job lost more than the two windows that may be on their way when a caller leaves,
- the sessions missed, split or invented more than one utterance in 1,000,
- a caller fell more than 0.5 s behind real time,
- a minute is missing or had fewer than 90% of the planned calls,
- the active detector was another one than planned, or
- the worker refused or failed a window, or a process stayed behind.

"Had no job" can also mean that the job never wrote its report. LiveKit Server
1.14.1 sometimes keeps a caller who has left for about 20 seconds and then reports
`CONNECTION_TIMEOUT`. LiveKit Agents does not close a session for that reason, and
the job is cancelled when its room closes. Killed callers have the same effect with
D and S. A loop of callers that joined and left without any agent met it once in
2,601 calls, so the detector has no part in it.

A complete run can still be slow or use more CPU time. Its values are reported
as they are. One host says nothing about a fleet. The jobs only listen: they
have no speech recognition, language model or speech output.

## Run it

You need Linux with at least two CPUs more than `--cpus`, an environment with
[both wheels](LINUX.md#reproduce), `psutil` and a
[`livekit-server`](../livekit-go/LOOPBACK.md) binary. Audio is synthetic, and
nothing leaves the host.

```sh
export OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1
"$py" examples/livekit-agents/linux_rooms.py --server "$(command -v livekit-server)" \
  --arms D S --calls 8 16 32 --rounds 2 --seconds 120 --output "$work/rooms.json"
```

| Detector | |
| --- | --- |
| `D` | The detector that LiveKit Agents bundles |
| `S` | `koetaba serve` with the decision rules of the bundled detector |
| `L` | The bundled model in [one worker on AgentServer's event loop](EQUAL.md#use-the-shared-worker) |
| `P` | Like L, sending two ready windows together |
| `T` | Like P, with a dedicated selector thread in the parent |
| `M` | Like T, splitting calls by slot across [worker threads](#compare-one-and-two-worker-threads) |
| `I` | Koetaba using the bundled model [on the job loop](README.md#reuse-the-bundled-model) |
| `A` | `livekit-plugins-silero`, loaded before a call arrives |
| `B` | Koetaba with a pool of its own in every job |
| `C` | `koetaba serve` with the rules of `livekit-plugins-silero` |
| `F` | `S` with `fallback=True` and a worker that is killed halfway |

Every other round runs them in the opposite order. The command writes the file
after every run and returns 1 if one was incomplete.

To compare the detectors within each round, pass one or more reports to
`--summarize`. It leaves out a pair if either run was incomplete.
Summarize short runs and turnover separately. For each call count, the
driver checks that timing, CPU budget, job settings and placement for
each detector agree across files. Memory changes use KiB before rounding.
Changes in CPU, PSS and event p99 are the median and range of the
percentage changes against the first detector in each complete pair.
The last columns show the largest run p99 and the total number of
individual events over 20 ms across those runs.

The [paired comparisons workflow](../../.github/workflows/performance.yml) does this
for `D`, `S` and `L` on three GitHub-hosted machines with four vCPUs. Start it with
`gh workflow run performance.yml`. The machines have other tenants, so read the
paired changes there and not the latency. A fourth machine runs `F`.

For the sustained trial, pass one load, `--rounds 1` and `--seconds 3600`.
