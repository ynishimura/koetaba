# Compare Pipecat SileroVADAnalyzer alternatives

For a few calls start with the built-in analyzer. If many calls share a loop, compare a shared pool. For transcription or semantic end-of-turn detection evaluate a separate component. A speech probability alone cannot answer those questions.

## Run a comparison

See the [setup and decision guide](adoption.md). Use the disposable environment described there.

```sh
koetaba benchmark --calls 1,8,32 --policies single,ready --json alternatives.json
```

The single policy caps the batch at one. Comparing it with ready helps isolate batching from other implementation differences. Keep stock as a third baseline. Check threshold, start and stop settings on [both pipelines](../examples/pipecat/README.md).

## When to stop

If event order, sample counts or durations change, switch back to SileroVADAnalyzer and investigate before accepting a CPU improvement.

[Migration and rollback checklist](adoption.md#migrate-and-revert)
