# Where the 64-call latency went

For this 64-call workload, start with **two server processes with 32 calls
each**, one event loop and one `VadPool(max_batch_size=8, max_wait_us=1000)`
per process. Create the pool after starting the process. Route a whole
WebSocket connection to the same process for its lifetime. Keep the VAD
analyzer per connection. This distribution is an application setting.
Koetaba never forks the host application or changes its event-loop policy.

## The slow request was waiting for earlier audio

The old [macOS trial](results/compare-m2-max.jsonl) recorded a scheduled
send-to-reply p99 of 299.649 ms. It had no per-frame stage trace, so it
cannot identify the trigger of that specific spike. In a [two-minute
Linux replay](results/linux-arm64-stall.jsonl) the same callback path reached
310.924 ms p99, 622.187 ms maximum. A build ran on the host during that
trial. Treat this as a diagnostic sample, not a controlled speed comparison.

We matched the slowest 3,840 replies to the same frames in the server.
Their **mean** total was 463.745 ms. The additive parts were 1.674 ms
sender lateness, 441.112 ms before handler entry, 20.427 ms in Pipecat
including VAD, 0.048 ms other handler work and 0.485 ms through receipt.
Of the 441.112 ms, **441.071 ms** overlapped the previous handler on that
connection. One handler awaits VAD and serializes the reply before reading
the next message. The sender keeps pacing audio every 20 ms. Once the
server falls behind, replies can remain late for many frames. A 1 ms
batch collection limit cannot bound this wait.

## Testing that explanation

We added 150 µs of CPU work on the event loop for 100 consecutive frames of
each call. At 3,200 frames/s this requires about 48% of one core on top of
the media pipeline for two seconds. Each run lasted eight seconds. We
rotated the execution order over [three rounds](results/linux-arm64-burst.jsonl).
Each mode received the same audio, work and scheduling, with no drops.

| Delivery and process layout | Reply p99, ms (range) | Loop CPU during burst | Waiting on prior frame, ms | Frames over 20 ms | Server CPU, s |
| --- | ---: | ---: | ---: | ---: | ---: |
| Original callback, 1 × 64 | 224.88 (170.04–244.85) | 99.43% | 206.86 | 22,952 / 76,800 | 8.029 |
| Unix reader, 1 × 64 | 111.54 (109.28–187.95) | 99.99% | 92.03 | 20,039 / 76,800 | 7.807 |
| Unix reader, 2 × 32 | 7.02 (7.02–7.24) | 58.87% | 0.00 | 14 / 76,800 | 8.575 |

These are medians of trial p99s, per-loop CPU percentages during the
loaded frames, mean prior-frame waits among the slowest 1%, and trial CPU
seconds. Counts are pooled. Total CPU includes both server processes in
the last row. Paired CPU time changed by −2.77% with the reader and
+5.60% with two processes relative to the callback. The split trades
extra CPU and a second model session for more event-loop headroom.

Previously each inference completion needed the Python GIL to schedule a
callback. The Unix reader queues results in Rust and sends one wakeup byte
when the queue becomes nonempty. This improved all three burst comparisons
but one event loop still saturated. The experiment supports queue buildup
as the dominant source of delay. It does not isolate GIL waiting as the
only trigger. In a separate two-round check, changing the server loop alone
did not solve it. [asyncio](results/linux-arm64-asyncio.jsonl) gave 233.68
and 139.58 ms p99 for callback and reader respectively. [uvloop 0.24.0](results/linux-arm64-uvloop.jsonl)
gave 314.46 and 161.97 ms.

## Five continuous minutes per configuration

The [three sequential runs](results/linux-arm64-soak.jsonl) had no injected
CPU load. Each completed 960,000 input frames and 600,000 model windows.
Their per-call state sequences had identical hashes. Each configuration
ran once, at different times on a shared host.

