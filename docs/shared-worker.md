# Share one worker between processes

A `VadPool` serves the calls of one process. If every call or agent job runs
in a process of its own, each process loads its own model and no two calls
share a batch. From version 0.1.1 one worker can serve all of them over a
Unix socket on the same Linux or macOS host. This feature is experimental.

Keep `VadPool` when one process handles the calls. It is faster, because
audio and scores stay in the process.

## Start the worker

```sh
mkdir -p -m 700 ~/.koetaba
koetaba serve ~/.koetaba/vad.sock
```

The worker loads the model, scores one window and then prints `Listening on`
and the path. Without the `pipecat` extra, add `--model` and `--runtime` as in
[runtime and model](models.md). Let a supervisor such as systemd restart it.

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
