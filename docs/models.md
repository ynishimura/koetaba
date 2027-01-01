# Get the runtime and the model

Koetaba bundles neither ONNX Runtime nor the Silero model. Both run inside
your process, so download them from the sources below and never let a
caller choose either path.

## With Pipecat

`python -m pip install "koetaba[pipecat]"` installs both. `VadPool()` uses the
model in the Pipecat package and the library in the ONNX Runtime wheel.

## With Python only

`VadPool` finds the library in the ONNX Runtime wheel without importing it.
Download the model yourself.

```sh
python -m pip install koetaba "onnxruntime>=1.24.3,<2"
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

## 8 kHz audio

From version 0.1.1 a pool can score telephone audio without converting it to
16 kHz. The default stays 16 kHz.

```python
import asyncio

from koetaba import VadPool


async def main():
    with VadPool(sample_rate=8000) as pool:
        call = pool.stream()
        print(await call.score(bytes(512)))  # 32 ms, 256 samples


asyncio.run(main())
```

Every call in a pool has the same rate. One process can have a pool for each.
Decode mu-law or A-law to PCM16LE first.

| API | How to use 8 kHz |
| --- | --- |
| `VadPool`, `VadStream` | `VadPool(sample_rate=8000)` |
| Pipecat | The same pool, and `PipelineParams(audio_in_sample_rate=8000)`. Pipecat then no longer converts the call. |
| Shared worker | `koetaba serve --sample-rate 8000` and `RemotePool(path, sample_rate=8000)` |
| Rust | `WorkerConfig::sample_rate` and `PcmFramer::new_8khz()` |
| Go SDK, LiveKit adapters | Not supported. Convert to 16 kHz. |

| Model | 8 kHz |
| --- | --- |
| The four releases above | Yes. Scores were identical to a separate ONNX Runtime session per stream at 8 kHz, and with Pipecat's model also every speech state and reset. |
| [Matrix model](#optional-matrix-model) | Yes, but only its 16 kHz part is converted, so it brings nothing here. |
| `silero_vad_16k_op15.onnx`, `silero_vad_half.onnx` | No. The pool raises `ValueError` when it starts. |

Keep 16 kHz if the audio already has that rate. Pipecat's telephony serializers
convert calls to the pipeline's rate, and speech recognition hears the same
audio. Converting it back for the detector gains nothing.

Silero has a separate network for each rate, so scores differ and a few
decisions change. With the same telephone calls at both rates:

| 16 calls of 15 seconds, five rounds, Apple M2 Max | Converted to 16 kHz | At 8 kHz |
| --- | ---: | ---: |
| Server CPU, stock Pipecat | 8.06 s | 7.50 s |
| Server CPU, Koetaba | 6.77 s | 5.78 s |
| Speech confirmed, median | | 20 ms earlier |
| Speech ended, median | | 40 ms later |

The machine had other work, so take the CPU times as a comparison only. In
these generated calls both rates found the same utterances. Across nine
synthetic voices with noise, echo and packet loss, 16 kHz confirmed speech 204
times. 8 kHz did not confirm 16 of these and confirmed 13 others. Neither
reacted to silence, noise or a ringback tone alone. Replay your own calls
before you change the rate of a service, and check your thresholds.

`benchmarks/pipecat/telephone.py --compare` and `--voices` repeat both
comparisons in a development checkout.

## Native backend

Experimental and not in a release yet. Koetaba can run Silero with its own Rust
code. It reads the weights from the same `silero_vad.onnx`, needs no ONNX Runtime
and supports both sample rates. ONNX Runtime stays the default.

```python
import asyncio

from koetaba import VadPool


async def main():
    with VadPool(backend="native") as pool:
        call = pool.stream()
        print(await call.score(bytes(1024)))


asyncio.run(main())
```

| API | How to select it |
| --- | --- |
| `VadPool`, Pipecat, LiveKit Agents | `VadPool(backend="native")`, with `model_path` if Pipecat is not installed |
| Shared worker | `koetaba serve --backend native`. Clients need no change. |
| Rust | `WorkerConfig::native(model)` |
| Go SDK, LiveKit Go adapter | Not supported. |

Leave `max_wait_us` and `latency_budget_ms` unset. The pool then scores each window
[on the thread of the event loop](how-it-works.md#without-onnx-runtime), which costs
less than a batch. `max_batch_size` has no effect there, and nothing waits, so
`queued`, `inflight` and the queue and delivery histograms stay at zero. In Rust,
call `Stream::score` instead of `submit`.

It is tested with the four releases above. The pool raises `ValueError` when it
starts if the file does not hold Silero's own network for the chosen rate, for
example with the matrix model at 16 kHz. It cannot tell whether a future
release changed more than the weights, so compare that with ONNX Runtime first.

Scores are close to those of ONNX Runtime but not identical. Over 127,840
windows of speech, noise, silence and test tones, no window fell on the other
side of a threshold of 0.35, 0.5 or 0.7. The largest difference was 0.00003 with
v6.2.3 and 0.0002 with v6.3. Speech decisions were the same as those of stock Pipecat
in all our [checks](benchmarks.md#native-backend). These use generated speech, so
replay your own calls before you switch.

A call's score does not depend on the batch. It can differ in the last digits
between a processor with AVX2 and FMA, one without, and ARM64.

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
From version 0.1.1 the `koetaba` commands set it themselves.
