# Get the runtime and the model

Koetaba bundles neither ONNX Runtime nor the Silero model. Both run inside
your process, so download them from the sources below and never let a
caller choose either path.

## With Pipecat

[Install the local wheel](../examples/pipecat/README.md#test-a-wheel-built-from-source) with the `pipecat` extra to get both. `VadPool()` uses the model
in the Pipecat package and the library in the ONNX Runtime wheel.

## With Python only

Build the wheel as above. In a fresh environment with pip, run the following
from the repository root. `VadPool` finds the library in the ONNX Runtime wheel
without importing it.

```sh
python -m pip install target/pipecat-dist/koetaba-*.whl "onnxruntime>=1.24.3,<2"
curl -fLO https://raw.githubusercontent.com/snakers4/silero-vad/v6.2.3/src/silero_vad/data/silero_vad.onnx
python -m koetaba --model silero_vad.onnx
```

## With Rust, Go or your own runtime

Download the shared library for your platform from the
[ONNX Runtime releases](https://github.com/microsoft/onnxruntime/releases)
and the model as above. For example, on Linux x86_64:

```sh
curl -fL https://github.com/microsoft/onnxruntime/releases/download/v1.32.0/onnxruntime-linux-x64-1.32.0.tgz | tar xz
export ORT_LIBRARY="$PWD/onnxruntime-linux-x64-1.32.0/lib/libonnxruntime.so"
export SILERO_MODEL="$PWD/silero_vad.onnx"
```

The first pool or worker selects the library for the whole process. Closing
it does not unload the library. Use a separate process for another version.

## Tested versions

ONNX Runtime 1.24.3, 1.24.4 and 1.32.0. Older versions do not load.

With each model below, scores from shared streams were identical to scores
from a separate ONNX Runtime session per stream.

| Silero release | SHA-256 of `silero_vad.onnx` |
| --- | --- |
| v5.1.2 | `2623a2953f6ff3d2c1e61740c6cdb7168133479b267dfef114a4a3cc5bdd788f` |
| v6.0 | `597d30b3ec076608d059477bb14cfeffdf951bf5cae370d38f65d33bbfe82004` |
| v6.2.3, also shipped by Pipecat 1.19.0 | `1a153a22f4509e292a94e67d6f9b85e8deb25b4988682b7e174c65279d8788e3` |
| v6.3 | `f6f4407b41e05e277e7f5cfd9b9ae957b1dfe763c6076a934734c0b448e09b31` |

Models can score the same audio differently. Check your speech thresholds
after changing the model. The Silero model is
[MIT licensed](https://github.com/snakers4/silero-vad/blob/master/LICENSE).

## Optional matrix model

For Silero v6.2.3, the [offline converter](../tools/matrix/convert.py) can
group short convolutions across streams into FP32 matrix multiplications.
It keeps a separate history for each stream. The regular model remains
the default. Speed and numerical agreement can depend on the CPU and
ONNX Runtime build.

From a Koetaba checkout, prepare the model once, outside the call path.
Use the v6.2.3 file above. The destination must be a new file.

```sh
uv run --no-project --python 3.13 --with-requirements tools/matrix/requirements.txt \
  python tools/matrix/convert.py silero_vad.onnx matrix.onnx
```

The converter checks the source checksum, then compares scores and
recurrent state at batch sizes 1 through 8 against the original running
one stream at a time. It writes the model only if those checks pass.
The converter's Python dependencies are only needed during preparation.

To try the conversion first, run `mise run matrix` in a development checkout.
It builds a temporary model from Pipecat's bundled file, checks it against
the Rust worker and stock Pipecat, then deletes it. Use the converter above
to keep a file for your application.

Check the actual file on the target CPU before switching an application.
The following commands require the development tools and speech fixture
used by the Pipecat tests.

```sh
mise run speech
mise run bindings
benchmarks/pipecat/.venv/bin/python tools/matrix/check.py silero_vad.onnx matrix.onnx
```

This checks the Rust worker against the source and compares speech
decisions and resets with stock Pipecat. Select the checked model once,
when your service starts. Keep the pool, worker or detector on reconnect.

| Integration | Where to pass the checked file |
| --- | --- |
| Python and Pipecat | `VadPool(model_path="matrix.onnx")` |
| Rust | `WorkerConfig::new(runtime, "matrix.onnx")` |
| [Go SDK](../bindings/go/README.md) | `koetaba.NewWorker(runtime, modelPath, streams)` |
| [LiveKit Go adapter](../integrations/livekit-go/README.md) | `livekitvad.New(runtime, modelPath, slots)` |

In Go, set `modelPath` to the trusted absolute path of `matrix.onnx`.
Keep the runtime path and stream count unchanged. Compare CPU time,
completed windows and reply p99 on your workload. Use the original model
if a check fails or performance drops. See the
[eight-stream comparison](benchmarks.md#matrix-model-on-eight-streams)
for an example of how much the surrounding pipeline affects the result.

## Telemetry

Koetaba makes no network requests and turns ONNX Runtime telemetry off.
Official ONNX Runtime builds [report usage to Microsoft by default](https://github.com/microsoft/onnxruntime/blob/main/docs/Privacy.md)
and can send one initialization event before any library can turn it off.
Set `ORT_DISABLE_TELEMETRY=1` before the process starts to stop that too.
