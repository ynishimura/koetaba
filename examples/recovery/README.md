# Recover from a failed worker

One [shared worker](../../docs/shared-worker.md) serves many calls, so its
failure reaches all of them. The two files here limit what a caller notices.
They need Linux or macOS and `koetaba[pipecat]` 0.1.1, and are tested with
Pipecat 1.19. Experimental. Copy both files into your application. For
LiveKit Agents use `supervise.py` with
[`fallback=True`](../livekit-agents/README.md#when-the-worker-fails) of the plugin.

| File | Runs | What it does |
| --- | --- | --- |
| [supervise.py](supervise.py) | Once per host | Starts `koetaba serve`, replaces it when it ends or stops scoring, and gives up after repeated failures |
| [detectors.py](detectors.py) | In every process with calls | Gives a new call the worker while it works, and stock Silero while it does not |

## Try it

```sh
mkdir -m 700 -p ~/.koetaba
python examples/recovery/supervise.py ~/.koetaba/vad.sock
```

Create one `Detectors` per process and one analyzer per call.

```python
from detectors import Detectors, NoDetector
from pipecat.processors.audio.vad_processor import VADProcessor


async def serve(path, accept_call, run_call, refuse_call):
    async with Detectors(path, max_fallbacks=4) as detectors:
        while call := await accept_call():
            try:
                analyzer = await detectors.open()
            except NoDetector as reason:
                await refuse_call(call, reason)
            else:
                run_call(call, VADProcessor(vad_analyzer=analyzer))
```

Kill the worker during a call, or stop it with `kill -STOP`, and watch the
supervisor's output. To repeat every fault with four processes and eight calls,
run `python benchmarks/pipecat/recovery.py --drill result.json`.

## What a call notices

| Fault | Call that was running | New calls |
| --- | --- | --- |
| The worker crashes, hangs or loses its connection | Its utterance ends at once. Stock Silero continues without history and reports speech again if the caller still talks. The packet in question is lost, because the worker may have scored it. | Stock Silero |
| The worker has no place left | Nothing | Stock Silero, from the first packet |
| The worker's queue is full | Keeps its state and skips the rejected audio | The worker |
| The worker speaks another protocol version | Nothing. It keeps running if it was connected before | Stock Silero |
| Every fallback is taken as well | `NoDetector` with every packet. End the call | `NoDetector` from `open()`. Refuse the call |
| Another process with calls ends | Nothing | Nothing |

A call never returns to the worker, so it changes its detector at most once.
New calls return after the worker has answered every probe for `steady`
seconds. A worker that comes and goes is not used. Each process probes at
random times and waits longer after each failure, so the processes of a host
do not all connect at the same moment.

No packet is sent to two detectors, except for the first packets of a call
that the worker did not accept.

## Plan for the outage

- **Memory and CPU.** `max_fallbacks` is a limit for one process. During an
  outage every call runs a session of its own, as without Koetaba. Keep room
  for the sum over all processes, or set the limits below your number of calls
  and refuse the rest. A process loads one session when it starts, which also
  proves that the model is there. It loads the others one after another.
- **Without a fallback.** `max_fallbacks=0` loads nothing. Calls then fail with
  `NoDetector` during an outage.
- **Hangs.** A worker whose model is stuck ends by itself after about six
  seconds. The supervisor also finds one that does not answer at all, after two
  probes. A service manager alone does not.

## Runbook

| Symptom | Check | Do |
| --- | --- | --- |
| `lost` and then `ready` in the supervisor's output | `reason`. Extra speech starts at that time are expected | Nothing. Look for the cause if it happens again |
| `gave up` | The lines of `koetaba serve` above it. `koetaba doctor` names a missing model or library | Fix the cause and start the supervisor again |
| `refused` | Another worker already uses this socket | Stop the other one, or choose another path |
| New calls stay on stock Silero although the worker runs | `detectors.reason`, `koetaba status PATH` | Install one Koetaba version on both sides if the reason says so |
| `counts["full"]` or `counts["skipped"]` grows | `koetaba status PATH` | The worker is overloaded, not broken. Do not restart it. Raise `--max-clients` or move calls |
| `counts["refused"]` grows | Memory and CPU of the host | Raise `max_fallbacks` if there is room |

`detectors.counts` also has `shared`, `fallback` and `lost`, the number of
calls that started with the worker, sessions of stock Silero and calls that lost the
worker. Export them with your own metrics. The
[alerts for the pool](../../docs/metrics.md#alerts-and-dashboards) cover the
worker itself.

### Roll back

1. Stop the supervisor. New calls use stock Silero after the next probe, and
   running calls change once.
2. Check that `counts["refused"]` stays the same and `counts["fallback"]` grows.
3. Start the supervisor of the earlier version. New calls return to it after
   `steady` seconds. If it is incompatible, `detectors.reason` says so and
   calls stay on stock Silero.

To leave Koetaba, replace `await detectors.open()` with `SileroVADAnalyzer()`.

## Timing

Budget of the test that runs for every change, and the slowest of three
rounds of each fault with four processes. [The recording](drill.json) also has
the open files and threads of every process, which did not grow.

| Seconds from the fault until | Budget | Worker killed | Worker hangs | One process with calls killed |
| --- | ---: | ---: | ---: | ---: |
| every running call has moved | 2 | 0.04 | 0.55 | No call moved |
| the supervisor notices | | 0.02 | 1.30 | |
| a new worker has scored a window | 10 | 0.84 | 3.08 | |
| every process gives new calls to it | 15 | 3.57 | 5.64 | 3.45, in a new process |

This was an Apple M2 Max that ran other programs at the same time. Of 120
calls 45 lost the worker, and 33 started on stock Silero. All ended quiet. The
75 calls that did not lose the worker had exactly the decisions of stock
Pipecat. The others reported 13 more speech starts than an undisturbed call.

The probes were shorter than the defaults: every 0.2 seconds instead of 1, with
a timeout of 0.5 instead of 1 and a `steady` time of 1 instead of 5. With the
defaults a hang takes about two seconds longer to find, and new calls return
about four seconds later.
