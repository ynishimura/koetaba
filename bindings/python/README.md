# ![Koetaba](https://raw.githubusercontent.com/ynishimura/koetaba/main/docs/assets/banner.svg)

Koetaba runs Silero voice activity detection for many concurrent calls on
one ONNX Runtime CPU session. Each call keeps its own audio history and
model state. Share a pool across Pipecat pipelines, or score PCM directly
from asyncio.

![Server cost of 128 calls for one hour. Average CPU use: Pipecat's analyzer 4.2 cores, Koetaba 1.8. Peak memory: 2,832 MiB and 668 MiB. Reply time at the 99th percentile: 8.0 ms and 7.4 ms.](https://raw.githubusercontent.com/ynishimura/koetaba/main/docs/assets/results.svg)

## Install

Try the source alpha from any directory with [uv](https://docs.astral.sh/uv/),
Git and [Rust 1.92+](https://rustup.rs/). This isolated check scores generated
silence on two streams. Look for `OK`.

```sh
uv run --no-project --isolated --python 3.13 --with "koetaba[pipecat] @ git+https://github.com/ynishimura/koetaba.git#subdirectory=bindings/python" python -m koetaba
```

To keep Koetaba in a CPython 3.11–3.14 virtual environment, activate it
and run these commands with the same Git and Rust prerequisites.

```sh
python -m pip install "koetaba[pipecat] @ git+https://github.com/ynishimura/koetaba.git#subdirectory=bindings/python"
python -m koetaba
```

For Python without Pipecat, [build a local wheel](https://github.com/ynishimura/koetaba/blob/main/examples/pipecat/README.md#test-a-wheel-built-from-source), install ONNX Runtime and
[download the Silero model](https://github.com/ynishimura/koetaba/blob/main/docs/models.md).
Then run `python -m koetaba --model silero_vad.onnx`.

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
