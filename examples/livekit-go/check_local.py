"""Exercise the Go subscriber with two real WebRTC tracks and a local server."""

import argparse
import asyncio
import json
import logging
import os
import secrets
import signal
import socket
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import timedelta
from pathlib import Path

from livekit import api, rtc


@asynccontextmanager
async def process(*args, expected_exit=0, stdin=None, **variables):
    # Ignore credentials and configuration from unrelated LiveKit installations.
    env = {k: v for k, v in os.environ.items() if not k.startswith("LIVEKIT_")}
    child = await asyncio.create_subprocess_exec(
        *args, env=env | variables, stdin=stdin, stdout=asyncio.subprocess.PIPE
    )
    try:
        yield child
    finally:
        if child.returncode is None:
            child.send_signal(signal.SIGINT)
            try:
                await asyncio.wait_for(child.wait(), 6)
            except TimeoutError:
                child.kill()
                await child.wait()
    if child.returncode != expected_exit:
        raise RuntimeError(f"{args[0]} exited with status {child.returncode}")


def access(keys, identity, *, publish, minutes=2, room="local-test"):
    return (
        api.AccessToken(*keys)
        .with_identity(identity)
        .with_ttl(timedelta(minutes=minutes))
        .with_grants(
            api.VideoGrants(
                room_join=True,
                room=room,
                can_publish=publish,
                can_subscribe=not publish,
            )
        )
        .to_jwt()
    )


@asynccontextmanager
async def server(executable, *, keys=None, rtc=()):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    key, secret = keys or (secrets.token_hex(12), secrets.token_urlsafe(32))
    config = {
        "port": port,
        "bind_addresses": ["127.0.0.1"],
        "rtc": {
            "tcp_port": 0,
            "node_ip": "127.0.0.1",
            "enable_loopback_candidate": True,
            **dict(rtc),
        },
        "logging": {"level": "error"},
    }

    async with process(
        executable, "--config-body", json.dumps(config), LIVEKIT_KEYS=f"{key}: {secret}"
    ) as child:
        while child.returncode is None:
            try:
                _, writer = await asyncio.open_connection("127.0.0.1", port)
            except OSError:
                await asyncio.sleep(0.05)
                continue
            writer.close()
            await writer.wait_closed()
            url = f"ws://127.0.0.1:{port}"
            async with api.LiveKitAPI(url, key, secret) as admin:
                sender = access((key, secret), "publisher", publish=True)
                listener = access((key, secret), "listener", publish=False)
                yield url, sender, listener, admin
            # One signal waits for participants that ended without leaving.
            child.send_signal(signal.SIGINT)
            await asyncio.sleep(0.2)
            return
        raise RuntimeError("The loopback server failed to start")


@asynccontextmanager
async def publisher(url, token, *, on_data=None):
    room = rtc.Room()
    if on_data is not None:
        room.on("data_received", on_data)
    async with AsyncExitStack() as stack:
        await room.connect(url, token, options=rtc.RoomOptions(auto_subscribe=False))
        stack.push_async_callback(room.disconnect)

        async def publish(name, *, dtx=False):
            source = rtc.AudioSource(48000, 1, queue_size_ms=100)
            stack.push_async_callback(source.aclose)
            track = rtc.LocalAudioTrack.create_audio_track(name, source)
            publication = await room.local_participant.publish_track(
                track,
                rtc.TrackPublishOptions(
                    source=rtc.TrackSource.SOURCE_MICROPHONE, dtx=dtx
                ),
            )
            return publication.sid, source, track

        yield publish


async def play(voice, quiet, pcm):
    for offset in range(0, len(pcm), 960):
        data = pcm[offset : offset + 960].ljust(960, b"\0")
        await asyncio.gather(
            voice.capture_frame(rtc.AudioFrame(data, 48000, 1, 480)),
            quiet.capture_frame(rtc.AudioFrame.create(48000, 1, 480)),
        )


async def receive(child):
    line = await child.stdout.readline()
    if not line:
        raise RuntimeError("Go subscriber stopped before the expected event")
    return json.loads(line)


async def check_mute(child, voice_id, voice, track, quiet, speech):
    # Keep frames flowing while waiting for speech. Pausing to poll stdout
    # between chunks can create a real RTP timestamp gap before the mute.
    async with asyncio.TaskGroup() as tasks:
        started = tasks.create_task(receive(child))
        for offset in range(0, len(speech), 960):
            if started.done():
                break
            await play(voice, quiet, speech[offset : offset + 960])
        item = await asyncio.wait_for(started, 5)
    if (
        item["track"] != voice_id
        or item["event"] != "speech"
        or not 0.65 <= item["score"] <= 1
    ):
        raise AssertionError(f"Expected speech before mute: {item}")
    # LiveKit can send a blank frame with a repeated timestamp just before
    # the mute callback. It must not produce a spurious idle transition.
    for event, change in (("muted", track.mute), ("unmuted", track.unmute)):
        change()
        item = await asyncio.wait_for(receive(child), 5)
        if item != {"event": event, "track": voice_id}:
            raise AssertionError(f"Expected {event}: {item}")
        if event == "muted":
            await voice.wait_for_playout()
    await play(voice, quiet, bytes(28800))
    item = await asyncio.wait_for(receive(child), 5)
    if (
        item["track"] != voice_id
        or item["event"] != "quiet"
        or not 0 <= item["score"] < 0.1
    ):
        raise AssertionError(f"Expected a fresh quiet stream after unmute: {item}")
    print("Mute ended speech and unmute started with fresh state on the same track")


