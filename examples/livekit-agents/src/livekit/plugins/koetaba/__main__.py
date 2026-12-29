"""Check a local or shared detector with a silent 32 ms frame."""

import argparse
import asyncio
from contextlib import ExitStack, aclosing
from importlib.metadata import version

from livekit import rtc
from livekit.agents.vad import VADEventType

from . import KoetabaVAD, __version__, silero_pool


async def main(socket):
    with ExitStack() as stack:
        if socket is None:
            detector = KoetabaVAD.silero_defaults(stack.enter_context(silero_pool()))
        else:
            # Iterating the stream directly propagates failures to this command.
            detector = KoetabaVAD.shared(socket, on_error=None)
        async with aclosing(detector.stream()) as stream:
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
            + (" via shared worker" if socket is not None else "")
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", help="check the shared worker at this Unix socket")
    try:
        asyncio.run(main(parser.parse_args().socket))
    except (ImportError, RuntimeError) as exc:
        raise SystemExit(str(exc)) from None
