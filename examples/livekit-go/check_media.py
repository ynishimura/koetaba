"""Impair the network path of one subscriber, below WebRTC's own recovery.

A UDP relay sits between LiveKit Server and the subscriber. It loses, delays
and reorders the packets of one track, or drops everything, while signaling
stays up. A second subscriber hears the same two tracks over a clean path.
"""

import argparse
import asyncio
import json
import logging
import random
import secrets
import socket
import time
from collections import Counter
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from check_local import access, process, publisher, receive, server
from livekit import rtc

SECOND = 96000  # Bytes of 48 kHz PCM16LE.
MERGE = 0.3  # Join speech across shorter pauses, as turn detection would.
CLOSE = 0.2
UPLINK = 0.05  # An ICE lite server drops checks that arrive before it is ready.


class MediaLink:
    """Relay UDP to the server. Impair only what the server sends."""

    def __init__(self, server_port, seed=7):
        self.server = ("127.0.0.1", server_port)
        self.random = random.Random(seed)
        self.sockets = {}
        self.newest = {}
        self.target = None
        self.cut = False
        self.impair()

    def impair(self, stream=None, *, loss=0.0, jitter=0.0):
        self.stream, self.loss, self.jitter = stream, loss, jitter
        self.counts = Counter()

    async def __aenter__(self):
        link = self

        class Front(asyncio.DatagramProtocol):
            def datagram_received(self, data, address):
                link.up(data, address)

        self.loop = asyncio.get_running_loop()
        self.front, _ = await self.loop.create_datagram_endpoint(
            Front, local_addr=("127.0.0.1", 0)
        )
        self.port = self.front.get_extra_info("sockname")[1]
        return self

    async def __aexit__(self, *_):
        self.front.close()
        for sock in self.sockets.values():
            self.loop.remove_reader(sock)
            sock.close()

    def up(self, data, address):
        if self.cut:
            return
        self.loop.call_later(UPLINK, self.forward, data, address)

    def forward(self, data, address):
        if self.front.is_closing():
            return
        if address not in self.sockets:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setblocking(False)
            sock.connect(self.server)
            self.loop.add_reader(sock, self.down, sock, address)
            self.sockets[address] = sock
        self.sockets[address].send(data)

    def down(self, sock, address):
        data = sock.recv(65536)
        if self.cut:
            return
        # SRTP leaves the header readable. RTCP has types 192 to 223.
        rtp = 128 <= data[0] <= 191 and not 192 <= data[1] <= 223
        delay = 0
        if rtp:
            stream, sequence = data[8:12], int.from_bytes(data[2:4])
            ahead = (sequence - self.newest.get(stream, sequence - 1)) & 0xFFFF
            if 0 < ahead < 0x8000:
                self.newest[stream] = sequence
            if stream == self.stream:
                self.counts["packets"] += 1
                self.counts["resent"] += not 0 < ahead < 0x8000
                if self.random.random() < self.loss:
                    self.counts["lost"] += 1
                    return
                delay = self.random.uniform(0, self.jitter)
        self.loop.call_later(delay, self.deliver, data, address)

    def deliver(self, data, address):
        if not self.front.is_closing():
            self.front.sendto(data, address)


@asynccontextmanager
async def signaling(url, old, new):
    """Pass signaling on, with the relay's UDP port in the server's candidates."""
    port = urlsplit(url).port
    before, after = (f"127.0.0.1 {value} ".encode() for value in (old, new))
    if len(before) != len(after):
        raise ValueError("Both ports need the same number of digits")

    async def copy(reader, writer, edit):
        try:
            while data := await reader.read(65536):
                writer.write(data.replace(before, after) if edit else data)
                await writer.drain()
        except ConnectionError:
            pass
        finally:
            writer.close()

    async def relay(reader, writer):
        upstream, peer = await asyncio.open_connection("127.0.0.1", port)
        await asyncio.gather(copy(reader, peer, False), copy(upstream, writer, True))

    async with await asyncio.start_server(relay, "127.0.0.1", 0) as proxy:
        try:
            yield f"ws://127.0.0.1:{proxy.sockets[0].getsockname()[1]}"
        finally:
            proxy.close()
            proxy.abort_clients()


