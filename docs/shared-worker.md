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

| Option | Default | What it limits |
| --- | ---: | --- |
| `--max-clients` | 64 | Calls connected at the same time. |
| `--idle-timeout` | 300 | Seconds without audio before the worker drops a call. |
| `--timeout` | 5 | Seconds to receive a started window, to score it and to deliver the score. Also the longest shutdown. |
| `--max-batch-size`, `--max-wait-us` | 8, 0 | The same as in [`VadPool`](api.md#vadpool). |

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
| `IncompatibleWorker` | No. The two sides speak different protocol versions. | Install the same Koetaba version on both sides. |

A client never sends a window twice by itself. A new connection always starts
without history, so the worker cannot mix two calls.

If the model gets stuck or the inference thread crashes, `koetaba serve` ends
with status 1 so that its supervisor can start a new one. Every client then
gets `StreamClosed`.

## Run it inside your own process

```text
serve(path, pool, *, max_clients=64, idle_timeout=300.0, timeout=5.0)
```

`async with koetaba.shared.serve(path, pool):` accepts clients until the block
ends. The pool can serve local streams at the same time. If the pool fails,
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

- The sample rate is 16,000 and a window has 512 samples, so the size is 1,024.
- Sequences start at 0 and count every request, including failed ones. A client
  waits for the reply before it sends the next request.
- Flag 1 forgets the earlier audio before scoring. The first request needs it.
- Status 0 is success, 1 a full queue or worker, 2 a failed inference and 3 a
  request that this worker does not support. The worker closes the connection
  after status 3, and after status 1 in its hello.
