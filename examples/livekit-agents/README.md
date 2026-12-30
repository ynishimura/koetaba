# Koetaba VAD for LiveKit Agents

Use [KoetabaVAD](src/livekit/plugins/koetaba/vad.py) in a Python
`AgentSession`. Koetaba maintains this optional plugin independently of
LiveKit. Its wheel leaves the base Koetaba installation and the
[RTC listener](../livekit/README.md) unchanged. The plugin supports Python
3.13 with LiveKit Agents 1.9.6 (RTC 1.2.1) and 1.9.7 (RTC 1.3.0).
The development lock uses 1.9.7.

**One process per job?** On Linux try the
[shared SDK worker](SHARED_SDK.md) to keep inference off the room loops.
It uses the bundled Silero model in a separate process by default.
For [1–16 jobs](SMALL.md), the AgentServer parent can host the worker
on a thread, saving the cost of a separate interpreter. To keep the
socket even at one job, [LoopSileroWorker](FIRST.md) runs predictions
on the parent's event loop. For one call per job you can also [score directly on the job loop](#reuse-the-bundled-model).
For per-job ONNX sessions, [run one ONNX worker for the host](#share-a-worker-across-jobs).
Compare the [matched job settings](MATCHED.md), the
[Linux built-in and plugin baselines](LINUX.md) or the
[macOS plugin results](JOBS.md) for memory, CPU, latency and speech decisions.

[Matched one-job trials](EQUAL.md) compare continuous input and explicit
VAD resets with identical CPU budgets, model preload and heap settings.
A reset discards model context. Only use it for an actual segment boundary.
The [streaming comparison](STREAMING.md) includes long utterances and
up to 64 jobs. The [short-turn replay](SHORT.md) checks repeated speech
in a single continuous call with the lighter worker and job imports.

## Reuse the bundled model

For one real-time stream per job, install the plugin from this checkout
without the Silero extra. Keep the SDK's Linux model preload and your
current event loop. Use the same error callback as for a shared worker.

```python
from livekit.agents import AgentSession
from livekit.plugins.koetaba import KoetabaVAD


def make_session(on_error):
    return AgentSession(vad=KoetabaVAD.inline(on_error=on_error))
```

Koetaba groups the packets into 32 ms windows. Each stream owns a
`livekit.local_inference.VAD` with its own recurrent state. The SDK can
share read-only weights through the Linux forkserver. This path needs
no ONNX session, socket, worker or inference thread in the job.

The event loop yields between windows. **One synchronous prediction
can still delay other tasks in the same job.** Check publisher and
event p99 on your hardware. For multiple active streams per process,
bursty input or isolation from model stalls, use a worker. Omit the
`vad` argument on new sessions to go back to the SDK default.

## Install in an existing application

The plugin targets Koetaba 0.1.x. Before its first PyPI upload, install
from a checkout of this revision in a Python 3.13 environment. From the
repository root, run the following commands.

```sh
python -m pip install './examples/livekit-agents[silero]'
python -I -m livekit.plugins.koetaba
```

After the first upload, the equivalent registry install is
`python -m pip install 'koetaba-livekit-agents[silero]'`.
The extra provides ONNX Runtime and the model from the LiveKit Silero
wheel. The check processes 32 ms of silence without a room or credentials.
Use `with silero_pool() as pool:` inside your event loop, importing
`silero_pool` from `livekit.plugins.koetaba`. See the [complete session
example](PYPI.md#use-in-a-session).

If the application already supplies a pool, omit `[silero]`. The plugin
installs the base Koetaba package and LiveKit Agents. It never downloads
models at runtime. Installing Koetaba alone does not install LiveKit.
For a custom local pool, supply trusted ONNX Runtime and Silero model paths
as shown [below](#add-to-a-session). To test a local base wheel too, use
`uv pip install /path/to/koetaba-*.whl /path/to/koetaba_livekit_agents-*.whl`.

To migrate an earlier checkout, change the import to
`from livekit.plugins.koetaba import KoetabaVAD`. The plugin registers
itself with LiveKit when imported on the main thread.

## Build the wheels

From the repository root, build the platform-specific Koetaba wheel with
stable Rust and the Python plugin with uv. Skip `scripts/package` if you
already have a matching Koetaba wheel.

```sh
dist="$PWD/target/agent-wheels"
./scripts/package "$dist"
uv build --wheel --out-dir "$dist" examples/livekit-agents
```

## Try it locally

After building the wheels, use a separate test environment with locked
dependencies. The benchmark environment supplies the native ONNX Runtime
library and the Silero model. The first run downloads dependencies. Generating speech
needs ffmpeg and either the Kyoko voice on macOS or espeak-ng on Linux.
The speech step reuses existing benchmark fixtures.

```sh
bench="$PWD/benchmarks/pipecat"
uv sync --locked --project "$bench"
./scripts/ci speech
site="$bench/.venv/lib/python3.13/site-packages"
export ORT_LIBRARY=$(echo "$site"/onnxruntime/capi/libonnxruntime.*)
export SILERO_MODEL="$site/pipecat/audio/vad/data/silero_vad.onnx"
venv="$PWD/target/agent-venv"
UV_PROJECT_ENVIRONMENT="$venv" uv sync --locked --no-install-project --no-install-package koetaba --project examples/livekit-agents
uv pip install --no-index --no-deps --python "$venv/bin/python" "$dist"/koetaba-*.whl "$dist"/koetaba_livekit_agents-*.whl
uv pip check --python "$venv/bin/python"
"$venv/bin/python" -I examples/livekit-agents/check.py
```

[check.py](check.py) feeds a synthetic track through a real `AgentSession`
and checks that the user state changes to speaking and back to listening.
It also compares simultaneous 16 and 48 kHz streams with independent
Koetaba scores. The session runs locally with manual turn handling and
recording disabled. No room, microphone, LLM or API key is needed.

For a real WebRTC track, run the [local room check](../livekit-go/LOOPBACK.md).
It also exercises [AgentSession room input](check_room.py) with synthetic
speech and a disposable LiveKit server.

## Compare with the LiveKit Silero plugin

To migrate an application using the default decision policy in
`livekit-plugins-silero` 1.9.7, use
`KoetabaVAD.silero_defaults(pool, on_error=failed)` in the example below.
This opts into the stock thresholds (0.5 and 0.35), minimum speech and
silence durations (0.05 and 0.55 seconds), exponential smoothing and
quick resampling. As in the official plugin, inference events report
raw speech and silence counters from the preceding window. Published
silence tracks the non-speaking state, including the onset until speech
starts. The ordinary constructor retains Koetaba's defaults.
Both modes exclude trailing silence from the reported speech duration.

The [comparison](compare_silero.py) uses the two local wheels
and the speech fixture prepared above. Install the reference plugin
in its own environment. The base installation does not need it.

```sh
compare="$PWD/target/agents-compare"
uv venv --python 3.13 "$compare"
uv pip install --python "$compare/bin/python" "$dist"/koetaba-*.whl \
  "$dist"/koetaba_livekit_agents-*.whl livekit-plugins-silero==1.9.7 onnxruntime==1.32.0
"$compare/bin/python" -I examples/livekit-agents/compare_silero.py
```

The script runs the official plugin and Koetaba in separate processes
using the same model from the official wheel. It verifies identical
incoming PCM at 16 and 48 kHz for speech and silence. JSON includes
per-window speaking disagreements, start and end positions in 16 kHz
samples and the largest absolute probability difference for both modes.
A difference in window count fails the check. The opt-in policy must
match decisions, transition positions, event order and all four speech
and silence durations (rounded to microseconds) at both rates. LiveKit's
resampler adds random dither, so on borderline windows even two official
detectors can report different durations for the same 48 kHz speech. The
`speech_48000_exact` case gives both hosts the same samples without
dither, and durations at that rate are required there. At 16 kHz
the default command requires probabilities to agree within 0.00001.
LiveKit divides PCM by 32,767 and Koetaba by 32,768. On some inputs this
alone exceeds that tolerance. The package matrix uses `--check-scales` to
compare each implementation to independent Silero inference with its own
divisor at the same 0.00001 tolerance. It reports the direct difference
and still requires identical events, decisions and durations.
At 48 kHz the dither also changes the probabilities between runs. The
script reports the same tolerance check for that rate without requiring
it to pass.

With the local Kyoko fixture on macOS arm64 the opt-in policy matched
all 290 speaking flags, transitions and durations. Accuracy on human
conversations remains untested. Koetaba retains its own 16 kHz event
audio, history limit, padding and flush semantics.

## Check both supported Agents versions

After the wheel build and local fixture setup above, run the optional
[version check](check_matrix.sh) from the repository root with
`ORT_LIBRARY` and `SILERO_MODEL` still exported.

```sh
sh examples/livekit-agents/check_matrix.sh "$dist"/koetaba-*.whl \
  "$dist"/koetaba_livekit_agents-*.whl
```

Each Python 3.13 environment checks the base in isolation, the plugin
without extras and the matching Silero extra. With `ORT_LIBRARY` and
`SILERO_MODEL` set, it also exercises the application-supplied paths before
installing the extra. CI uses `koetaba==0.1.0` in place of the first wheel
and takes the assets from the extra. The comparison, session and Unix
socket checks run on both versions. Uncached packages need network access.

## Add to a session

Create the pool inside the event loop that owns the sessions. This
example uses the `ORT_LIBRARY` and `SILERO_MODEL` variables set above.

```python
import asyncio
import os

from koetaba import VadPool
from livekit.agents import AgentSession
from livekit.plugins.koetaba import KoetabaVAD


async def run(agent, room):
    closed = asyncio.Event()
    failure = None

    def failed(exc):
        nonlocal failure
        failure = exc
        session.shutdown(drain=False)

    with VadPool(
        runtime_path=os.environ["ORT_LIBRARY"],
        model_path=os.environ["SILERO_MODEL"],
    ) as pool:
        session = AgentSession(vad=KoetabaVAD(pool, on_error=failed))
        session.on("close", lambda event: closed.set())
        try:
            await session.start(agent=agent, room=room, record=False)
            await closed.wait()
        finally:
            await session.aclose()
        if failure is not None:
            raise failure
```

Share the pool until every session on the event loop has closed. Create
a separate detector per session so its synchronous `on_error` callback
shuts down only that session. Use `session.shutdown()` to end a call
from the application.

LiveKit Agents 1.9.7 consumes VAD events in a background task. If the worker
disconnects, that task can stop while the session continues accepting
audio. LiveKit can also reset the user state to listening during cleanup.
Pass `on_error` as above to stop the session and distinguish failure from
a normal end of speech. The callback also receives queue and inference
errors. Cancellation bypasses it. Start a new session after recovery.
The plugin never retries a window.

## Share a worker across jobs

These instructions use ONNX Runtime and support batching. If the
application uses the SDK's built-in Silero, it can instead run
[one SDK worker per AgentServer](SHARED_SDK.md#install-and-run)
without an ONNX installation. Both use the same socket client.

[LiveKit Agents runs each job in a separate process](https://docs.livekit.io/agents/server/job/).
Calling `silero.VAD.load()` in [prewarm](https://docs.livekit.io/agents/server/options/)
creates a plugin session in each process. On Linux or macOS you can keep job
isolation and run one Koetaba model per host. Each stream has its own connection and
model history. Only 16 kHz mono PCM windows and scores cross the socket.

Use **both wheels built from this checkout**. The original Koetaba 0.1.0
release lacks the shared worker. In the worker's Python 3.13 environment,
install the wheels and the reference model, then start one supervised
process outside the job entrypoint.

```sh
uv pip install "$dist"/koetaba-*.whl "$dist"/koetaba_livekit_agents-*.whl \
  livekit-plugins-silero==1.9.7 onnxruntime==1.32.0
mkdir -p -m 700 "$HOME/.koetaba"
koetaba serve "$HOME/.koetaba/vad.sock" --livekit
```

On Linux, try [separate CPU sets for jobs and the worker](LINUX.md#reserve-cpus-for-the-worker-on-linux)
if tail latency rises under load. Test the same total CPU allocation.

In the job environment, install the same two wheels without the Silero
extra. Check the **running worker** from the same user account before
dispatching jobs. A missing worker fails the check.

```sh
uv pip install "$dist"/koetaba-*.whl "$dist"/koetaba_livekit_agents-*.whl
python -m livekit.plugins.koetaba --socket "$HOME/.koetaba/vad.sock"
```

Remove the per-process `silero.VAD.load()` from prewarm. In each job, use
the following VAD with your usual session options. [check_worker.py](check_worker.py)
shows a complete dispatched job, including failure handling.

```python
import logging
from pathlib import Path

from livekit.agents import AgentSession
from livekit.plugins.koetaba import KoetabaVAD


def new_session():
    def failed(exc):
        logging.error("VAD failed (%s)", type(exc).__name__)
        session.shutdown(drain=False)

    path = Path.home() / ".koetaba/vad.sock"
    vad = KoetabaVAD.shared(path, on_error=failed, timeout=1, fallback=True)
    session = AgentSession(vad=vad)
    return session
```

Choose the policy that matches the application you are migrating.
Both `shared` and `silero_defaults` accept the same option.

| Previous setup in Agents 1.9.7 | Policy | Score | Minimum silence |
| --- | --- | --- | --- |
| Explicit [Silero plugin](#compare-with-the-livekit-silero-plugin) | `policy="plugin"` (default) | Smoothed | 550 ms |
| Omitted `vad` argument, bundled Silero active | `policy="builtin"` | Raw | 250 ms |

For the second case add `policy="builtin"` to the call above.
Passing `vad=None` disables VAD. A matching policy does not guarantee identical
model scores. The SDK can still preload its own local models on Linux.
If you never run the local turn detector, compare the
[Linux VAD-only configuration](BUILTIN.md) against your current setup.

The client connects when the first full window arrives. The optional `timeout`
defaults to five seconds for connection and for each score. For custom
thresholds use `KoetabaVAD(RemotePool(path), on_error=failed)` with
`RemotePool` from `koetaba.shared`.

Allow one connection per active stream. Set `--idle-timeout` for the
longest gap without frames, including mute. Use a private directory on
one trusted host. Read the [limits and failure modes](../../docs/shared-worker.md).
To roll back, route **new** jobs to your previous deployment
with its original Silero prewarm and let existing jobs drain.

### When the worker fails

The loss of a worker reaches every job that is connected to it. With
`fallback=True` each job goes on with the Silero model that LiveKit Agents
bundles, in its own process and without another package.

| | `fallback=True` | Default |
| --- | --- | --- |
| The worker ends, hangs, is full, is absent or has another version | The call goes on, and a warning in the log says why. `vad.fallback_reason` has the exception. | `on_error` gets the exception. End the session. |
| Audio during the change | Every window gets one score. The new detector first hears the last second again, without new events for it. | Lost |
| A turn in progress | Goes on. The start or end of speech can differ from what the worker would have said. | Ends with the session |
| Calls that start later | Try the worker again | Fail while it is gone |
| `on_error` | Only if the bundled model fails too | With every failure |

A call changes its detector at most once and never returns to the worker.
A worker that hangs is noticed after `timeout`, five seconds by default, and
the audio of that time is scored at once afterwards. The fallback always uses the bundled
model. If your worker serves another one, scores and decisions can change.

Let a supervisor restart the worker. [supervise.py](../recovery/supervise.py)
also replaces one that hangs:

```sh
python examples/recovery/supervise.py ~/.koetaba/vad.sock --livekit
```

Reserve CPU time and memory on the host for all calls without the worker. See
[a drill with real rooms](ROOMS.md#lose-the-worker) for two hosts.
[check_fallback.py](check_fallback.py) repeats every case of the first row.

### Test with two jobs

To test the shared worker with two jobs, keep the environment above and run
`"$venv/bin/python" examples/livekit-agents/check_shared.py` on macOS or Linux.
[check_shared.py](check_shared.py) runs the worker in the parent with one model. It stops a 16 kHz job during speech while
a 48 kHz job is active. Each job, including the replacement, checks its
initial silent score against fresh state on the same connection used for
speech. Both surviving sessions must return to listening. After worker
shutdown a new session must report `PoolClosed` and close. Restarting
the listener must fail an established stream once without replaying its
audio. A fresh session must detect speech again.

## Event behavior

Set these keyword arguments on `KoetabaVAD(pool, ...)` to tune detection.
Durations are positive, finite seconds rounded up to a whole 32 ms window.
Thresholds must satisfy `0 < deactivation_threshold <= activation_threshold <= 1`.

| Option | Default | Effect |
| --- | --- | --- |
| `activation_threshold` | 0.65 | A score at or above this counts toward speech onset |
| `min_speech_duration` | 0.064 | Two consecutive qualifying windows start speech |
| `deactivation_threshold` | 0.35 | A score below this counts toward silence during speech |
| `min_silence_duration` | 0.256 | Eight consecutive quiet windows end speech |

- The SDK downmixes input to mono. The plugin resamples with the RTC SDK
  and emits an inference event per complete 512-sample window. Event
  frames are 16 kHz mono. Sample indices and timestamps advance by 512
  samples and 32 ms per inference.
- Inline and `policy="builtin"` use the bundled detector's 500 ms prefix
  and retain up to the first 60.5 seconds including that prefix. Other
  modes retain the last 30 seconds including up to 160 ms of lead-in.
  For longer utterances, use streaming STT to preserve every frame.
- Flush before changing the input sample rate. A flush drops incomplete
  audio and resets the resampler and Silero history. For
  `KoetabaVAD.shared(..., policy="builtin")` the next segment restarts
  the sample index and timestamp on the same connection. As in the
  bundled detector, a hard flush during speech discards that segment
  without synthesizing an end event. This also applies to `end_input()`,
  which calls `flush()`. Other Koetaba modes emit an end for active
  speech. Cancellation closes a remote stream. Inference errors
  propagate through the event iterator.