class Listener:
    """Every event of one subscriber, with its arrival time."""

    def __init__(self, child):
        self.child, self.events, self.changed = child, [], asyncio.Condition()

    async def read(self):
        while True:
            item = await receive(self.child)
            async with self.changed:
                self.events.append((time.monotonic(), item))
                self.changed.notify_all()

    async def wait(self, events, sid=None, *, after=0.0, seconds=20):
        def find():
            for at, item in self.events:
                if at >= after and item["event"] in events and item.get("track") == sid:
                    return at
            return None

        async with self.changed:
            async with asyncio.timeout(seconds):
                return await self.changed.wait_for(find)


@asynccontextmanager
async def call(source, pattern):
    """Repeat a caller's speech at real time. Stop before its source closes."""

    async def repeat():
        while True:
            for offset in range(0, len(pattern), 960):
                data = pattern[offset : offset + 960].ljust(960, b"\0")
                await source.capture_frame(rtc.AudioFrame(data, 48000, 1, 480))

    async with asyncio.TaskGroup() as tasks:
        speaking = tasks.create_task(repeat())
        try:
            yield
        finally:
            speaking.cancel()


def utterances(events, sid):
    """Join speech across short pauses. Any other event of the track ends it."""
    spans, start = [], None
    for at, item in events:
        if item.get("track") != sid:
            continue
        if item["event"] == "speech":
            start = at if start is None else start
        elif start is not None:
            if spans and start - spans[-1][1] < MERGE:
                spans[-1][1] = at
            else:
                spans.append([start, at])
            start = None
    return spans


def compare(events, reference, sid, start, end):
    """Require the utterances that the clean path reported in this period."""
    ours, theirs = utterances(events, sid), utterances(reference, sid)

    def unmatched(spans, others):
        return [
            span
            for span in spans
            if start <= span[0] < end
            and not any(
                abs(span[0] - other[0]) <= CLOSE and abs(span[1] - other[1]) <= CLOSE
                for other in others
            )
        ]

    missing, extra = unmatched(theirs, ours), unmatched(ours, theirs)
    if missing or extra:
        raise AssertionError(f"Speech differs from the clean path: {missing=} {extra=}")
    count = sum(start <= span[0] < end for span in theirs)
    if not count:
        raise AssertionError("The reference heard no speech to compare")
    return count


def cross(events, first, second):
    """Exchange two tracks, as a detector that mixed up its results would."""
    names = {first: second, second: first}
    return [
        (at, item | {"track": names.get(item["track"], item["track"])})
        if "track" in item
        else (at, item)
        for at, item in events
    ]


def speaking(events, sid, start, end):
    return sum(max(0, min(end, b) - max(start, a)) for a, b in utterances(events, sid))


async def impaired(link, stream, seconds, **network):
    link.impair(stream, **network)
    start = time.monotonic()
    await asyncio.sleep(seconds)
    counts = dict(link.counts)
    end = time.monotonic()
    link.impair()
    return start, end, counts


async def check_clean(link, listener, clean, tracks):
    start, end, _ = await impaired(link, None, 10)
    await asyncio.sleep(4)
    for sid in tracks:
        compare(listener.events, clean.events, sid, start, end)
    print("Both paths reported the same utterances before any impairment")


async def check_network(link, listener, clean, tracks, network):
    """Impair one track. The other shares its detector and must not notice."""
    target, control = tracks
    start, end, counts = await impaired(link, link.target, 15, **network)
    await asyncio.sleep(5)
    compare(listener.events, clean.events, control, start, end)
    try:
        mixed = cross(listener.events, target, control)
        compare(mixed, clean.events, control, start, end)
    except AssertionError:
        pass
    else:
        raise AssertionError("The comparison missed exchanged tracks")
    heard, expected = (
        speaking(item.events, target, start, end) for item in (listener, clean)
    )
    resets = [
        at
        for at, item in listener.events
        if start <= at < end and item["event"] == "gap"
    ]
    return counts | {
        "resets": len(resets),
        "speech_heard": round(heard / expected, 2),
    }


