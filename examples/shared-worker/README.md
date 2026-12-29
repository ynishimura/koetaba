# Share a Silero worker across Python processes

Use this example when each agent job runs in its own process on one Mac
or Linux host. Only the server loads ONNX Runtime and the model. A
connection carries one call's ordered 16 kHz mono PCM16LE windows and
uses a fresh Koetaba stream. Calls share the worker, never model history.

## Run locally

Use Python 3.13, uv and stable Rust. From the repository root:

```sh
./scripts/build-python
site="$PWD/benchmarks/pipecat/.venv/lib/python3.13/site-packages"
export ORT_LIBRARY=$(echo "$site"/onnxruntime/capi/libonnxruntime.*)
export SILERO_MODEL="$site/pipecat/audio/vad/data/silero_vad.onnx"
export PYTHONPATH="$PWD/examples/shared-worker:$PWD/bindings/python/python"
python="$PWD/benchmarks/pipecat/.venv/bin/python"
"$python" examples/shared-worker/check.py
folder=$(mktemp -d /tmp/koetaba.XXXXXXXX)
"$python" examples/shared-worker/shared_pool.py "$folder/vad.sock" \
  --max-clients 64 --read-timeout 30 --reply-timeout 5
rmdir "$folder"
```

The server prints its socket path. In a client with the same Python
environment and import paths, pass that path to `RemotePool`. Clients
need the Koetaba package but can omit both model environment variables.

```python
from contextlib import aclosing
from shared_pool import RemotePool


async def score_call(socket_path, windows):
    async with aclosing(RemotePool(socket_path, timeout=5).stream()) as stream:
        async for pcm in windows:
            score = await stream.score(pcm)
            print(score)
```

## Limits and failure handling

The command above shows the defaults. The same settings are available
as keyword arguments to `serve(path, pool, ...)`. Deadlines are in seconds.

| Setting | What it bounds |
| --- | --- |
| `max_clients=64` | Active connection handlers, including idle ones. Each handles one model request at a time. Excess connections close immediately without creating a stream. |
| `read_timeout=30` | Time to receive the next whole 1,024-byte window (32 ms of audio). Sending fragments does not reset the deadline. |
| `reply_timeout=5` | Time to score a window and drain the reply. A stalled peer loses its connection. |
| `RemotePool(path, timeout=5)` | Client deadline from the start of a serialized exchange through the complete reply. |

Choose the read deadline to accommodate gaps such as a muted track. Keep
one producer per stream. Admission limits cover application handlers,
not the operating system's socket backlog or buffers. The native worker's
queue has its own limit. Cancellation cannot recall an accepted window.

After cancellation, a timeout or `StreamClosed`, retire that stream and
open a fresh one to resume. Never silently retry an interrupted request,
since it may have advanced the model. The server reports `QueueFull` and
`InferenceError` separately. Ctrl-C or SIGTERM stops the server and
cancels outstanding handlers. Use a fresh directory if an abrupt exit
left an old socket.

## Trust boundary

Both endpoints require a private socket directory owned by the current
user (mode 0700). They reject a symlink as that directory or the socket
itself. Choose a short path with trusted ancestors. This check does not
authenticate peers or protect against a malicious process running as
the same user. The socket carries unencrypted raw PCM. Keep all clients
and the server on the same host under one trusted account.

The [LiveKit Agents check](../livekit-agents/README.md#share-a-worker-across-jobs)
starts two agent processes with one shared worker and verifies failure
handling when that worker is offline.
