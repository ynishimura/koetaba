"""Exercise RTC event routing and the real model without connecting to a room."""

import asyncio
import math
from contextlib import suppress
from unittest.mock import AsyncMock, Mock, patch

from livekit import rtc
from room import listen


class LocalAudio:
    """Replace only the network frame source with an open-ended SDK frame queue."""

    def __init__(self, track, *, sample_rate, num_channels):
        if (sample_rate, num_channels) != (16000, 1):
            raise AssertionError("Wrong requested audio format")
        self.track = track

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self.track.frames.get()

    async def aclose(self):
        self.track.closed.set()


async def check_room(pool, *, cancel):
    room = rtc.Room()
    room.connect = AsyncMock()
    room.disconnect = AsyncMock()
    alice = Mock(spec=rtc.RemoteParticipant, sid="A")
    bob = Mock(spec=rtc.RemoteParticipant, sid="B")
    mic = Mock(
        spec=rtc.RemoteTrackPublication, sid="mic", kind=rtc.TrackKind.KIND_AUDIO
    )
    share = Mock(
        spec=rtc.RemoteTrackPublication, sid="share", kind=rtc.TrackKind.KIND_AUDIO
    )
    second = Mock(
        spec=rtc.RemoteTrackPublication, sid="b", kind=rtc.TrackKind.KIND_AUDIO
    )
    camera = Mock(spec=rtc.RemoteTrackPublication, kind=rtc.TrackKind.KIND_VIDEO)
    alice.track_publications = {"mic": mic, "share": share, "cam": camera}
    room.remote_participants["alice"] = alice
    updates = asyncio.Queue()

    def subscribe(owner, publication):
        track = Mock(spec=rtc.RemoteAudioTrack, sid=publication.sid)
        track.frames = asyncio.Queue()
        track.closed = asyncio.Event()
        room.emit("track_subscribed", track, publication, owner)
        return track

    async def verify_first_window(track, owner, pcm):
        expected = await pool.stream().score(pcm[:1024])
        for chunk in (pcm[:640], pcm[640:]):
            frame = rtc.AudioFrame(chunk, 16000, 1, len(chunk) // 2)
            track.frames.put_nowait(rtc.AudioFrameEvent(frame))
        who, sid, state, score = await updates.get()
        if (who, sid, state) != (owner.sid, track.sid, "quiet"):
            raise AssertionError("Incorrect initial track state")
        if not math.isclose(score, expected, abs_tol=1e-6):
            raise AssertionError("Track inherited audio or recurrent state")

    with patch.object(rtc, "AudioStream", LocalAudio):
        task = asyncio.create_task(
            listen(room, pool, "", "", lambda *event: updates.put_nowait(event))
        )
        try:
            await asyncio.sleep(0)
            if room.connect.await_args.kwargs["options"].auto_subscribe:
                raise AssertionError("Video would be subscribed automatically")
            mic.set_subscribed.assert_called_once_with(True)
            share.set_subscribed.assert_called_once_with(True)
            camera.set_subscribed.assert_not_called()
            room.emit("track_published", second, bob)
            second.set_subscribed.assert_called_once_with(True)
            a = subscribe(alice, mic)
            shared_audio = subscribe(alice, share)
            b = subscribe(bob, second)
            await verify_first_window(a, alice, bytes(range(256)) * 5)
            await verify_first_window(shared_audio, alice, bytes(1024))
            room.emit("track_unpublished", share, alice)
            await shared_audio.closed.wait()
            if a.closed.is_set():
                raise AssertionError("Unpublishing a track stopped its sibling")
            await verify_first_window(b, bob, bytes(1024))
            room.emit("participant_disconnected", alice)
            await a.closed.wait()
            if b.closed.is_set():
                raise AssertionError("Another participant was stopped")
            room.emit("track_published", mic, alice)
            again = subscribe(alice, mic)
            await verify_first_window(again, alice, bytes(1024))
            room.emit("track_unsubscribed", b, second, bob)
            await b.closed.wait()
            if cancel:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
            else:
                room.emit("disconnected", rtc.DisconnectReason.CLIENT_INITIATED)
                await task
            if not again.closed.is_set():
                raise AssertionError("Room shutdown leaked a consumer")
            room.disconnect.assert_awaited_once()
            room.emit("track_published", second, bob)
            second.set_subscribed.assert_called_once_with(True)
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
