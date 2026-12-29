# Sharing Silero from the first LiveKit job

`LoopSileroWorker` runs on the AgentServer event loop. It serves
one or more isolated jobs without creating another thread or process.
The first job uses exactly the same socket and model as later jobs.
For this option the main trade-off is time on the parent event loop.

These trials predate connection reuse across segment boundaries and
the change to per-stream timers. The [newer comparison](EQUAL.md)
keeps heap settings identical and tests both continuous and segmented input.

## One job

With model preload disabled in both arms and **only Koetaba** returning
unused heap pages to Linux via glibc, both 24.96 s pairs saved
CPU time and peak PSS. The savings were 17.8% and 426 KiB in the first
pair, 4.4% and 220 KiB in the reverse order. Median event p99 went from
7.40 to 6.86 ms. All 1,560 measured probabilities matched and the shared
worker processed 1,640 windows including warm-up.

This is a small memory difference on a roughly 260 MiB process tree.
Across four shorter 8.32 s pairs with the same setup, PSS fell by
50–563 KiB but CPU time fell only in the two bundled-first pairs.
Median paired savings were 0.8% CPU time and 273 KiB. Treat the size
and direction of the CPU change as uncertain.

### What happens with matched heap settings?

- Repeating the 24.96 s comparison without trimming either heap
  raised median CPU time by 7.4% and peak PSS by 0.48 MiB. CPU time
  rose in one pair and fell in the other. Both pairs used more memory
  with Koetaba. The one-job saving above depends on the deployment
  settings. There is no consistent saving from sharing alone.
- Without heap trimming, the two short uvloop pairs split on memory,
  with a median **increase** of 29 KiB. Neither saved both.
- Returning idle pages in **both** arms increased Koetaba's peak PSS
  by 265 and 510 KiB relative to the control. The first pair also
  missed the latency gate with 31.87 ms event p99 on Koetaba.
- With normal SDK model preload on both sides and only Koetaba
  returning pages, PSS rose by a median of 1.22 MiB. The SDK already
  warms a model in the forkserver. The parent loads another copy.
- With asyncio jobs, preload disabled and no heap trimming, CPU fell
  in both orders but PSS rose by 59 and 33 KiB. Median event p99 rose
  from 8.36 to 10.09 ms.

## Multiple jobs

In a separate 4.16 s check with VAD-only preload settings and heap
trimming in Koetaba, every pair saved memory. At 2 and 4 jobs no pair
saved both CPU and PSS. At 8 and 16 jobs one of the two pairs saved
both at each size. These checks verify real sharing with staggered
input. They are too short to identify a switching threshold.

| Jobs | Median CPU time saved | Median peak PSS saved | Median event p99, D to H |
| ---: | ---: | ---: | ---: |
| 2 | -10.7% | 2.72 MiB | 8.03 to 8.50 ms |
| 4 | -7.3% | 8.24 MiB | 8.57 to 9.21 ms |
| 8 | -3.6% | 19.75 MiB | 7.33 to 7.75 ms |
| 16 | 4.7% | 41.54 MiB | 7.28 to 8.82 ms |

## Use the parent loop

