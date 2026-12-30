"""Exercise room recovery with synthetic WebRTC audio on loopback only."""

import argparse
import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from urllib.parse import urlsplit

from check_local import process, publisher, receive, server
from livekit import rtc


@asynccontextmanager
async def signal_link(url):
    """Interrupt the subscriber's signaling connection without stopping the SFU."""
    port = urlsplit(url).port
    clients = set()

    async def copy(reader, writer):
        try:
            while data := await reader.read(65536):
                writer.write(data)
                await writer.drain()
        except ConnectionError:
            pass
        finally:
            writer.close()

    async def relay(reader, writer):
        clients.add(writer)
        try:
            upstream, peer = await asyncio.open_connection("127.0.0.1", port)
            await asyncio.gather(copy(reader, peer), copy(upstream, writer))
        finally:
            clients.discard(writer)
            writer.close()

    def interrupt():
        if not clients:
            raise AssertionError("Subscriber has no active signaling connection")
        for writer in clients:
            writer.transport.abort()

    async with await asyncio.start_server(relay, "127.0.0.1", 0) as proxy:
        try:
            yield f"ws://127.0.0.1:{proxy.sockets[0].getsockname()[1]}", interrupt
        finally:
            proxy.close()
            proxy.abort_clients()


async def feed(source, pcm, *, until=None):
    for offset in range(0, len(pcm), 960):
        if until is not None and until.done():
            break
        data = pcm[offset : offset + 960].ljust(960, b"\0")
        await source.capture_frame(rtc.AudioFrame(data, 48000, 1, 480))
    await source.wait_for_playout()


async def expect(child, events, sid=None):
    item = await asyncio.wait_for(receive(child), 10)
    if item["event"] not in events or item.get("track") != sid:
        raise AssertionError(f"Expected {events}, received {item}")
    if item["event"] == "speech" and not 0.65 <= item["score"] <= 1:
        raise AssertionError("Unexpected speech score")
    if item["event"] == "quiet" and not 0 <= item["score"] < 0.35:
        raise AssertionError("Unexpected quiet score")
    return item


async def utterance(child, sid, source, speech, *, after_idle=False):
    """Verify both transitions on the same publication after recovery."""
    await feed(source, speech + bytes(96000))
    # A fresh stream may start quiet before its first voiced frame.
    first = await expect(child, {"quiet", "speech"} if after_idle else {"speech"}, sid)
    if first["event"] == "quiet":
        await expect(child, {"speech"}, sid)
    await expect(child, {"quiet"}, sid)


async def begin_speech(child, sid, source, speech):
    async with asyncio.TaskGroup() as tasks:
        # Finish any capture in progress. Cancelling it can leave the RTC
        # source unable to publish the post-recovery frames.
        started = tasks.create_task(expect(child, {"speech"}, sid))
        await feed(source, speech, until=started)


async def check_signal(child, publish, speech, interrupt):
    sid, source, _ = await publish("signal")
    await feed(source, bytes(96000))
    await expect(child, {"subscribed"}, sid)
    await expect(child, {"quiet"}, sid)
    await begin_speech(child, sid, source, speech)
    interrupt()
    item = await expect(child, {"reconnecting"})
    if item["reason"] != "signal":
        raise AssertionError("Expected the existing room to resume")
    await expect(child, {"reconnected"})
    await feed(source, bytes(48000))
    # The track has a fresh state, so the rest of the last speech can show again.
    state = None
    with suppress(TimeoutError):
        while True:
            async with asyncio.timeout(1):
                state = (await expect(child, {"quiet", "speech"}, sid))["event"]
    if state != "quiet":
        raise AssertionError(f"The resumed track ended up as {state}")
    await utterance(child, sid, source, speech)
    print("Signaling interrupted and resumed with fresh speech on the existing track")


async def check_dtx(child, publish, speech):
    sid, source, _ = await publish("dtx", dtx=True)
    await feed(source, bytes(96000))
    await expect(child, {"subscribed"}, sid)
    await expect(child, {"quiet"}, sid)
    await begin_speech(child, sid, source, speech)
    # No mute notification and no application-supplied trailing silence.
    # A WebRTC encoder may itself supply silence before entering DTX.
    end = await expect(child, {"idle", "quiet"}, sid)
    await asyncio.sleep(1)
    await utterance(child, sid, source, speech, after_idle=end["event"] == "idle")
    print(f"DTX track resumed after {end['event']} without an explicit mute")


async def check_loss(child, publish, speech):
    sid, source, _ = await publish("loss")
    await feed(source, bytes(96000))
    await expect(child, {"subscribed"}, sid)
    await expect(child, {"quiet"}, sid)
    gap = await expect(child, {"gap"}, sid)
    if gap["reason"] != "packet loss":
        raise AssertionError(f"Wrong gap reason: {gap}")
    await expect(child, {"quiet"}, sid)
    await utterance(child, sid, source, speech)
    print("Detected omitted RTP packets and resumed from fresh audio")


async def check_outage(child, publish, speech):
    sid, source, _ = await publish("outage")
    await feed(source, bytes(96000))
    await expect(child, {"subscribed"}, sid)
    await expect(child, {"quiet"}, sid)
    await begin_speech(child, sid, source, speech)
    child.stdin.write(b"pause\n")
    await child.stdin.drain()
    # Keep publishing past the 500 ms deadline. No RTP reaches the adapter,
    # so a timestamp jump cannot be the source of the idle transition.
    await feed(source, bytes(96000))
    if await expect(child, {"idle"}, sid) != {"event": "idle", "track": sid}:
        raise AssertionError("Idle must not report a model score")
    child.stdin.write(b"resume\n")
    await child.stdin.drain()
    child.stdin.close()
    # Any second idle or stale gap would fail the next expected transition.
    await utterance(child, sid, source, speech, after_idle=True)
    print("Sustained RTP interruption ended speech once and the same track resumed")


async def check(args):
    speech = args.speech_pcm.read_bytes()
    async with (
        asyncio.timeout(90),
        server(args.server) as (url, sender, listener, _),
        signal_link(url) as (proxy, interrupt),
    ):
        for test in (check_signal, check_dtx, check_loss, check_outage):
            cmd = [args.subscriber]
            if test in (check_loss, check_outage):
                cmd = [args.loss_subscriber, "-test.run=^TestLocalRecovery$"]
            if test is check_outage:
                cmd.append("-interrupt-rtp")
            async with (
                publisher(url, sender) as publish,
                process(
                    *cmd,
                    stdin=asyncio.subprocess.PIPE if test is check_outage else None,
                    LIVEKIT_URL=proxy,
                    LIVEKIT_TOKEN=listener,
                ) as child,
            ):
                await expect(child, {"ready"})
                if test is check_signal:
                    await test(child, publish, speech, interrupt)
                else:
                    await test(child, publish, speech)


if __name__ == "__main__":
    logging.getLogger("livekit").setLevel(logging.CRITICAL)
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("server", "subscriber", "loss-subscriber", "speech-pcm"):
        parser.add_argument(f"--{name}", required=True, type=Path)
    asyncio.run(check(parser.parse_args()))
