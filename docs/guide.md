# Run Koetaba in a service

- [Stream lifecycle](#stream-lifecycle)
- [Pipecat](#pipecat)
- [Errors](#errors)
- [Monitor a pool](#monitor-a-pool)

## Stream lifecycle

1. Create one pool per running event loop, or one `Worker` in Rust. With
   several processes, create the pool after the process starts and keep
   each connection on the same process until it closes. Processes with only
   a few calls each can [share one worker](shared-worker.md) instead.
2. Open one stream or analyzer per call. It holds that call's audio history
   and model state. Never share it between calls.
3. Submit 16 kHz mono PCM16LE in order. A window is 512 samples, 32 ms or
   1,024 bytes. Analyzers accept chunks of any length. A pool can also take
   [8 kHz audio](models.md#8-khz-audio).
4. Drop the stream at hangup. Open a new one after a reconnect or a
   cancelled score, because the model may already have advanced.
5. Finish the calls, then close the pool on the event loop that owns it.
   From another thread use `pool.loop.call_soon_threadsafe(pool.close)`.

For 10 ms, 20 ms or irregular packets in Rust, keep one
[`PcmFramer`](../src/framing.rs) per stream. It forwards complete windows
and buffers at most 1,023 trailing bytes. On a full queue, retry with the
remaining slice and the same framer. `finish()` returns the unpadded tail
and resets the framer at hangup.

## Pipecat

If your application takes an analyzer factory, pass the bound method so
every call gets a new analyzer.

```diff
-from pipecat.audio.vad.silero import SileroVADAnalyzer
+from koetaba import VadPool

-return await serve(pcm, SileroVADAnalyzer)
+with VadPool() as pool:
+    return await serve(pcm, pool.analyzer)
```

If it builds each pipeline directly, share one pool across their tasks.
Here `run_pipeline(call, vad)` is your application's coroutine.

```python
import asyncio

from koetaba import VadPool
from pipecat.processors.audio.vad_processor import VADProcessor


async def serve(calls, run_pipeline):
    with VadPool() as pool:
        async with asyncio.TaskGroup() as tasks:
            for call in calls:
                vad = VADProcessor(vad_analyzer=pool.analyzer())
                tasks.create_task(run_pipeline(call, vad))
```

Pass custom thresholds with `pool.analyzer(params=VADParams(...))`. The
[migration example](../examples/pipecat/README.md) runs the same calls
through both analyzers and compares every speech event.

## Errors

Koetaba's four runtime exceptions extend `RuntimeError`. Invalid arguments
raise the built-in `ValueError`.

| Python | Rust | What to do |
| --- | --- | --- |
| `QueueFull` | `SubmitError::QueueFull` | Reduce load, then retry the rejected window before sending a later one. |
| `StreamClosed` | | Open a new stream or analyzer. A score was cancelled, a chunk failed or the call was cleaned up. |
| `PoolClosed` | `SubmitError::Closed` | Create a new pool. Scores still waiting when a pool closes or [loses its worker](#when-the-worker-fails) raise this. |
| `InferenceError` | `BatchResult::scores` is `Err` | Check the model and runtime. A failed batch, including an invalid probability or model state, does not advance any stream. |
| `ValueError` | `SubmitError::WindowSize`, `Error` | Fix the window size, sample rate, batch size, or the runtime or model path. |

For Pipecat, one input chunk can span several model windows. After
`QueueFull` or `InferenceError`, check `analyzer.closed` before retrying.

- If false, no window from this chunk succeeded. Once the cause is resolved,
  pass the same chunk again. The analyzer kept any earlier partial window.
- If true, stop using this analyzer. Earlier windows may have succeeded.
  Clean it up and start a new analyzer at the next chunk. Replaying the
  whole chunk could process some audio twice.

`Use the event loop that owns this pool` means a pool, stream or analyzer
was used from another loop or thread. Create the pool inside the loop that
serves the calls.

### When the worker fails

One thread runs the model for all calls of a pool. If it crashes, or if one
inference takes five seconds, every waiting score raises `PoolClosed`
within about another second. The message names the cause. `running` turns
false and the pool accepts no more audio.

Close the pool, create a new one and open new streams. Speech history does
not carry over. `close()` raises `RuntimeError` after such a failure, but
the pool is closed. Python cannot stop a stuck thread, so it stays in the
process with its model. If this happens again, restart the process.

A Rust host reads the same signals from `Worker::stats()`. A crash drops the
completion callback. A long `inference_elapsed` means that the model is
stuck, and `Worker::close_timeout` returns without waiting for it.

With a [shared worker](shared-worker.md), another process can replace the
worker. The [recovery example](../examples/recovery/README.md) does so and uses
stock Silero in the meantime.

## Monitor a pool

Read an immutable `PoolStats` from the event loop that owns the pool. It
contains no audio, tokens or call IDs.

```python
def health(pool):
    stats = pool.stats()
    return {"ready": stats.running and not stats.closed, **stats._asdict()}
```

| Field | What it measures |
| --- | --- |
| `closed`, `running` | Whether the pool has closed, and whether its worker can still score audio. While scores are waiting, a crashed or stuck worker turns `running` false. |
| `active_streams` | Live stream handles (raw or Pipecat), zero once the pool is closed. |
| `accepted` | Successfully submitted windows, including pending ones. |
| `resets` | Automatic Pipecat model-history resets. |
| `inflight` | Accepted windows awaiting notification on the event loop, including inference and delivery. |
| `queued` | Windows waiting to enter inference, including batch assembly. |
| `queue_full` | Rejected submissions. These never enter `inflight`. |
| `succeeded`, `inference_errors` | Scores and errors delivered to callers still waiting for a result. |
| `cancelled` | Accepted windows whose callers were cancelled, counted on notification, or interrupted with `PoolClosed`. |
| `batches`, `windows` | Notifications received before close, including results for cancelled callers. |
| `batch_target`, `batch_wait_us`, `batch_reason` | Size that ended the wait, longest wait and [their reason](tuning.md#let-the-pool-choose), for the latest batch. Fixed unless the pool has a latency budget. |

All counts except `active_streams`, `inflight`, `queued` and the batch fields accumulate over the pool's
lifetime. Alert on increases in `queue_full` or `inference_errors`. A
growing `inflight` with a small `queued` points to a slow event loop.

Rust's [`Worker::stats()`](../src/worker.rs) reports `running`, `queued`,
`queue_full`, `inference_errors` and `inference_elapsed`. It counts every window in a failed
batch, even if the caller has gone away.

For Prometheus and OpenTelemetry, use the optional [metrics integration](metrics.md).
It samples pool statistics on the owning loop and serves snapshots to exporter
threads, including sample freshness and observed completion progress.

To raise the load safely, continue with [choose settings](tuning.md).

## Upgrade and roll back

A stream lives in one pool of one process. Its history cannot move to another
version, so let running calls end where they started and change only where new
calls go.

1. Install the new version in an environment of its own. Pin Koetaba, Pipecat
   and the [model](models.md) together, and keep the old environment.
2. Run `koetaba doctor` in the new one. With a
   [shared worker](shared-worker.md), start it there and wait until
   `koetaba status` succeeds.
3. Start new processes for calls from the new environment and send them the new
   calls. Stop an old process when its last call has ended.
4. To roll back, send new calls to processes from the old environment again.
   Calls on the new version may finish. If they cannot, end them. Opening a new
   stream starts without history, so never replay audio that a pool accepted.
5. Stop a shared worker when `koetaba status` shows no calls. Install the same
   version for the worker and its clients. A new call gets `IncompatibleWorker`
   if the two speak different protocols.
6. Before you try again, repeat step 2 and start with two calls in two processes.

Version 0.1.1 needs no change to code written for 0.1.0. New options are off
until you set them. For every change, the project's checks take these steps with
the last release and the new build. Calls are in the middle of their audio at
each switch. Their speech states must match stock Pipecat, and every window must
be scored exactly once.
