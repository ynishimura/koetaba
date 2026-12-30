# Share one worker between processes

A `VadPool` serves the calls of one process. If every call or agent job runs
in a process of its own, each process loads its own model and no two calls
share a batch. With a build from this checkout, one worker can serve all of
them over a Unix socket on the same Linux or macOS host. This experimental
feature is absent from the original Koetaba 0.1.0 release.

For LiveKit Agents on Linux, the [shared SDK worker](../examples/livekit-agents/SHARED_SDK.md)
uses the same socket client with the SDK's own Silero model. It runs
one prediction at a time in a forkserver child by default, with one
history per connection. For a [smaller deployment](../examples/livekit-agents/SMALL.md)
it can run in a thread in the AgentServer parent or directly on the
[parent event loop](../examples/livekit-agents/FIRST.md). The latter
holds up other parent tasks during each prediction. All three SDK
options work without an ONNX Runtime installation.

The [Linux Rust example](../examples/livekit-agents/MATCHED.md#experimental-rust-worker)
serves the same clients directly. It has fixed limits and different shutdown
behavior. The CLI options below apply to the Python worker.

Keep `VadPool` when one process handles the calls. It is faster, because
audio and scores stay in the process.

## Start the worker

```sh
mkdir -p -m 700 ~/.koetaba
koetaba serve ~/.koetaba/vad.sock
```

The worker loads the model, scores one window and then prints `Listening on`
and the path. For [LiveKit Agents](../examples/livekit-agents/README.md#share-a-worker-across-jobs),
add `--livekit` to use the model installed with `livekit-plugins-silero`
and install `onnxruntime` in the worker environment. For custom assets
pass `--model` and `--runtime` as in [runtime and model](models.md).
Choose either `--livekit` or `--model`. Let a supervisor such as systemd restart it.

To try a different event loop for socket I/O, install `uvloop` in the
worker environment and add `--uvloop` to `koetaba serve`. The default
is Python's asyncio loop. Job event loops and batching stay unchanged.
The command fails if the requested loop is missing. Check worker CPU
and end-to-end p99 at your own call count before selecting a loop.

On Linux you can also separate the worker and application with CPU
affinity. For example, if CPUs 0–7 are available, start the agent server
with `taskset -c 0-5` before its usual command. Run
`taskset -c 6-7 koetaba serve ~/.koetaba/vad.sock --livekit` separately.
The server's child processes inherit its CPU mask. Check the
[Linux replay](../examples/livekit-agents/LINUX.md) and measure on your
host before reserving CPU time for inference.

SIGTERM and Ctrl-C stop it. Windows that it already accepted get their
scores first. After a crash, the next worker replaces the socket that was left
behind. It refuses to replace a worker that still runs.

| Option | Default | Meaning |
| --- | ---: | --- |
| `--max-clients` | 64 | Calls connected at the same time. |
| `--idle-timeout` | 300 | Seconds without audio before the worker drops a call. |
| `--timeout` | 5 | Seconds to receive a started window, to score it and to deliver the score. Also the longest shutdown. |
| `--sample-rate` | 16000 | Rate of every call, 16000 or [8000](models.md#8-khz-audio). Clients pass the same value to `RemotePool(path, sample_rate=8000)`. |
| `--max-batch-size`, `--max-wait-us` | 8, 0 | The same as in [`VadPool`](api.md#vadpool). |
| `--latency-budget-ms` | | Let the worker [choose the wait](tuning.md#let-the-pool-choose) within this time, up to 32. Not together with `--max-wait-us`. |

The same worker comes as a [container image](../docker/README.md) with a
readiness check, for hosts where every process runs in a container.

## Connect

Give each call its own stream or analyzer, as with a local pool. A client
process does not load ONNX Runtime or the model.

```python
import asyncio
from pathlib import Path

from koetaba.shared import RemotePool


async def main():
    pool = RemotePool(Path.home() / ".koetaba/vad.sock")

    vad = pool.analyzer()  # for Pipecat
    print(await vad.analyze_audio(bytes(640)))
    await vad.cleanup()

    stream = pool.stream()  # without a framework, in windows of 1,024 bytes
    print(await stream.score(bytes(1024)))
    await stream.aclose()


asyncio.run(main())
```

[`KoetabaVAD`](../examples/livekit-agents/README.md#share-a-worker-across-jobs)
for LiveKit Agents accepts a `RemotePool` too.

For an explicit segment boundary within the same call, use
`await stream.reset()`. It waits for any outstanding score. The next
window carries the protocol's fresh-history flag, retaining the socket
and sequence number. A reset sends no extra request. Close the stream
when the call ends. An interrupted connection still raises `StreamClosed`.

## Errors

| Exception | Was the window accepted? | What to do |
| --- | --- | --- |
| `QueueFull` | No. The queue is full or the worker has `--max-clients` calls. | Send the same window again later. |
| `InferenceError` | Yes, but the history did not advance. | Check the model. The stream still works. |
| `PoolClosed` | No. Nothing listens on the socket, or it did not answer. | Try again later, or use another detector for this call. |
| `StreamClosed` | Unknown. The connection ended, or the score took too long. | Open a new stream and continue with the next audio. |
| `IncompatibleWorker` | No. The two sides speak different protocol versions or use different sample rates. | The message says which. Install the same Koetaba version on both sides, or pass the same rate. |

A client never sends a window twice by itself. A new connection always starts
without history, so the worker cannot mix two calls.

If the model gets stuck or the inference thread crashes, `koetaba serve` ends
with status 1 so that its supervisor can start a new one. Every client then
gets `StreamClosed`.

The [recovery example](../examples/recovery/README.md) has a supervisor that
also replaces a worker that hangs. It moves calls to stock Silero during an
outage and gives new calls the worker again when it is stable. The LiveKit
Agents plugin does the same with
[`fallback=True`](../examples/livekit-agents/README.md#when-the-worker-fails).

## Watch the load

```console
$ koetaba status ~/.koetaba/vad.sock
ready  12 of 64 calls, 0 windows waiting
since the start  48211 windows scored, 0 refused by a full queue. Connections: 0 refused, 2 idle, 1 stalled, 0 rejected
```

The exit status is 0 when the worker can score windows, so a supervisor can
use the command as a readiness check. It takes no place from a call and works
when the worker is full. `--json` prints the same numbers for a program, and
`await RemotePool(path).stats()` returns them as `WorkerStats`.

| Field | Meaning |
| --- | --- |
| `clients`, `max_clients` | Calls that have a place, and how many there are |
| `refused` | Connections turned away because the worker was full |
| `idle` | Calls dropped after `--idle-timeout` without audio |
| `stalled` | Connections dropped after `--timeout`: the client stopped in the middle of a message or did not read its score, or the score took too long |
| `rejected` | Connections that sent something other than this protocol |
| `pool` | [`PoolStats`](guide.md#monitor-a-pool) of the worker's pool |

These are totals. The worker does not record which call or process it was.

## Overload

Every place in the worker is bounded, so one client cannot hold up the others.

| What a client does | What happens |
| --- | --- |
| Sends windows faster than real time | The worker reads its next window after it has answered the last one. One call never has more than one window in the queue. |
| Connects beyond `--max-clients` | It gets `QueueFull`. Admitted calls keep their places. When twice as many connections are open, the worker closes new ones without an answer, which a client sees as `PoolClosed`. |
| Connects and sends nothing, or half a message | The worker drops it after `--timeout`. A connection takes no place before its hello. |
| Does not read its scores | The worker stops scoring its audio, then drops it after `--timeout`. |
| Reconnects in a loop | Each connection starts without history and gets no earlier score. |

At worst a window waits for one window of every other call. Choose
`--max-clients` so that this many windows still fit your latency budget.

Tell these cases apart before you restart anything.

| What you see | Cause | What helps |
| --- | --- | --- |
| `QueueFull`, `refused` or `pool.queue_full` rises | Overload | Fewer calls, or another worker. A restart drops the calls that work. |
| `stalled` rises, `koetaba status` says ready | Slow clients | Look at the clients. |
| `koetaba status` fails several times in a row | The worker is gone or stuck | Restart it. |

`benchmarks/pipecat/overload.py` runs healthy calls next to a process that does
one of these things, and fails if a healthy call loses a window or waits longer
than its budget. It ran five times with 48 healthy calls and room for 16 others,
for 30 s per fault, on eight CPUs of a Linux arm64 VM:

| The other process | Its connections | Healthy windows scored | Score after a window is due, p99 | Longest wait between two scores |
| --- | ---: | ---: | ---: | ---: |
| Does nothing | 0 | 450,240 of 450,240 | 3.0 to 4.1 ms | 52 ms |
| Sends without a pause | 16 | 225,120 of 225,120 | 3.1 to 3.3 ms | 37 ms |
| | 128 | 225,120 of 225,120 | 4.5 to 5.9 ms | 70 ms |
| Never reads its scores | 16 | 225,120 of 225,120 | 2.6 to 2.8 ms | 42 ms |
| | 128 | 225,120 of 225,120 | 3.4 to 3.5 ms | 40 ms |
| Stops halfway through a window | 16 | 225,120 of 225,120 | 3.0 to 3.6 ms | 55 ms |
| | 128 | 225,120 of 225,120 | 4.2 to 4.6 ms | 66 ms |
| Reconnects in a loop | 16 | 225,120 of 225,120 | 3.0 to 4.2 ms | 54 ms |
| | 128 | 225,120 of 225,120 | 7.0 to 7.3 ms | 45 ms |

A window is due every 32 ms. After each fault the worker had no client, stream,
waiting window or open file left, and its memory stayed between 72 and 80 MiB.
The [recording](../benchmarks/pipecat/results/overload/linux-48.jsonl) has every
run. These are fault tests on one machine and no capacity results:

```sh
python benchmarks/pipecat/overload.py --calls 48 --seconds 30 --cycles 5
```

## Run it inside your own process

```text
serve(path, pool, *, max_clients=64, idle_timeout=300.0, timeout=5.0)
```

`async with koetaba.shared.serve(path, pool) as worker:` accepts clients until
the block ends. `worker.stats()` returns `WorkerStats`. The pool can serve local streams at the same time. If the pool fails,
the block is cancelled and an `ExceptionGroup` with `PoolClosed` leaves it.

## Who can connect

The directory of the socket must belong to the user who runs the worker and
have mode 0700. Both sides check this and refuse symbolic links. Every process
of that user can connect, and the worker does not authenticate them. Audio
crosses the socket without encryption. The worker does not log audio, scores
or anything that identifies a call.

Clients on other hosts are not supported.

## Protocol

This is version 1. Integers and floats are big-endian. Each connection carries
one call.

| Message | Fields |
| --- | --- |
| Client hello | `KOETABA\0`, version (u16), sample rate (u32), samples per window (u16) |
| Worker hello | `KOETABA\0`, version (u16), status (u8) |
| Request | sequence (u32), flags (u8), size in bytes (u16), PCM16LE |
| Reply | sequence (u32), status (u8), score (f32) |

- A window has 512 samples at 16,000 Hz and 256 at 8,000 Hz, so the size is
  1,024 or 512. The worker accepts the rate of its pool only.
- Sequences start at 0 and count every request, including failed ones. A client
  waits for the reply before it sends the next request.
- Flag 1 forgets the earlier audio before scoring. The first request needs it.
- Status 0 is success, 1 a full queue or worker, 2 a failed inference and 3 a
  request that this worker does not support. The worker closes the connection
  after status 3, and after status 1 in its hello.
- A hello with sample rate 0 and 0 samples asks for the statistics. After its
  own hello the worker sends their size in bytes (u16) and a JSON object with
  the fields above, then closes the connection.

### Two ready windows on a LiveKit SDK worker

Only the [LiveKit SDK workers](../examples/livekit-agents/SHARED_SDK.md)
also accept version 2. The default stays at version 1. With
`RemotePool(path, paired=True)`, both hellos specify version 2, 16 kHz
audio uses 512 samples per window, and the worker accepts a payload of
1,024 or 2,048 bytes. A version mismatch fails the handshake. The ONNX
worker and its statistics request still use version 1.

Use `await stream.score(pcm)` for one window. If two consecutive windows
are already available, `await stream.score_pair(first, second)` sends them
under one header. The fresh-history flag applies only to the first window.
The model processes the windows in order using one stream's history.
The worker sends two consecutive reply records after both predictions
succeed. Sequence numbers count windows and wrap at 2³². The client waits
for the entire reply before issuing another request.

On a model failure the worker closes the connection. On a missing or
invalid reply the client retires the stream. A pair never returns just
one score. Do not retry audio whose model state may already have advanced.
