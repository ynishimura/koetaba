# Python API

```python
import koetaba

print(koetaba.__version__)
```

The package ships type stubs. The [guide](guide.md) shows how the pieces fit
together. See the [Rust API](../src/lib.rs) or run `cargo doc --locked -p koetaba --no-deps --open`.

For the optional `koetaba.metrics` API (`PoolMonitor`, `PrometheusCollector`
and `register_opentelemetry`) and the SDK bridge `koetaba.otel.PoolMetricProducer`,
see [metrics](metrics.md).

## VadPool

```text
VadPool(*, model_path=None, runtime_path=None, max_batch_size=8, max_wait_us=0, use_reader=True, telemetry=False)
```

One model session and one worker thread, shared by any number of calls.
Create it inside a running event loop and use it only from that loop. It is
a context manager that closes the pool on exit.

| Parameter | Meaning |
| --- | --- |
| `model_path` | Silero ONNX file. By default, the model inside the installed Pipecat package. |
| `runtime_path` | ONNX Runtime shared library. By default, the library inside the installed `onnxruntime` wheel. |
| `max_batch_size` | Calls per inference, from 1 to 8. |
| `max_wait_us` | Longest time in microseconds that a window waits for others. |
| `telemetry` | Enable per-window queue, inference and delivery histograms. Disabled by default. |
| `use_reader` | Receive scores through a file descriptor where the loop supports it. `False` always uses a callback. |

| Member | Meaning |
| --- | --- |
| `analyzer(*, params=None)` | A new `SharedVADAnalyzer` for one Pipecat call. `params` is Pipecat's `VADParams`. |
| `stream()` | A new `VadStream` for one call without a framework. |
| `stats()` | A `PoolStats` snapshot. |
| `close()` | Stop the worker. Scores still waiting raise `PoolClosed`. Raises `RuntimeError` if the worker crashed or does not stop within five seconds. Calling it again does nothing. |
| `loop` | The event loop that owns the pool. |
| `batches`, `windows` | The same counts as in `PoolStats`. |

## VadStream

`await stream.score(pcm)` returns the speech probability, from 0 to 1, of
exactly 32 ms of 16 kHz mono PCM16LE. That is 512 samples or 1,024 bytes.
Concurrent calls to one stream run in order. After a cancelled score the
stream raises `StreamClosed`, because the model may already have advanced.

## SharedVADAnalyzer

A Pipecat `VADAnalyzer`. Pass it wherever you passed `SileroVADAnalyzer()`.
Create it with `pool.analyzer()`, use it for one call and
`await analyzer.cleanup()` at hangup. It accepts chunks of any length and
requires a sample rate of 16,000 Hz.

The read-only property `analyzer.closed` becomes true after cleanup, pool
shutdown or [failure](guide.md#when-the-worker-fails), cancellation during scoring or failure partway through a chunk.
See [retrying a chunk](guide.md#errors) before resubmitting audio.

## PoolStats

A named tuple with `closed`, `running`, `inflight`, `queued`, `queue_full`,
`succeeded`, `inference_errors`, `cancelled`, `batches`, `windows`,
`active_streams`, `accepted` and `resets`. The
guide explains [each field](guide.md#monitor-a-pool).

## Exceptions

`QueueFull`, `StreamClosed`, `PoolClosed` and `InferenceError` extend
`RuntimeError`. The guide lists [what to do](guide.md#errors) for each.

## Command line

`python -m koetaba` scores generated silence on two streams and prints `OK`.

| Option | Meaning |
| --- | --- |
| `--model PATH` | Silero ONNX file. Needed without the `pipecat` extra. |
| `--runtime PATH` | ONNX Runtime shared library. |
| `--version` | Print the installed version. |
