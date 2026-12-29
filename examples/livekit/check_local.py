"""Smoke-test two RTC clients against a disposable loopback LiveKit server."""

import argparse
import asyncio
import os
from contextlib import aclosing
from pathlib import Path

from koetaba import VadPool
from livekit import rtc
from room import listen

URL = "ws://127.0.0.1:7880"


async def check_speech(source, updates, path, owner, sid):
    # Send 10 ms at a time, then one second of silence to end the utterance.
    with path.open("rb") as audio:
        while chunk := audio.read(960):
            frame = rtc.AudioFrame(chunk.ljust(960, b"\0"), 48000, 1, 480)
            await source.capture_frame(frame)
    silence = rtc.AudioFrame.create(48000, 1, 480)
    for _ in range(100):
        await source.capture_frame(silence)
    await source.wait_for_playout()
    states = []
    while not updates.empty():
        participant, track, state, _ = updates.get_nowait()
        if (participant, track) != (owner, sid):
            raise AssertionError("Unexpected participant or track during speech")
        states.append(state)
    if states[:2] != ["speech", "quiet"] or states[-1] != "quiet":
        raise AssertionError(f"Expected speech followed by quiet, received {states}")
    print("LiveKit speech to quiet transition verified")


async def round_trip(pool, token, publisher_token, speech_pcm=None):
    sender, receiver = rtc.Room(), rtc.Room()
    updates = asyncio.Queue()
    left = asyncio.Event()

    async with asyncio.TaskGroup() as tasks:
        try:
            await sender.connect(
                URL, publisher_token, options=rtc.RoomOptions(auto_subscribe=False)
            )
            participant = sender.local_participant

            @receiver.on("participant_disconnected")
            def departed(remote):
                if remote.sid == participant.sid:
                    left.set()

            async with aclosing(rtc.AudioSource(48000, 1, queue_size_ms=100)) as source:
                track = rtc.LocalAudioTrack.create_audio_track("silence", source)
                options = rtc.TrackPublishOptions(
                    source=rtc.TrackSource.SOURCE_MICROPHONE, dtx=False
                )
                publication = await participant.publish_track(track, options)
                listener = tasks.create_task(
                    listen(receiver, pool, URL, token, lambda *e: updates.put_nowait(e))
                )
                frame = rtc.AudioFrame.create(48000, 1, 480)
                while updates.empty():
                    await source.capture_frame(frame)
                    await asyncio.sleep(0.01)
                owner, sid, state, score = updates.get_nowait()
                if (owner, sid) != (participant.sid, publication.sid):
                    raise AssertionError("Unexpected remote participant or track")
                if state != "quiet" or not 0 <= score < 0.1:
                    raise AssertionError(f"Unexpected silence result: {state}, {score}")
                if speech_pcm is not None:
                    await check_speech(source, updates, speech_pcm, owner, sid)
                await participant.unpublish_track(publication.sid)
        finally:
            await sender.disconnect()
        await left.wait()
        listener.cancel()
    print(f"LiveKit loopback passed, silence score {score:.6f}, IDs and exit verified")


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--speech-pcm", type=Path, help="Short synthetic 48 kHz mono PCM16LE clip"
    )
    args = parser.parse_args()
    with VadPool(
        runtime_path=os.environ["ORT_LIBRARY"], model_path=os.environ["SILERO_MODEL"]
    ) as pool:
        async with asyncio.timeout(20):
            await round_trip(
                pool,
                os.environ["LIVEKIT_TOKEN"],
                os.environ["LIVEKIT_PUBLISHER_TOKEN"],
                args.speech_pcm,
            )


if __name__ == "__main__":
    asyncio.run(main())
