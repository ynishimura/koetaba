# Measure Silero VAD memory per call

A model session per call can make memory grow with concurrency. A pool shares weights and work buffers while keeping recurrent state per stream. Audio queues and the rest of the application still grow.

## Run a comparison

See the [setup and decision guide](adoption.md). Use the disposable environment described there.

```sh
koetaba benchmark --calls 1,16,32 --json memory.json --html memory.html
```

Compare peaks at 16 and 32 calls for the same implementation. Divide the difference by 16 to estimate incremental memory per call over that interval. Compare like metrics. Summing RSS across forked jobs can count shared pages twice. Use [process-tree PSS](livekit-memory.md) on Linux.

## When to stop

If peak data is missing, measure externally before claiming savings. Restore stock if peak memory exceeds your cap. Check stream cleanup after hangup with [pool metrics](metrics.md).

[Migration and rollback checklist](adoption.md#migrate-and-revert)