async def check_outage(link, listener, clean, tracks, seconds):
    """Drop all media during speech. Both tracks must stop, then recover."""
    target, control = tracks
    heard = await listener.wait({"speech"}, target, after=time.monotonic())
    link.cut, cut = True, time.monotonic()
    ended = await listener.wait({"idle", "quiet"}, target, after=heard, seconds=2)
    await asyncio.sleep(cut + seconds - time.monotonic())
    link.cut, restored = False, time.monotonic()
    state = {"quiet", "speech"}
    first = await listener.wait(state, target, after=restored, seconds=60)
    speech = await listener.wait({"speech"}, target, after=restored)
    await listener.wait(state, control, after=restored)
    if stale := [
        item
        for at, item in listener.events
        if cut + 1 < at < restored and item["event"] in state
    ]:
        raise AssertionError(f"State changed without media: {stale}")
    settled = time.monotonic() + 1
    await asyncio.sleep(13)
    for sid in tracks:
        compare(listener.events, clean.events, sid, settled, settled + 8)
    return {
        "ended_after": round(ended - cut, 2),
        "state_after": round(first - restored, 2),
        "speech_after": round(speech - restored, 2),
        "room": [
            item.get("reason", item["event"])
            for at, item in listener.events
            if at > cut and "track" not in item
        ],
    }


async def check_replacement(listener, target, publish, speech):
    """The caller left during speech and publishes again."""
    left = await listener.wait({"unsubscribed"}, target, after=listener.events[-1][0])
    sid, source, _ = await publish("voice")
    async with call(source, bytes(SECOND) + speech + bytes(SECOND)):
        await listener.wait({"speech"}, sid)
        await listener.wait({"quiet"}, sid, after=await listener.wait({"speech"}, sid))
    events = [item["event"] for _, item in listener.events if item.get("track") == sid]
    late = [i for at, i in listener.events if at > left and i.get("track") == target]
    if events[:3] != ["subscribed", "quiet", "speech"] or late:
        raise AssertionError(f"State crossed to a new track: {events} {late}")
    print("A track replaced during speech left no state behind")


async def check(args):
    speech = args.speech_pcm.read_bytes()
    keys = secrets.token_hex(12), secrets.token_urlsafe(32)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    results = []

    def report(**values):
        results.append(values)
        print(json.dumps(values), flush=True)

    def token(identity, publish=False):
        return access(keys, identity, publish=publish, minutes=10)

    @asynccontextmanager
    async def subscriber(url, identity):
        async with (
            MediaLink(port) as link,
            signaling(url, port, link.port) as relayed,
            process(
                args.subscriber, LIVEKIT_URL=relayed, LIVEKIT_TOKEN=token(identity)
            ) as child,
            asyncio.TaskGroup() as tasks,
        ):
            listener = Listener(child)
            reading = tasks.create_task(listener.read())
            await listener.wait({"ready"})
            yield link, listener
            reading.cancel()

    # Keep the server from finding a way around the relay.
    config = {
        "udp_port": port,
        "use_ice_lite": True,
        "ips": {"includes": ["127.0.0.1/32"]},
    }
    async with (
        asyncio.timeout(600),
        server(args.server, keys=keys, rtc=config) as (url, *_),
        subscriber(url, "clean") as (_, clean),
        subscriber(url, "impaired") as (link, listener),
        publisher(url, token("other-caller", True)) as publish_control,
    ):
        async with publisher(url, token("caller", True)) as publish:
            target, source, _ = await publish("voice")
            async with call(source, bytes(SECOND) + speech + bytes(SECOND // 2)):
                await listener.wait({"quiet"}, target)
                (link.target,) = link.newest
                control, source, _ = await publish_control("control")
                pattern = bytes(2 * SECOND) + speech[: 3 * SECOND // 2]
                async with call(source, pattern):
                    await listener.wait({"speech"}, control)
                    room = link, listener, clean, (target, control)
                    await check_clean(*room)
                    for network in (
                        {"loss": 0.01},
                        {"loss": 0.03},
                        {"loss": 0.1},
                        {"jitter": 0.01},
                        {"jitter": 0.02},
                        {"jitter": 0.04},
                    ):
                        report(**network, **await check_network(*room, network))
                    for seconds in (2, 20, 45):
                        report(outage=seconds, **await check_outage(*room, seconds))
                await listener.wait({"speech"}, target, after=time.monotonic())
        async with publisher(url, token("caller", True)) as publish:
            await check_replacement(listener, target, publish, speech)
    if args.output:
        args.output.write_text(json.dumps(results, indent=2) + "\n")


if __name__ == "__main__":
    logging.getLogger("livekit").setLevel(logging.CRITICAL)
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("server", "subscriber", "speech-pcm"):
        parser.add_argument(f"--{name}", required=True, type=Path)
    parser.add_argument("--output", type=Path)
    asyncio.run(check(parser.parse_args()))
