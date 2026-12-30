# LiveKit Agents jobs in real rooms on Linux

The [replay](LINUX.md) hands audio to `AgentSession` directly. This trial sends
it over WebRTC. Every call is a room with a caller who publishes speech and a
job that AgentServer starts in a process of its own. Callers leave at staggered
moments, one per slot and minute, and a new room with a new job takes the place.
Use it to choose a number of calls for one host, and to hold that load for an hour.

## First results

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
| Memory | Sum of PSS over the same processes every 10 seconds. PSS counts a page that several processes share once. The highest sum is reported. |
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
"$py" examples/livekit-agents/linux_rooms.py --server livekit-server \
  --arms D S --calls 8 16 32 --rounds 2 --seconds 120 --output "$work/rooms.json"
```

| Detector | |
| --- | --- |
| `D` | The one that LiveKit Agents bundles, with its normal model preload |
| `S` | `koetaba serve` with the decision rules of the bundled detector |
| `L` | The bundled model in [one worker on AgentServer's event loop](EQUAL.md#use-the-shared-worker) |
| `A` | `livekit-plugins-silero`, loaded before a call arrives |
| `B` | Koetaba with a pool of its own in every job |
| `C` | `koetaba serve` with the rules of `livekit-plugins-silero` |
| `F` | `S` with `fallback=True` and a worker that is killed halfway |

Every other round runs them in the opposite order. The command writes the file
after every run and returns 1 if one was incomplete.

To compare the detectors within each round, pass one or more reports to
`--summarize`. It leaves out a pair if either run was incomplete.

The [paired comparisons workflow](../../.github/workflows/performance.yml) does this
for `D`, `S` and `L` on three GitHub-hosted machines with four vCPUs. Start it with
`gh workflow run performance.yml`. The machines have other tenants, so read the
paired changes there and not the latency. A fourth machine runs `F`.

For the sustained trial, pass one load, `--rounds 1` and `--seconds 3600`.
