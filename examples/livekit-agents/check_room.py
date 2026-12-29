"""Receive synthetic speech through AgentSession's real LiveKit room input."""

import asyncio
import logging
import os
import sys
from pathlib import Path

from check_local import publisher, server
from koetaba import VadPool
from livekit import rtc
from livekit.agents import Agent, AgentSession, room_io
from livekit.plugins.koetaba import KoetabaVAD


async def check(pool, executable, speech):
    room = rtc.Room()
    done = asyncio.get_running_loop().create_future()
    states = []

    def failed(exc):
        if not done.done():
            done.set_exception(exc)
        session.shutdown(drain=False)

    session = AgentSession(
        vad=KoetabaVAD(pool, on_error=failed),
        turn_handling={"turn_detection": "manual"},
    )

    @session.on("user_state_changed")
    def changed(event):
        states.append(event.new_state)
        if states[-2:] == ["speaking", "listening"] and not done.done():
            done.set_result(None)

    async with (
        asyncio.timeout(30),
        server(executable) as (url, sender, listener, _),
        publisher(url, sender) as publish,
    ):
        _, source, _ = await publish("voice")
        await room.connect(url, listener)
        try:
            await session.start(
                agent=Agent(instructions="Listen."),
                room=room,
                room_options=room_io.RoomOptions(
                    participant_identity="publisher",
                    audio_output=False,
                    text_input=False,
                    text_output=False,
                ),
                record=False,
            )
            pcm = bytes(48000) + speech + bytes(96000)
            for pos in range(0, len(pcm), 960):
                data = pcm[pos : pos + 960].ljust(960, b"\0")
                await source.capture_frame(rtc.AudioFrame(data, 48000, 1, 480))
            await source.wait_for_playout()
            await done
        finally:
            await session.aclose()
            await room.disconnect()


async def main():
    with VadPool(
        runtime_path=os.environ["ORT_LIBRARY"], model_path=os.environ["SILERO_MODEL"]
    ) as pool:
        await check(pool, Path(sys.argv[1]), Path(sys.argv[2]).read_bytes())
        stats = pool.stats()
        if not stats.succeeded or stats.inference_errors or stats.inflight:
            raise AssertionError(f"Unexpected agent worker results {stats}")
        print("AgentSession detected speech and returned to listening in a real room")


if __name__ == "__main__":
    logging.getLogger("livekit").setLevel(logging.CRITICAL)
    asyncio.run(main())
