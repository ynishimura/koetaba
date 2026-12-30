# One Silero process for LiveKit Agents jobs

Keep LiveKit's room processes and move their VAD predictions into
one extra process. This Linux option uses the model in
`livekit-local-inference`, already installed with Agents. It needs
neither an ONNX Runtime wheel nor the explicit Silero plugin.

For [1–16 jobs](SMALL.md), you can also put the worker on one
thread in the AgentServer parent. The measurements on this page
use the original separate process and predate lazy native imports.

Every job uses `KoetabaVAD.shared` and has a separate Unix socket.
The worker holds one native model singleton with independent recurrent
state per connection. It runs one prediction at a time. Jobs can keep
handling other work while inference runs. The
[ONNX worker](README.md#share-a-worker-across-jobs) remains the option
for batching or serving other applications on the host.

## Results at 64 jobs

The table shows median savings against bundled Silero in four short
pairs per row. Both arms use the settings in the first column. The
last column counts pairs in which both CPU time and PSS fell. Every
pair in these three series passed the 20 ms p99 checks.

| Job settings | CPU saved | Peak PSS saved | Median event p99, bundled to shared | Both lower |
| --- | ---: | ---: | ---: | ---: |
| asyncio, normal preload | 8.7% | 1.54% (27.1 MiB) | 3.73 to 5.19 ms | 3/4 |
| uvloop, normal preload | 16.2% | 1.40% (24.7 MiB) | 2.73 to 2.22 ms | 4/4 |
| uvloop, preload disabled | 17.6% | 8.86% (130.1 MiB) | 8.50 to 5.77 ms | 4/4 |

With normal preload, most model memory is already shared. Keep the
expected memory improvement modest. With asyncio, one shared run cost
41.9% more CPU, and the median event tail increased. With uvloop and
normal preload, CPU savings ranged from 7.3% to 27.9%. The comparison
within each row cannot establish a benefit from switching event loops.

The 12 pairs delivered identical probabilities, decisions, transition
positions, duration fields and event audio over 199,680 measured windows
per side. Each round replays the same synthetic utterance with a
different start offset per job.

The extra process has a fixed cost. In one short pair per job count
with uvloop and normal preload, peak PSS increased at 1, 2, 4, 8 and
16 jobs. CPU time also rose at 16. At 32, CPU time fell 9.2% and
peak PSS fell 0.70% (8.2 MiB), while event p99 rose from 3.51 to
6.89 ms. More repeats are needed to locate a break-even point.

### Longer runs at 64 jobs

With uvloop and normal preload, three 62.4 s pairs passed the same
checks. CPU time fell in all three. Peak PSS fell in two and rose
by 3.4 MiB in the reverse-order pair. Across the three pairs, median
savings were **12.9% CPU time and 0.35% peak PSS (6.5 MiB)**. Event
p99 increased in two pairs, even though the median of the three
p99s fell from 14.69 to 11.38 ms.

In the first 62.4 s pair with uvloop and normal preload, CPU time
fell from 50.42 to 49.99 s (0.85%) and peak PSS fell by 6.5 MiB
(0.35%). The jobs themselves used 41.87 CPU seconds. The worker
used another 8.12, leaving only 0.43 s of savings. Event p99 went
from 2.33 to 2.44 ms. These differences are small compared with the
spread of the short runs. In the two repeats, bundled CPU time
more than doubled relative to the first run. The large variation
on this shared host makes the size of the saving uncertain.

## Install and run

Use Linux, Python 3.13 and LiveKit Agents 1.9.7. Build and install
[both wheels from this checkout](README.md#build-the-wheels).
Use the normal Linux forkserver. Keep the application's current
event loop. The optional uvloop preload used in some tests applies
to both sides of those comparisons.

Create an owner-only directory with `mkdir -m 700 -p "$HOME/.koetaba"`.
Use a unique socket per AgentServer parent. The following example
shows the lifecycle for a program that runs its own AgentServer.
Keep the application's other session settings and agent logic.

```python
import asyncio
from pathlib import Path

from livekit.agents import Agent, AgentServer, AgentSession
from livekit.plugins.koetaba.worker import SharedSileroWorker

path = Path.home() / ".koetaba" / "agents.sock"
model = SharedSileroWorker(path)
server = AgentServer(preload_modules=["livekit.plugins.koetaba.vad", "koetaba.shared"])


async def accept(request):
    await model.start()
    await request.accept()


@server.rtc_session(on_request=accept)
async def listen(ctx):
    from livekit.plugins.koetaba import KoetabaVAD

    await ctx.connect()

    def failed(exc):
        session.shutdown(drain=False)

    session = AgentSession(
        vad=KoetabaVAD.shared(path, policy="builtin", on_error=failed)
    )
    await session.start(agent=Agent(instructions="Listen."), room=ctx.room)


async def main():
    try:
        await server.run()
    finally:
        await server.aclose()
        await model.aclose()


if __name__ == "__main__":
    asyncio.run(main())
```

Call `start()` from the parent's request handler before accepting a
job. This gives AgentServer time to prepare its forkserver. The first
request waits for the listener. Concurrent starts share one PID.
Starting the worker inside the room entrypoint would create competing
owners. The worker initializes the SDK model before reporting readiness
and creates a fresh history for each connection. Drain jobs before
closing the worker.

Keep the detector import inside the room entrypoint. The forkserver
preloads the adapter and socket client for the job processes. The parent
only needs the worker and the wire protocol when hosting predictions.
For the [one-call replay](SHORT.md), replace `SharedSileroWorker` with
`LoopSileroWorker` in the import and constructor. Each prediction then
occupies the parent event loop until the SDK returns.

To reproduce the uvloop variant with Agents 1.9.7 on Python 3.13,
install `uvloop==0.24.0`, put [preload_uvloop.py](preload_uvloop.py)
on the import path and use
`preload_modules=["livekit.plugins.koetaba.vad", "koetaba.shared", "preload_uvloop"]`
in AgentServer.
For the bundled control use `preload_modules=["preload_uvloop"]`
and omit the worker and the session's `vad` argument. The helper
changes the event loop policy for every job in that forkserver.

## Send two ready windows together

For the bundled policy, add `paired=True` in the job to reduce socket
round trips. Install both wheels from the same checkout. The worker
can also serve existing single-window clients on the same socket.

```python
detector = KoetabaVAD.shared(path, policy="builtin", paired=True, on_error=failed)
```

In [four rounds with 48 rooms](ROOMS.md#five-setups-with-48-calls) this used 3.1%
less CPU time than single requests, and 9.1% less than LiveKit's bundled detector.

Use `SharedSileroWorker(path, in_process=True)` in the parent to put the
selector and model on one thread. The default child process gives fault
isolation. With `LoopSileroWorker`, two consecutive predictions can occupy
the parent loop before it handles another room.

On 16 kHz mono input, the adapter sends two complete windows in one
request when the same packet finishes both. It never waits for more
audio to make a pair. Sixteen 50 ms packets give 25 windows in 16
requests. A flush discards the partial tail as before. The worker runs
the model twice, in order, and the job emits a separate event for each
window after both scores arrive. For metrics each event gets half of
the combined inference duration. The [room trial](ROOMS.md) measures
actual arrival times independently.

After draining jobs and before `aclose()`, call `model.stats()` in the
parent. This synchronous call waits for the worker to answer. Keep it
outside the audio path. The worker's `succeeded` counter counts windows.
Subtract `paired` to get the number of successful requests.
If a paired prediction fails,
the client discards the entire reply and the stream closes. An older
worker rejects the [version 2 handshake](../../docs/shared-worker.md#two-ready-windows-on-a-livekit-sdk-worker).
Leave pairing off for the ONNX worker.

With [fallback enabled](README.md), a failed pair moves the call to
the job's bundled model. The job restores up to 31 previous windows,
scores both unpublished windows locally in order and stays local for
the rest of the call.

## Keep the selector on one Linux CPU

By default the scheduler can move the worker between CPUs. To measure
the cost of migration, pass a logical CPU number from the parent's
allowed set when constructing the worker.

```python
import os

cpu = min(os.sched_getaffinity(0))
model = SharedSileroWorker(path, in_process=True, cpu=cpu)
```

This example uses the first allowed CPU. The worker sets affinity on
its own thread before opening the socket. With the default separate
process, the same option pins that process. The parent loop and job
processes keep their masks. The CPU is still available to other tasks,
so a busy job there can delay every stream. Check the
[room trial](ROOMS.md#worker-placement) before choosing a CPU. An ID
outside the parent's mask fails at startup. Omit `cpu` to leave
placement to Linux or to run on platforms without CPU affinity.

## Split the calls across threads

If other rooms are queuing behind one prediction, split calls across
listeners in the same parent. They share the SDK's process-wide model.
Each connection keeps its own state and stays on one listener until it
closes. More threads can increase CPU under sustained load. Compare
[paced rooms and unpaced packets](ROOMS.md#short-feedback-loop) on
the target host before choosing a count.

In the [application above](#install-and-run), replace the single model
and request handler with the following. The example assumes four
available Linux CPUs and a dispatcher that sends a numeric call slot
as the job metadata. Use the same base path and count in each job.

```python
import os

count = 4

def socket_for(slot):
    return path.with_name(f"{path.name}.{slot % count}")

cpus = sorted(os.sched_getaffinity(0))
workers = [
    SharedSileroWorker(socket_for(i), in_process=True, cpu=cpus[i])
    for i in range(count)
]

async def accept(request):
    for worker in workers:
        await worker.start()
    await request.accept()
```

In the room entrypoint replace the detector with

```python
detector = KoetabaVAD.shared(
    socket_for(int(ctx.job.metadata)), policy="builtin", paired=True, on_error=failed
)
session = AgentSession(vad=detector)
```

In the parent's `finally` block, after closing the server, replace
`await model.aclose()` with `await asyncio.gather(*(w.aclose() for w in workers))`.
Use a new connection for a replacement job even when it keeps its slot.

The example pins the listeners only. In the
[eight-room comparison](ROOMS.md#four-and-eight-threads-in-eight-rooms)
we also pinned each VAD-only job to one CPU, including all its existing
threads. For eight listeners we set `count = 8` and assigned job slot
`i` to `cpus[i]`, the same CPU as its listener. See `bind_job` in
[linux_rooms.py](linux_rooms.py). A job doing other work may need more
CPU time. Check its latency before adopting this placement.

## Limits and recovery

- Each listener accepts 64 concurrent streams on one trusted host. Each
  connection permits one outstanding request with one or two windows.
  Read the [trust boundary](../../docs/shared-worker.md#who-can-connect).
- The client sends header and PCM together, keeps a single reader
  registered and handles fragmented replies. The worker reads into
  a per-call buffer and passes a view to the SDK. A single selector
  watches all connections. No client can block the worker waiting
  for a partial packet or for space to write a reply.
- Allow up to five seconds for handshake and incomplete packets.
  The idle limit is 300 seconds, including mute. The worker checks
  idle connections roughly once per second. A slow prediction can
  hold up other clients. Watch response latency and worker health.
- An interrupted call fails through `on_error`. The next request
  replaces a dead worker. A stalled but live process needs operator
  intervention. Never resubmit an uncertain window. For rollback,
  omit `vad` on new sessions and let the old sessions drain.
- Keep normal SDK preload if any job uses the local end-of-turn
  model. For VAD-only deployments test
  [the preload setting](BUILTIN.md#when-to-use-it) on both sides.

## Measurement

D uses `AgentSession` with `vad` omitted. F points its VAD to the
shared SDK worker. All jobs have the same audio, manual turn handling,
event loop, SDK preload and CPU set within each pair. F runs the
same worker entrypoint as the application in a separate child of
the jobs' forkserver. Both sides have vCPUs 0–7, including the F
worker. The controller uses 8–9. With 64 jobs the sampler accounts
for 66 processes in D and 67 in F. F's CPU total includes the worker
column. The worker CPU column is measured over the same interval.

Each job receives 10 ms mono PCM16 packets at 16 kHz. After 1.28 s
of silence, the short runs play two periods of a staggered synthetic
track for 8.32 s. At 64 jobs that is 16,640 measured windows per arm
per round. Worker counters also include the warm-up, totaling 19,200.
Each longer pair plays 15 periods for 62.4 s, with 124,800 measured
windows and 127,360 worker predictions including warm-up.
`model_cpu_ns` covers the native calls including warm-up, so it
cannot be subtracted from measured worker CPU time.

The detailed tables show **CPU seconds / peak sum of PSS in MiB / event p99
in ms**. The order reverses on alternate rounds. A pair needs both
event and publisher p99 at or below 20 ms on both sides, exact
score and event audio agreement, matching flags, transition positions
and durations rounded to six decimals. The harness rejects missing
jobs, worker errors and incomplete counts. It also checks that CPU
time covers all jobs plus the worker and that peak PSS matches the
largest sample on each side. Savings are the median
of the qualifying pairwise reductions. Negative savings mean a
regression. See the [measurement boundary](LINUX.md#measurement-boundary).

The shared Apple M2 Max host ran a 10-vCPU Linux arm64 VM with
Python 3.13.18, Agents 1.9.7 and livekit-local-inference 0.3.2.
Other workloads can affect host scheduling. Startup, WebRTC traffic
and other AI services are outside the timing interval. This measures
agreement on synthetic speech. It cannot establish human speech
accuracy, long-term capacity or production cost savings.

Across all 21 pairs, each side processed 590,460 measured windows.
All met the latency limits and matched on probability, speech flags,
transition positions, durations and event audio. The tables include
all pairs, including regressions. D runs first in DF, F first in FD.

### [asyncio, normal preload](results/linux-shared-sdk-default.json)

| Jobs | Order | Bundled | Shared | Worker CPU s | CPU saved | PSS saved | Gate |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | --- |
| 64 | DF | 9.59 / 1759.6 / 3.62 | 13.61 / 1733.6 / 4.96 | 1.92 | -41.9% | 1.48% | Pass |
| 64 | FD | 14.79 / 1754.1 / 5.79 | 13.37 / 1740.6 / 8.45 | 1.97 | 9.6% | 0.77% | Pass |
| 64 | DF | 11.69 / 1760.6 / 3.84 | 9.13 / 1726.0 / 5.12 | 1.30 | 21.9% | 1.97% | Pass |
| 64 | FD | 10.88 / 1757.6 / 3.56 | 10.04 / 1729.4 / 5.27 | 1.38 | 7.7% | 1.60% | Pass |

### [uvloop, normal preload](results/linux-shared-sdk-uv.json)

| Jobs | Order | Bundled | Shared | Worker CPU s | CPU saved | PSS saved | Gate |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | --- |
| 64 | DF | 6.70 / 1762.6 / 5.48 | 4.83 / 1740.3 / 2.05 | 0.88 | 27.9% | 1.26% | Pass |
| 64 | FD | 5.49 / 1763.4 / 2.03 | 5.00 / 1739.1 / 2.34 | 0.88 | 8.9% | 1.38% | Pass |
| 64 | DF | 6.15 / 1765.4 / 2.08 | 5.70 / 1737.8 / 2.67 | 1.02 | 7.3% | 1.56% | Pass |
| 64 | FD | 7.77 / 1760.5 / 3.38 | 5.95 / 1735.4 / 2.09 | 1.07 | 23.4% | 1.43% | Pass |

### [uvloop, preload disabled on both sides](results/linux-shared-sdk-off.json)

| Jobs | Order | Bundled | Shared | Worker CPU s | CPU saved | PSS saved | Gate |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | --- |
| 64 | DF | 10.30 / 1470.7 / 2.36 | 8.26 / 1349.2 / 6.99 | 1.43 | 19.8% | 8.26% | Pass |
| 64 | FD | 13.29 / 1468.6 / 17.44 | 11.25 / 1340.9 / 7.22 | 1.97 | 15.3% | 8.70% | Pass |
| 64 | DF | 14.41 / 1469.3 / 14.64 | 8.32 / 1332.1 / 4.54 | 1.41 | 42.3% | 9.34% | Pass |
| 64 | FD | 7.51 / 1468.9 / 2.23 | 6.49 / 1336.5 / 2.35 | 1.17 | 13.6% | 9.02% | Pass |

### [1–32 jobs with uvloop and normal preload](results/linux-shared-sdk-counts.json)

| Jobs | Order | Bundled | Shared | Worker CPU s | CPU saved | PSS saved | Gate |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | --- |
| 1 | DF | 0.48 / 572.7 / 10.75 | 0.47 / 581.3 / 6.59 | 0.13 | 2.1% | -1.49% | Pass |
| 2 | DF | 1.02 / 592.3 / 7.11 | 0.90 / 600.2 / 6.39 | 0.23 | 11.8% | -1.35% | Pass |
| 4 | DF | 1.50 / 630.9 / 7.61 | 1.42 / 637.3 / 6.74 | 0.38 | 5.3% | -1.02% | Pass |
| 8 | DF | 2.76 / 707.3 / 9.77 | 2.63 / 711.2 / 8.57 | 0.59 | 4.7% | -0.55% | Pass |
| 16 | DF | 3.98 / 859.9 / 8.16 | 4.55 / 860.1 / 8.22 | 1.04 | -14.3% | -0.02% | Pass |
| 32 | DF | 4.98 / 1160.2 / 3.51 | 4.52 / 1152.0 / 6.89 | 0.96 | 9.2% | 0.70% | Pass |

### [62.4 seconds with uvloop and normal preload](results/linux-shared-sdk-minute.json)

| Jobs | Order | Bundled | Shared | Worker CPU s | CPU saved | PSS saved | Gate |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | --- |
| 64 | DF | 50.42 / 1860.1 / 2.33 | 49.99 / 1853.5 / 2.44 | 8.12 | 0.9% | 0.35% | Pass |

### [62.4 seconds, both orders with uvloop and normal preload](results/linux-shared-sdk-repeat.json)

| Jobs | Order | Bundled | Shared | Worker CPU s | CPU saved | PSS saved | Gate |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | --- |
| 64 | DF | 110.00 / 1869.4 / 14.80 | 95.84 / 1856.6 / 16.25 | 15.46 | 12.9% | 0.68% | Pass |
| 64 | FD | 115.86 / 1862.2 / 14.69 | 61.05 / 1865.6 / 11.38 | 9.70 | 47.3% | -0.18% | Pass |

## Reproduce

Prepare the [Linux replay](LINUX.md#reproduce) with its fixtures and
variables `py`, `series` and `work`. The comparison environment includes
the official plugin so the older arms can record model provenance.
F only calls the SDK model. Keep raw outputs local.

```sh
unset LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE
results="$work/shared-sdk"
mkdir -p "$results"
run_sdk_pair() {
  name=$1
  shift
  "$py" "$series" "$results/$name" --shared-sdk --data "$work" --loops 2 "$@"
  "$py" "$series" "$results/$name" --summarize > "$results/$name.json"
}
run_sdk_pair uv --calls 64 --rounds 4 --job-uvloop
run_sdk_pair default --calls 64 --rounds 4
LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE=0 run_sdk_pair off \
  --calls 64 --rounds 4 --job-uvloop
run_sdk_pair counts --calls 1 2 4 8 16 32 --rounds 1 --job-uvloop
for name in minute repeat; do
  rounds=1
  if [ "$name" = repeat ]; then rounds=2; fi
  "$py" "$series" "$results/$name" --shared-sdk --data "$work" \
    --calls 64 --rounds "$rounds" --loops 15 --job-uvloop
  "$py" "$series" "$results/$name" --summarize > "$results/$name.json"
done
```

Check the wire protocol and individual streams separately. On the
local Linux LiveKit server both asyncio and uvloop passed the room
test. Two independent job PIDs used the same worker. Speech in one
room left the other silent. After a SIGKILL, a third room detected
speech with a new worker PID. These checks use WebRTC and run
separately from the timed replay.

```sh
"$py" examples/livekit-agents/check_sdk_worker.py
PYTHONPATH="$PWD/examples/livekit-go" "$py" examples/livekit-agents/check_worker.py \
  "$(command -v livekit-server)" "$work/48000.raw" --shared-sdk
PYTHONPATH="$PWD/examples/livekit-go" "$py" examples/livekit-agents/check_worker.py \
  "$(command -v livekit-server)" "$work/48000.raw" --shared-sdk --job-uvloop
```
