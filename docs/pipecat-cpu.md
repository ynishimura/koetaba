# Reduce Pipecat CPU time

When each call creates a Silero session, concurrent windows compete for CPU. Profile VAD separately from resampling, transport and transcription. If those dominate, pooling VAD will have little effect.

## Run a comparison

See the [setup and decision guide](adoption.md). Use the disposable environment described there.

```sh
koetaba benchmark --calls 1,8,32 --policies ready,wait1000us --json cpu.json
```

Compare zero wait with a 1 ms batching window. A wait can reduce CPU time and still miss a reply deadline. Compare the same process counts and inspect each round. In the [128-call replay](benchmarks.md), a different 3 ms wait raised reply p99 from 4.6 to 6.8 ms.

## When to stop

Keep the current factory at loads with no consistent gain. For winning loads try [one pool per event loop](guide.md#pipecat) on a test branch.

[Migration and rollback checklist](adoption.md#migrate-and-revert)
