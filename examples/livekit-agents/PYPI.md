# Koetaba VAD for LiveKit Agents

Share one Silero inference pool across Python `AgentSession` instances on
the same event loop. Each audio stream keeps its own model state.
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
Separate worker processes need a separate transport to share inference.

[Integration guide, supported versions and local checks](https://github.com/ynishimura/koetaba/tree/main/examples/livekit-agents)
· [Koetaba](https://github.com/ynishimura/koetaba)