async def exercise(child, tracks, speech, publish=None):
    (voice_id, voice, track), (quiet_id, quiet, _) = tracks
    states = {voice_id: [], quiet_id: []}
    subscribed = set()
    # Keep media flowing until both tracks are subscribed and have initial scores.
    while not all(states.values()):
        await play(voice, quiet, bytes(9600))
        while True:
            try:
                item = await asyncio.wait_for(receive(child), 0.02)
            except TimeoutError:
                break
            event, sid = item["event"], item["track"]
            if sid not in states:
                raise AssertionError(f"Unexpected track: {item}")
            if event == "subscribed" and sid not in subscribed:
                subscribed.add(sid)
            elif (
                event == "quiet"
                and sid in subscribed
                and not states[sid]
                and 0 <= item["score"] < 0.1
            ):
                states[sid].append(event)
            else:
                raise AssertionError(f"Unexpected initial event: {item}")
    if publish:
        extra_id, extra, _ = await publish("over-limit")
        # A remote audio track may only be delivered with the first RTP packet.
        for _ in range(30):
            await extra.capture_frame(rtc.AudioFrame.create(48000, 1, 480))
        item = await asyncio.wait_for(receive(child), 5)
        if item != {
            "event": "skipped",
            "track": extra_id,
            "reason": "track limit reached",
        }:
            raise AssertionError(f"Expected only the third track to be skipped: {item}")
        print("Extra track skipped at the two-track limit")
        await check_mute(child, voice_id, voice, track, quiet, speech)
    await play(voice, quiet, speech + bytes(96000))
    await asyncio.gather(voice.wait_for_playout(), quiet.wait_for_playout())
    return states


async def verify_departure(child, states):
    departed = set()
    while len(departed) != 2:
        item = await receive(child)
        event, sid = item["event"], item["track"]
        if sid not in states or sid in departed:
            raise AssertionError(f"Unexpected track: {item}")
        if event == "unsubscribed":
            departed.add(sid)
        elif states[sid][-1] != event and (
            (event == "speech" and 0.65 <= item["score"] <= 1)
            or (event == "quiet" and 0 <= item["score"] < 0.35)
        ):
            states[sid].append(event)
        else:
            raise AssertionError(f"Unexpected state: {item}")
    voice, quiet = states.values()
    if (
        voice[:3] != ["quiet", "speech", "quiet"]
        or voice[-1] != "quiet"
        or quiet != ["quiet"]
    ):
        raise AssertionError(f"Failed track isolation: {voice=} {quiet=}")


async def main(args):
    speech = args.speech_pcm.read_bytes()
    if not speech or len(speech) % 2:
        raise ValueError("Provide nonempty whole PCM16LE samples")
    async with (
        asyncio.timeout(60),
        server(args.server) as (url, sender, listener, admin),
    ):
        env = {"LIVEKIT_URL": url, "LIVEKIT_TOKEN": listener}
        async with AsyncExitStack() as stack:
            async with publisher(url, sender) as publish:
                first = await publish("voice")
                child = await stack.enter_async_context(
                    process(args.subscriber, "-slots", "2", **env)
                )
                if (await receive(child))["event"] != "ready":
                    raise AssertionError("Missing ready event")
                states = await exercise(
                    child, (first, await publish("quiet")), speech, publish
                )
            await verify_departure(child, states)
            print("Existing and new tracks, speech, silence and departure passed")
            async with publisher(url, sender) as publish:
                tracks = await publish("again"), await publish("quiet-again")
                states = await exercise(child, tracks, speech)
            await verify_departure(child, states)
            print("Both slots reused with fresh state after rejoining")
        # The first listener shut down normally on SIGINT. A server-side
        # removal must instead signal the caller that the room was lost.
        async with process(args.subscriber, expected_exit=1, **env) as child:
            if (await receive(child))["event"] != "ready":
                raise AssertionError("Missing ready event before removal")
            await admin.room.remove_participant(
                api.RoomParticipantIdentity(room="local-test", identity="listener")
            )
            await asyncio.wait_for(child.wait(), 10)
        print("Server removal reported separately from local shutdown")


if __name__ == "__main__":
    # The RTC SDK can log ICE candidates even for local connections.
    logging.getLogger("livekit").setLevel(logging.CRITICAL)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", required=True, type=Path)
    parser.add_argument("--subscriber", required=True, type=Path)
    parser.add_argument(
        "--speech-pcm", required=True, type=Path, help="Synthetic mono 48 kHz PCM16LE"
    )
    asyncio.run(main(parser.parse_args()))
