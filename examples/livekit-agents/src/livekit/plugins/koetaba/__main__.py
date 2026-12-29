"""Check the installed detector locally with a silent 32 ms frame."""

import asyncio
from contextlib import aclosing
from importlib.metadata import version

from livekit import rtc
from livekit.agents.vad import VADEventType

from . import KoetabaVAD, __version__, silero_pool


async def main():
    with silero_pool() as pool:
        async with aclosing(KoetabaVAD.silero_defaults(pool).stream()) as stream:
            stream.push_frame(rtc.AudioFrame.create(16000, 1, 512))
            stream.end_input()
            events = [event async for event in stream]
        if len(events) != 1 or events[0].type != VADEventType.INFERENCE_DONE:
            raise RuntimeError("Expected one inference and no speech transitions")
        event = events[0]
        if event.speaking or not 0 <= event.probability < 0.5:
            raise RuntimeError("Unexpected result for silence")
        print(
            f"koetaba-livekit-agents {__version__}, koetaba {version('koetaba')}, "
            f"livekit-agents {version('livekit-agents')}, "
            f"silence OK (score {event.probability:.6f})"
        )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from None
