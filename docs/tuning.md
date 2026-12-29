# Choose settings

The defaults suit a few calls per process. Change them when one process
handles dozens. The numbers below come from the [benchmarks](benchmarks.md)
on Linux ARM64 and are starting points. Measure your own workload with
[`koetaba benchmark`](benchmarks.md#compare-on-your-machine).

## Calls per process

Start with 32 calls per process and test up to 64. One event loop runs the
WebSockets, codecs and pipelines of a process, so the model is only part of
its work.

| Calls | Processes | Reply p99 | Length |
| ---: | ---: | ---: | --- |
| 128 | 4 | 7.4 ms | one hour |
| 256 | 4 | 8.9 ms | one hour |

At 256 calls the first reply after a reconnect was slower, 48.5 ms at p99
against 3.3 ms at 128. Stay near 32 calls per process if that matters to you.

More processes are not always better. With [eight](../benchmarks/pipecat/CAPACITY.md#matched-hour-after-fixing-analyzer-lifetime)
Koetaba had worse latency than Pipecat's analyzer. Create the pool after
each process starts, and keep a connection on the same process until it
closes.

## Batch wait

| Calls per process | `max_wait_us` | Reason |
| --- | ---: | --- |
| A few | `0`, the default | Waiting only adds delay. |
| About 32 | `1000` | Server CPU time fell by 24.9%, against 20.6% without a wait. |
| 32 to 64 | `3000` | The setting of the one-hour runs. |

```python
import asyncio
from koetaba import VadPool

async def main():
    with VadPool(max_wait_us=3000) as pool:
        print(pool.stats().running)  # True

asyncio.run(main())
```

The wait is an upper limit. A full batch of eight starts at once. Keep
`max_batch_size` at 8, the maximum, unless you are testing its effect.

## Event loop

The one-hour runs used [uvloop](https://github.com/MagicStack/uvloop) on
Linux. Koetaba works with asyncio's own loop as well.

## Read the signs

Watch [`pool.stats()`](guide.md#monitor-a-pool) while you raise the load.

| What you see | What it means | What to try |
| --- | --- | --- |
| `queued` keeps growing | The model cannot keep up. | Fewer calls per process, or a longer batch wait |
| `inflight` grows while `queued` stays small | The event loop is busy. | Fewer calls per process, less work on the loop |
| `queue_full` rises | 256 windows were waiting. | Shed load. The delay is already long. |
| `windows / batches` stays near 1 | Calls rarely meet in a batch. | A longer wait, or fewer processes |