Build [both wheels](README.md#build-the-wheels). In the
[AgentServer example](SHARED_SDK.md#install-and-run), keep the private
socket directory, room entrypoint and shutdown sequence. Change the
parent's worker and request handler as follows.

```python
from livekit.plugins.koetaba import release_idle_pages
from livekit.plugins.koetaba.worker import LoopSileroWorker

model = LoopSileroWorker(path)
warmed = False


async def accept(request):
    global warmed
    await model.start()
    if not warmed:
        release_idle_pages()
        warmed = True
    await request.accept()
```

In the room entrypoint call `release_idle_pages()` once before
`await ctx.connect()`. Keep the session's detector set to
`KoetabaVAD.shared(path, policy="builtin", on_error=failed)`.
The first 512-sample window opens the socket. Every complete window
goes to the parent. The worker keeps a separate SDK Silero history per
connection and runs one prediction at a time. It accepts up to 64
streams, which is a connection limit, not a real-time capacity rating.

- For the VAD-only configuration set
  `LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE=0` before starting the server.
  This also disables eager loading of the SDK end-of-turn model.
  See the [job loop setup](SHARED_SDK.md#install-and-run) for uvloop.
- The two calls to `release_idle_pages()` are optional. The helper
  requests a process-wide `malloc_trim(0)` where available. It can
  delay startup and subsequent allocations may fault pages back in.
  Omit both calls if the application manages its own heap. Koetaba
  never calls the helper on the audio path.
- `start()` initializes the model on first use. A native prediction
  occupies the parent loop while it runs. Check dispatch and signalling
  under your load. Use a [thread](SMALL.md) to keep work off this loop
  or a [separate process](SHARED_SDK.md) to isolate native crashes.
- Drain rooms before `await model.aclose()`. Restarting the listener
  permits new sessions. Interrupted streams fail and must not replay an
  uncertain window. Roll back by omitting `vad` in new sessions.
- Shared streams with the builtin policy collect inference counts and
  durations when creating each event. They still emit LiveKit metrics
  every 32 predictions. This removes a second consumer task and event
  queue from each job. Metrics callbacks should return promptly.

## How to read the trials

D uses the VAD resolved by `AgentSession` without a `vad` argument.
H uses `LoopSileroWorker`. Each arm has N isolated job processes, one
AgentServer host, a forkserver and a resource tracker. The replay
controller starts the jobs and host separately. The host runs an
unconnected AgentServer with a live event loop. CPU seconds include
user and system time for all N + 3 processes. The host column is
already included. Memory is the maximum sampled sum of their PSS,
which apportions shared pages. Startup and network costs are excluded.

The Linux arm64 VM uses Python 3.13.18, LiveKit Agents 1.9.7 and
livekit-local-inference 0.3.2. Jobs and host use CPUs 0–7, the controller
8–9. The Apple M2 Max host also runs other workloads. Job loops use
uvloop 0.24.0 except in the asyncio check. Both arms within a pair have
the same job loop, input, CPU mask, model preload and manual turn
handling. The `trim` field describes the pair's heap policy. `worker`
applies to H only, `both` to both arms and `off` to neither.

After 40 warm-up windows per job, each 4.16 s period contains 416
10 ms packets of synthetic 16 kHz mono speech and silence with different
offsets across jobs. H must report all predictions including warm-up,
all active streams and zero errors. Both sides must deliver 130 measured
windows per period per job, with identical scores, speaking flags,
transition positions, durations to six decimals and event audio. Both
publisher and event p99 must stay within 20 ms. See the
[timing boundary](LINUX.md#measurement-boundary).

All 24 pairs matched on 14,040 measured windows per arm. The worker
handled 17,080 windows including warm-up. Of these, 6,880 came from
the 16 one-job pairs. One pair exceeded the event latency limit.
All pairs remain visible, including the excluded one.

The tables show **total CPU seconds / peak PSS in MiB / event p99 in ms**.
DH runs bundled first. HD runs Koetaba first. Positive savings favor
Koetaba. Medians use eligible paired differences. The JSON links include
source fingerprints, counters and both latency distributions. CPU
counters advance in 10 ms steps per process. Small deltas can reflect
rounding, allocator state and host activity. The workload cannot measure
accuracy on labeled human calls, long-term capacity or cloud bills.

The common harness also records the optional ONNX file's digest in
`environment.model`. Both D and H run the native model supplied by
`livekit-local-inference`. They do not use that ONNX file.

### [VAD only, release pages in Koetaba](results/linux-first-worker.json)

| Jobs | Order | Bundled | Koetaba | Host CPU s in Koetaba | CPU saved | PSS saved | Gate |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | --- |
| 1 | DH | 0.49 / 259.20 / 7.05 | 0.39 / 259.00 / 6.91 | 0.10 | 20.4% | 0.08% | Pass |
| 1 | HD | 0.46 / 259.33 / 8.55 | 0.52 / 258.78 / 6.91 | 0.14 | -13.0% | 0.21% | Pass |
| 1 | DH | 0.44 / 259.33 / 6.60 | 0.40 / 259.00 / 6.32 | 0.11 | 9.1% | 0.13% | Pass |
| 1 | HD | 0.40 / 259.16 / 6.76 | 0.43 / 259.11 / 6.44 | 0.12 | -7.5% | 0.02% | Pass |

### [VAD only, release pages in both](results/linux-first-both.json)

| Jobs | Order | Bundled | Koetaba | Host CPU s in Koetaba | CPU saved | PSS saved | Gate |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | --- |
| 1 | DH | 0.43 / 258.28 / 6.73 | 0.39 / 258.53 / 31.87 | 0.10 | 9.3% | -0.10% | Excluded |
| 1 | HD | 0.54 / 258.36 / 6.99 | 0.41 / 258.86 / 6.82 | 0.10 | 24.1% | -0.19% | Pass |

### [VAD only, no heap trimming](results/linux-first-off.json)

| Jobs | Order | Bundled | Koetaba | Host CPU s in Koetaba | CPU saved | PSS saved | Gate |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | --- |
| 1 | DH | 0.53 / 259.26 / 6.42 | 0.43 / 259.37 / 15.01 | 0.11 | 18.9% | -0.04% | Pass |
| 1 | HD | 0.48 / 259.34 / 6.91 | 0.55 / 259.28 / 7.23 | 0.14 | -14.6% | 0.02% | Pass |

### [Normal SDK preload, release pages in Koetaba](results/linux-first-normal.json)

| Jobs | Order | Bundled | Koetaba | Host CPU s in Koetaba | CPU saved | PSS saved | Gate |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | --- |
| 1 | DH | 0.43 / 659.27 / 6.56 | 0.43 / 660.54 / 6.53 | 0.11 | 0.0% | -0.19% | Pass |
| 1 | HD | 0.53 / 659.31 / 6.98 | 0.46 / 660.48 / 6.45 | 0.11 | 13.2% | -0.18% | Pass |

### [Longer one-job replay, release pages in Koetaba](results/linux-first-long.json)

| Jobs | Order | Bundled | Koetaba | Host CPU s in Koetaba | CPU saved | PSS saved | Gate |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | --- |
| 1 | DH | 1.63 / 259.79 / 7.40 | 1.34 / 259.37 / 7.08 | 0.31 | 17.8% | 0.16% | Pass |
| 1 | HD | 1.35 / 259.57 / 7.41 | 1.29 / 259.36 / 6.64 | 0.32 | 4.4% | 0.08% | Pass |

### [Longer one-job replay, no heap trimming](results/linux-first-continuous.json)

| Jobs | Order | Bundled | Koetaba | Host CPU s in Koetaba | CPU saved | PSS saved | Gate |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | --- |
| 1 | DH | 1.18 / 259.70 / 6.35 | 1.37 / 260.26 / 6.87 | 0.37 | -16.1% | -0.22% | Pass |
| 1 | HD | 1.61 / 259.78 / 8.30 | 1.59 / 260.17 / 7.62 | 0.45 | 1.2% | -0.15% | Pass |

### [Concurrent jobs](results/linux-first-many.json)

| Jobs | Order | Bundled | Koetaba | Host CPU s in Koetaba | CPU saved | PSS saved | Gate |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | --- |
| 2 | DH | 0.46 / 279.59 / 7.13 | 0.52 / 276.62 / 8.68 | 0.13 | -13.0% | 1.06% | Pass |
| 2 | HD | 0.48 / 279.02 / 8.93 | 0.52 / 276.54 / 8.32 | 0.14 | -8.3% | 0.89% | Pass |
| 4 | DH | 0.87 / 320.81 / 9.95 | 0.87 / 312.47 / 11.48 | 0.22 | 0.0% | 2.60% | Pass |
| 4 | HD | 0.82 / 320.69 / 7.20 | 0.94 / 312.54 / 6.93 | 0.26 | -14.6% | 2.54% | Pass |
| 8 | DH | 1.31 / 404.15 / 6.55 | 1.25 / 384.76 / 8.66 | 0.33 | 4.6% | 4.80% | Pass |
| 8 | HD | 1.44 / 403.63 / 8.11 | 1.61 / 383.51 / 6.85 | 0.43 | -11.8% | 4.98% | Pass |
| 16 | DH | 2.60 / 568.48 / 8.22 | 2.83 / 526.45 / 7.61 | 0.71 | -8.8% | 7.39% | Pass |
| 16 | HD | 3.08 / 568.44 / 6.35 | 2.52 / 527.40 / 10.03 | 0.64 | 18.2% | 7.22% | Pass |

### [Asyncio job loops](results/linux-first-default.json)

| Jobs | Order | Bundled | Koetaba | Host CPU s in Koetaba | CPU saved | PSS saved | Gate |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | --- |
| 1 | DH | 0.51 / 257.10 / 8.23 | 0.50 / 257.16 / 9.02 | 0.12 | 2.0% | -0.02% | Pass |
| 1 | HD | 0.52 / 257.17 / 8.49 | 0.46 / 257.20 / 11.15 | 0.13 | 11.5% | -0.01% | Pass |

## Reproduce

Use the [Linux environment and fixtures](LINUX.md#reproduce) with
the current wheels. Keep the same job CPU budget for the two arms
and create a new output directory for every series.

```sh
unset LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE
loop_trials() {
  out="$work/first-$1"
  shift
  "$py" "$series" "$out" --data "$work" --loop-sdk "$@"
  "$py" "$series" "$out" --summarize > "$out.json"
}
loop_trials normal --job-uvloop --trim worker --loops 2 --calls 1 --rounds 2
export LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE=0
loop_trials worker --job-uvloop --trim worker --loops 2 --calls 1 --rounds 4
loop_trials both --job-uvloop --trim both --loops 2 --calls 1 --rounds 2
loop_trials off --job-uvloop --loops 2 --calls 1 --rounds 2
loop_trials long --job-uvloop --trim worker --loops 6 --calls 1 --rounds 2
loop_trials many --job-uvloop --trim worker --loops 1 --calls 2 4 8 16 --rounds 2
loop_trials default --loops 2 --calls 1 --rounds 2
loop_trials continuous --job-uvloop --loops 6 --calls 1 --rounds 2
unset LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE
```

The separate room checks passed on a local Linux LiveKit server with
asyncio and normal preload, and with uvloop and preload disabled.
Two rooms used distinct job PIDs and shared one listener in the parent.
The quiet room did not react to the other room's speech. A third room
detected speech after the listener was closed and restarted. This
exercises listener replacement while AgentServer stays alive. A crash
of the entire parent requires independent supervision.

The socket checks also cover 64 concurrent histories, refusal of a 65th
stream, a stalled handshake, independent reference scores, metric
delivery across a flush and invalidation of the old stream after restart.

```sh
"$py" examples/livekit-agents/check_sdk_worker.py
PYTHONPATH="$PWD/examples/livekit-go" "$py" examples/livekit-agents/check_worker.py \
  "$(command -v livekit-server)" "$work/48000.raw" --loop-sdk --trim
PYTHONPATH="$PWD/examples/livekit-go" "$py" examples/livekit-agents/check_worker.py \
  "$(command -v livekit-server)" "$work/48000.raw" --loop-sdk --trim --job-uvloop --disable-preload
```
