# ![Koetaba](https://raw.githubusercontent.com/ynishimura/koetaba/main/docs/assets/banner.svg)

Koetaba batches CPU Silero VAD inference across concurrent Pipecat calls.
Instead of loading one ONNX Runtime session per `SileroVADAnalyzer`, use a shared
`VadPool` with independent per-stream state. Create one analyzer for every call.
You can also score PCM directly from asyncio.

[Compare both pipelines](https://github.com/ynishimura/koetaba/tree/main/examples/pipecat)
or run `koetaba benchmark --calls 8,32 --json result.json` after installation.
The [one-hour replay](https://github.com/ynishimura/koetaba/blob/main/docs/benchmarks.md)
below used four processes and up to 3 ms of batch wait. Check reply latency on your own workload.

![Server cost of 128 calls for one hour. Average CPU use: Pipecat's analyzer 3.2 cores, Koetaba 1.3. Peak memory: 2,726 MiB and 618 MiB. Reply time at the 99th percentile: 4.6 ms and 6.8 ms.](https://raw.githubusercontent.com/ynishimura/koetaba/main/docs/assets/results.svg)

## Install

```sh
python -m pip install "koetaba[pipecat]"
python -m koetaba
```

The second command scores generated silence on two streams. Look for `OK`.
With CPython 3.11 to 3.14 on Linux, Windows x86_64 or macOS 14+ on Apple
silicon, you need no compiler. See [compatibility](https://github.com/ynishimura/koetaba/blob/main/README.md#compatibility)
for other systems.

Without Pipecat, install `koetaba` with ONNX Runtime, [download the Silero model](https://github.com/ynishimura/koetaba/blob/main/docs/models.md#with-python-only)
and run `python -m koetaba --model silero_vad.onnx`.

For CPU-bound workloads you can [convert and check Silero v6.2.3 offline](https://github.com/ynishimura/koetaba/blob/main/docs/models.md#optional-matrix-model).
Pass the resulting file to `VadPool(model_path="matrix.onnx")` when you
create the pool. Pipecat's bundled model remains the default.

## Use it with Pipecat

```python
import asyncio
from koetaba import VadPool

async def main():
    with VadPool() as pool:
        call = pool.analyzer()  # one per call
        try:
            state = await call.analyze_audio(bytes(1024))
            print(state.name)  # QUIET
        finally:
            await call.cleanup()

asyncio.run(main())
```

Create one pool per running event loop, and a new analyzer for every call,
reconnect or cancelled score. Pass `pool.analyzer()` to `VADProcessor` in
place of `SileroVADAnalyzer()`.

## Use it without a framework

```python
import asyncio
from koetaba import VadPool

async def main():
    with VadPool(model_path="silero_vad.onnx") as pool:
        call = pool.stream()
        print(await call.score(bytes(1024)))  # speech probability

asyncio.run(main())
```

Each window is 32 ms of 16 kHz mono PCM16LE, 512 samples or 1,024 bytes.
With `VadPool(sample_rate=8000)` it is 256 samples or 512 bytes.

## Compatibility

- CPython 3.11 or newer, ONNX Runtime 1.24 or newer, Pipecat 1.13 to 1.19
- Wheels for Linux x86_64 and ARM64 (glibc 2.28), macOS on Apple silicon,
  and Windows x86_64 and ARM64

Koetaba makes no network requests and turns ONNX Runtime telemetry off.

## Learn more

- [Documentation](https://github.com/ynishimura/koetaba/blob/main/README.md#documentation)
- [Errors, monitoring and stream lifecycle](https://github.com/ynishimura/koetaba/blob/main/docs/guide.md)
- [Prometheus and OpenTelemetry metrics](https://github.com/ynishimura/koetaba/blob/main/docs/metrics.md)
- [Python API](https://github.com/ynishimura/koetaba/blob/main/docs/api.md)
- [Benchmark results and their limits](https://github.com/ynishimura/koetaba/blob/main/docs/benchmarks.md)
- [Changelog](https://github.com/ynishimura/koetaba/blob/main/CHANGELOG.md)

Koetaba is MIT licensed. It is not affiliated with Silero, Pipecat or
Microsoft.