| Delivery | CPU, s | Reply p99, ms | p99.9, ms | Maximum, ms | Frames over 20 ms | Seconds with p99 over 20 ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Callback, 1 × 64 | 280.92 | 5.97 | 17.89 | 46.49 | 800 | 7 / 300 |
| Reader, 1 × 64 | 284.96 | 10.78 | 82.80 | 131.99 | 6,514 | 13 / 300 |
| Reader, 2 × 32 | 299.72 | 6.13 | 33.13 | 95.40 | 2,094 | 11 / 300 |

The callback had the lowest p99 here. Splitting helped under the repeatable
CPU burst, but this run gives no evidence of a general steady-load speedup
over the callback. With two processes, the worst one-second p99 was still
82.59 ms. Keep tracking per-second latency, late frames and client delays.
Use `use_reader=False` to check your own workload against callback delivery.

For the five-minute run the original executable was measured first at
`f3700fe`. Its mode was recorded as `wait1` before the new delivery path
existed. The saved row labels that mode `callback` and preserves its
original name in `source_mode`. The reader trials ran the same worker
configuration with the new notification path. Later harness changes stop
idle timers after the measurement barrier and coordinate all servers
through one client. The controlled burst comparison used the same code
revision for all three modes.

## Stock Pipecat control

A separate [12-second replay, two rounds](results/linux-arm64-steady.jsonl)
used identical media and no added work. All four modes returned the same
VAD state trace over 38,400 frames and 24,000 windows per run.

| Mode | Server CPU, s | CPU saved vs stock | Reply p99 per round, ms |
| --- | ---: | ---: | ---: |
| Stock Pipecat | 19.585 | — | 1,144.81 / 568.51 |
| Callback | 11.026 | 43.68% | 5.65 / 5.45 |
| Reader | 10.692 | 45.41% | 58.39 / 5.22 |
| Two reader processes | 11.152 | 43.04% | 5.18 / 5.15 |

The stock server could not keep up in these trials. CPU savings compare
process time to complete equal work, including drain time. The extra
process cost here is relative to the other Koetaba configurations. The
reader alone showed substantial run-to-run variation. An earlier
[30-second pre-change control](results/linux-arm64-original.jsonl)
also overloaded stock Pipecat, reaching 1,241.72 ms p99.

## Environment and scope

- Apple M2 Max host, Colima VZ Linux 6.8.0-117-generic aarch64 VM with
  6 vCPUs and 7 GiB RAM, Debian 13 container, no cgroup CPU quota. The
  client and servers share the VM. Host load was uncontrolled. Replays
  were sequential. The host also ran development and test commands.
- Release build, Rust 1.98.1, uv 0.13.6, CPython 3.13.18, Pipecat 1.19.0,
  ONNX Runtime 1.32.0. The one-client [workload](README.md) loops synthetic
  Japanese speech with silence at staggered offsets. Loopback Twilio-style
  media includes codecs, resampling and pipeline scheduling. No remote
  network, recognition, LLM or synthesis service is measured.
- Each run excludes setup and 40 warmup frames per call. Every frame must
  receive a response. All p99 values start at the scheduled send time.
  CPU time excludes the client and reporting. The 20 ms frame period is a
  diagnostic threshold. Five minutes per configuration cannot establish
  day-long reliability, a production capacity limit or speech accuracy.

## Reproduce

On Linux use a local speech fixture and run the [commands for both layouts](COMPARISON.md#two-server-processes).
For the short stock control use `compare.py --calls 64 --frames 600 --rounds 2
--modes stock callback wait1 split2 --out .audio/steady.jsonl`.
The optional `uvloop` experiment needs `uv sync --frozen --group soak`.
The exact fixture is ignored by Git. Its raw input and output SHA-256 values
were `696305fd4e47f0200db1c97f6bf1808c75fc309d673174ca2d81b0128eace853`
and `c6594c6e17a29d719b31c23954a275591b67987fa0478269951df9f4dcfd0195`.

Run the saved comparisons from this directory with Python 3.13. Append
`--json` for the same summaries as structured data.

```sh
python comparison.py results/linux-arm64-burst.jsonl --reference callback
python comparison.py results/linux-arm64-soak.jsonl --reference callback
python comparison.py results/linux-arm64-steady.jsonl
```
