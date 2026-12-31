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
| 128 | 4 | 6.8 ms | one hour |
| 256 | 4 | 6.5 ms | one hour |

These are the [trials of version 0.1.1](benchmarks.md#one-hour-at-128-and-256-calls).
The first reply after a reconnect took 2.9 ms at p99 with 256 calls. In
[earlier trials](benchmarks.md#before-the-first-release) it took 48.5 ms, against
3.3 ms at 128. Another version or a busier host can be slower, so stay near 32
calls per process if that matters to you.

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

## Let the pool choose

A fixed wait suits one load. It delays a lone call for nothing, and a pool
rarely has the same number of calls all day. From version 0.1.1 a pool can
choose the wait itself. This is off by default.

```python
import asyncio
from koetaba import BatchReason, VadPool

async def main():
    with VadPool(latency_budget_ms=10) as pool:
        await pool.stream().score(bytes(1024))
        stats = pool.stats()
        print(BatchReason(stats.batch_reason).name)  # LEARNING

asyncio.run(main())
```

The budget covers the time from the submission of the oldest window to the
end of its inference, inside the worker. It does not cover the event loop, the
network or turn detection. Before each batch the pool looks at three numbers.

1. **Time left.** The budget, less the usual inference time and four times its
   usual deviation. A window never waits longer than this for others.
2. **Expected windows.** The arrival rate over about the last quarter of a
   second, times the time left. The pool waits only if this makes another
   window likely, and never for more windows than there are open streams.
3. **Current target.** The batch size that ends the wait early. It changes only
   when the expectation is clearly different, so it does not flap.

| `batch_reason` | Number | The pool |
| --- | ---: | --- |
| `FIXED` | 0 | has no budget and uses `max_batch_size` and `max_wait_us` |
| `LEARNING` | 1 | has measured fewer than 16 batches and does not wait |
| `SPARSE` | 2 | expects no other window in time and does not wait |
| `COLLECTING` | 3 | waits for up to `batch_target` windows or `batch_wait_us` |
| `LATE` | 4 | is behind, or the model needs the whole budget. It does not wait. |

The budget is a target for waiting and not a guarantee. A backlog, a busy CPU
or one slow inference can exceed it. If all calls send in the same instant,
the last batch of each burst waits for nobody and only gets slower. Then use
`max_wait_us=0`. On Windows a wait can last up to about 16 ms, the step of the
system timer.

`koetaba serve` has the same option as `--latency-budget-ms`, and Rust has
`WorkerConfig::latency_budget`. Compare it with fixed waits on your machine:

```sh
koetaba benchmark --calls 1,16,64 --policies ready,wait1000us,wait3000us,budget10ms
```

In [short trials on two machines](benchmarks.md#fixed-waits-and-latency-budgets)
a budget gave a lone call its score 2 to 3 ms sooner than a fixed 3 ms wait, and
cost about the same CPU time from 32 calls. With 8 and 16 calls a budget of
10 ms saved a little more CPU time and made the reply p99 6 ms longer.

| Your load | Start with |
| --- | --- |
| Few calls, or latency matters most | No wait, the default |
| Many calls at all times | A fixed `max_wait_us`, which is easier to predict |
| Sometimes one call, sometimes many | A budget. Measure 5 ms before 10 ms. |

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
