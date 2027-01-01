# Scale Silero VAD to 100+ concurrent calls

Count streams per process at peak and during quiet periods. At 16 kHz a 512-sample window spans 32 ms. With 128 continuous calls about 4,000 windows arrive per second. Synchronized arrivals can stress a queue even at low average utilization.

## Run a comparison

See the [setup and decision guide](adoption.md). Use the disposable environment described there.

```sh
koetaba benchmark --calls 32,64,128 --json capacity.json
```

Use a spare host with enough memory for the stock baseline. Start at 32, then increase load. Check completed windows and tail latency. The [one-hour replay](benchmarks.md) measures one workload. A short trial cannot certify service capacity.

## When to stop

Stop at the first missed deadline or dropped window. Return to the last verified limit and test [turnover and reconnects](../benchmarks/pipecat/DEDICATED.md) before raising it.

[Migration and rollback checklist](adoption.md#migrate-and-revert)
