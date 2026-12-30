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

Every other round runs them in the opposite order. The command writes the file
after every run and returns 1 if one was incomplete.

To compare the detectors within each round, pass one or more reports to
`--summarize`. It leaves out a pair if either run was incomplete.

The [paired comparisons workflow](../../.github/workflows/performance.yml) does this
for `D`, `S` and `L` on three GitHub-hosted machines with four vCPUs. Start it with
`gh workflow run performance.yml`. The machines have other tenants, so read the
paired changes there and not the latency.

For the sustained trial, pass one load, `--rounds 1` and `--seconds 3600`.
