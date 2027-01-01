# Share Silero VAD inference across Pipecat calls

If 64 concurrent pipelines each create a `SileroVADAnalyzer`, they can each
load an ONNX Runtime session. Koetaba's `VadPool` shares inference and model
weights on one event loop. Each call still needs its own analyzer for audio
buffering, recurrent state and speech start/stop decisions.

## Replace the analyzer factory

Keep the pool alive until every call task finishes. Pass the factory itself
when the application creates the analyzers. A single analyzer reused across
calls would mix their history.

```diff
-from pipecat.audio.vad.silero import SileroVADAnalyzer
+from koetaba import VadPool

-return await serve(pcm, SileroVADAnalyzer)
+with VadPool() as pool:
+    return await serve(pcm, pool.analyzer)
```

For an application that constructs each pipeline directly, keep its
`VADParams` and change the per-call constructor inside the shared pool:

```diff
-vad = VADProcessor(vad_analyzer=SileroVADAnalyzer(params=params))
+vad = VADProcessor(vad_analyzer=pool.analyzer(params=params))
```

[Run both versions on speech and silence](../examples/pipecat/README.md).
Check the sample counts and ordered events before measuring performance.
For independent processes, [compare a local worker](shared-worker.md) instead.

## Run a comparison

See the [setup and decision guide](adoption.md). Use the disposable environment described there.

```sh
koetaba benchmark --calls 1,16,32 --json memory.json --html memory.html
```

Compare peaks at 16 and 32 calls for the same implementation. Divide the difference by 16 to estimate incremental memory per call over that interval. Compare like metrics. Summing RSS across forked jobs can count shared pages twice. Use [process-tree PSS](livekit-memory.md) on Linux.

## When to stop

If peak data is missing, measure externally before claiming savings. Restore stock if peak memory exceeds your cap. Check stream cleanup after hangup with [pool metrics](metrics.md).

[Migration and rollback checklist](adoption.md#migrate-and-revert)
