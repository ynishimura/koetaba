# Koetaba VAD for LiveKit Agents

Share one Silero inference pool across Python `AgentSession` instances.
Each audio stream keeps its own model state.
Koetaba maintains this experimental plugin independently of LiveKit.

## Install and check

Use Python 3.13. The optional `silero` extra supplies ONNX Runtime and the
model from LiveKit's Silero wheel. The check scores one silent 32 ms frame
locally. It needs no microphone, room, API key or running server.

```sh
python -m pip install 'koetaba-livekit-agents[silero]'
python -m livekit.plugins.koetaba
```

Already have a pool? Install `koetaba-livekit-agents` without extras and pass
it to `KoetabaVAD(pool)`. This installs Koetaba 0.1.x and LiveKit Agents
1.9.6 or 1.9.7. Installing the base `koetaba` alone leaves LiveKit optional.

On Linux, this checkout also provides
`livekit.plugins.koetaba.worker.SharedSileroWorker`. It runs the
bundled Silero model in a single AgentServer child. Call
`await worker.start()` in the parent's request handler before
accepting the job. Give each room its own
`KoetabaVAD.shared(path, policy="builtin", on_error=failed)`.
Drain the jobs before calling `await worker.aclose()`. To keep the
room processes but share one inference thread in the AgentServer
parent, use `SharedSileroWorker(path, in_process=True)`. This removes
the extra worker process. For low traffic you can instead use
`livekit.plugins.koetaba.worker.LoopSileroWorker(path)` with the same
lifecycle. The parent event loop pauses for each native prediction.
In either parent mode, a native crash can stop AgentServer.

For shared streams using `policy="builtin"`, `flush()` drops any active
speech without an end event and restarts the sample clock, as in the
bundled detector. The next segment starts on the same socket with a
fresh model history. Close the stream when the call ends.

With a build from this checkout and one real-time call per job, use
`KoetabaVAD.inline(on_error=failed)` to reuse the SDK's bundled
Silero model. This also works without extras. The job yields between
predictions, but a single prediction runs synchronously on its event
loop. Test the impact on other tasks before switching. The shared
worker remains available for jobs that need inference isolation.

## Use in a session

Create the pool inside the owning event loop. Keep it open until every
session using it has closed. Use a separate detector per session.

```python
import asyncio

from livekit.agents import AgentSession
from livekit.plugins.koetaba import KoetabaVAD, silero_pool


async def run(agent, room):
    closed = asyncio.Event()
    failure = None

    def failed(exc):
        nonlocal failure
        failure = exc
        session.shutdown(drain=False)

    with silero_pool() as pool:
        session = AgentSession(vad=KoetabaVAD.silero_defaults(pool, on_error=failed))
        session.on("close", lambda event: closed.set())
        try:
            await session.start(agent=agent, room=room, record=False)
            await closed.wait()
        finally:
            await session.aclose()
        if failure is not None:
            raise failure
```

`silero_defaults` opts into LiveKit Silero's decision policy. Use the regular
constructor for Koetaba's thresholds. The detector resamples to 16 kHz and
emits one inference per 512 samples. Flush before changing sample rates.

## One process per job

With matching builds that include the experimental shared worker, start
`koetaba serve ~/.koetaba/vad.sock --livekit` on the host with the Silero
extra. Create the directory with mode 0700 first. The released Koetaba
0.1.0 wheel lacks this command. On Linux or macOS, check connectivity from
the job environment with `python -m livekit.plugins.koetaba --socket ~/.koetaba/vad.sock`.
Use `KoetabaVAD.shared(socket_path, on_error=failed)` in each job instead of
loading a model per process. Add `fallback=True` to continue a call with the
bundled Silero model of LiveKit Agents when the worker fails. Without it
`on_error` gets the failure, and the session should end.
The default policy matches the explicit Silero plugin. When replacing
the bundled Silero detector selected by omitting `vad` in Agents 1.9.7,
pass `policy="builtin"` to `shared` or `silero_defaults` for unsmoothed
scores and 250 ms minimum silence.
On Linux, `koetaba benchmark --profile livekit --calls 1,8,32` tells whether
sharing saves CPU time or memory on your host. It needs Koetaba 0.1.1.
See the [deployment and rollback steps](https://github.com/ynishimura/koetaba/tree/main/examples/livekit-agents#share-a-worker-across-jobs).

[Integration guide, supported versions and local checks](https://github.com/ynishimura/koetaba/tree/main/examples/livekit-agents)
· [Koetaba](https://github.com/ynishimura/koetaba)
