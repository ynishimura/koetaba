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

`koetaba.shared` has `serve` and `RemotePool`, which
[share one worker between processes](shared-worker.md).

## VadPool

```text
VadPool(*, model_path=None, runtime_path=None, sample_rate=16000, max_batch_size=8, max_wait_us=0, latency_budget_ms=None, use_reader=True, telemetry=False, backend="onnxruntime")
```

One model session and one worker thread, shared by any number of calls.
Create it inside a running event loop and use it only from that loop. It is
a context manager that closes the pool on exit.

| Parameter | Meaning |
| --- | --- |
| `model_path` | Silero ONNX file. By default, the model inside the installed Pipecat package. |
| `runtime_path` | ONNX Runtime shared library. By default, the library inside the installed `onnxruntime` wheel. |
| `sample_rate` | Rate of every call in this pool, 16000 or, from version 0.1.1, 8000. See [8 kHz](models.md#8-khz-audio). |
| `max_batch_size` | Calls per inference, from 1 to 8. Without effect in a native pool that does not wait. |
| `max_wait_us` | Longest time in microseconds that a window waits for others. |
| `latency_budget_ms` | From version 0.1.1. Up to 32. The pool [chooses the wait](tuning.md#let-the-pool-choose) from the recent load, so that waiting and inference usually stay within this time. Not together with `max_wait_us`. |
| `telemetry` | Enable per-window queue, inference and delivery histograms. Disabled by default. |
| `backend` | Unreleased, experimental. `"native"` computes the scores [without ONNX Runtime](models.md#native-backend), on the thread of the event loop unless the pool waits for other calls. It does not accept `runtime_path`. |
| `use_reader` | Receive scores through a file descriptor where the loop supports it. `False` always uses a callback. |

| Member | Meaning |
| --- | --- |
| `analyzer(*, params=None)` | A new `SharedVADAnalyzer` for one Pipecat call. `params` is Pipecat's `VADParams`. |
| `stream()` | A new `VadStream` for one call without a framework. |
| `stats()` | A `PoolStats` snapshot. |
| `close()` | Stop the worker. Scores still waiting raise `PoolClosed`. Raises `RuntimeError` if the worker crashed or does not stop within five seconds. Calling it again does nothing. |
| `sample_rate` | The rate that the pool was created with. |
| `loop` | The event loop that owns the pool. |
| `batches`, `windows` | The same counts as in `PoolStats`. |

## VadStream

`await stream.score(pcm)` returns the speech probability, from 0 to 1, of
exactly 32 ms of mono PCM16LE. That is 512 samples or 1,024 bytes at
16 kHz, and 256 samples or 512 bytes at 8 kHz.
Concurrent calls to one stream run in order. After a cancelled score the
stream raises `StreamClosed`, because the model may already have advanced.

## SharedVADAnalyzer

A Pipecat `VADAnalyzer`. Pass it wherever you passed `SileroVADAnalyzer()`.
Create it with `pool.analyzer()`, use it for one call and
`await analyzer.cleanup()` at hangup. It accepts chunks of any length and
requires the sample rate of its pool.

The read-only property `analyzer.closed` becomes true after cleanup, pool
shutdown or [failure](guide.md#when-the-worker-fails), cancellation during scoring or failure partway through a chunk.
See [retrying a chunk](guide.md#errors) before resubmitting audio.

## PoolStats

A named tuple with `closed`, `running`, `inflight`, `queued`, `queue_full`,
`succeeded`, `inference_errors`, `cancelled`, `batches`, `windows`,
`active_streams`, `accepted`, `resets`, `batch_target`, `batch_wait_us` and
`batch_reason`. The guide explains [each field](guide.md#monitor-a-pool).

`BatchReason` names the values of `batch_reason`: `FIXED`, `LEARNING`,
`SPARSE`, `COLLECTING` and `LATE`. The [tuning guide](tuning.md#let-the-pool-choose)
explains them.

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

From version 0.1.1, `koetaba` is also a command, and `koetaba doctor` explains
an installation that does not work. It checks the packages, the runtime and
the model, then scores silence in another process. It stays offline, installs
nothing and prints no directory names, so you can paste its output in a report.

```console
$ koetaba doctor --runtime libonnxruntime.so
failed    runtime        libonnxruntime.so is for Linux x86_64, not Linux arm64
                         Run python -m pip install "onnxruntime>=1.24.3,<2", or pass --runtime
```

`koetaba serve SOCKET` runs a [worker for other processes](shared-worker.md),
and `koetaba status SOCKET` shows [its load](shared-worker.md#watch-the-load).
`koetaba benchmark` [compares Koetaba with stock Pipecat](benchmarks.md#compare-on-your-machine)
on your machine, or [detectors for LiveKit Agents jobs](benchmarks.md#livekit-agents-jobs).

`koetaba doctor` accepts `--model` and `--runtime`. The exit status is 1 when a check fails.
With `--json` it prints an object with `schema`, `ok` and `checks`. Each check
has these fields.

| Field | Meaning |
| --- | --- |
| `id` | `python`, `package`, `pipecat`, `prometheus`, `opentelemetry`, `runtime`, `model` or `inference` |
| `status` | `ok`, `optional` for an extra that is not installed, `warning` for an unsupported one that this check did not need, `failed` or `skipped` |
| `detail`, `fix` | Text for people. It can change between versions. |
