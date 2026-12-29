"""Subscribe to remote audio and report per-track speech transitions."""

import asyncio
import os
from contextlib import aclosing

from frames import probabilities
from koetaba import VadPool
from livekit import rtc


async def monitor(pool, participant, track, on_state):
    # Each subscription gets a fresh buffer, recurrent state and threshold state.
    state = None
    audio = rtc.AudioStream(track=track, sample_rate=16000, num_channels=1)
    async with aclosing(audio):
        async for score in probabilities(pool, audio):
            threshold = 0.35 if state == "speech" else 0.65
            current = "speech" if score >= threshold else "quiet"
            if current != state:
                state = current
                on_state(participant.sid, track.sid, state, score)


async def listen(room: rtc.Room, pool: VadPool, url: str, token: str, on_state):
    disconnected = asyncio.Event()
    active = {}

    def request_audio(publication):
        if publication.kind == rtc.TrackKind.KIND_AUDIO:
            publication.set_subscribed(True)

    def subscribed(track, publication, participant):
        key = participant, publication
        if isinstance(track, rtc.RemoteAudioTrack) and key not in active:
            active[key] = tasks.create_task(monitor(pool, participant, track, on_state))

    def stop(publication, participant):
        task = active.pop((participant, publication), None)
        if task:
            task.cancel()

    def left(participant):
        for owner, publication in list(active):
            if owner is participant:
                stop(publication, owner)

    handlers = {
        "track_published": request_audio,
        "track_subscribed": subscribed,
        "track_unsubscribed": lambda _, pub, owner: stop(pub, owner),
        "track_unpublished": stop,
        "participant_disconnected": left,
        "disconnected": disconnected.set,
    }
    try:
        async with asyncio.TaskGroup() as tasks:
            for event, handler in handlers.items():
                room.on(event, handler)
            try:
                await room.connect(
                    url, token, options=rtc.RoomOptions(auto_subscribe=False)
                )
                # Existing publications arrive in the join snapshot, without an event.
                for participant in room.remote_participants.values():
                    for publication in participant.track_publications.values():
                        request_audio(publication)
                await disconnected.wait()
            finally:
                for event, handler in handlers.items():
                    room.off(event, handler)
            for task in active.values():
                task.cancel()
    finally:
        await room.disconnect()


async def main():
    with VadPool(
        runtime_path=os.environ["ORT_LIBRARY"], model_path=os.environ["SILERO_MODEL"]
    ) as pool:
        await listen(
            rtc.Room(),
            pool,
            os.environ["LIVEKIT_URL"],
            os.environ["LIVEKIT_TOKEN"],
            print,
        )


if __name__ == "__main__":
    asyncio.run(main())
