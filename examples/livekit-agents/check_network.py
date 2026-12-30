"""Impair the network of one agent while another shares its VAD worker.

Two callers speak in separate rooms. Each has an agent in a process of its own,
and both agents use one shared worker. A third and a fourth process hear the
same callers with a local detector, for comparison. Only the first agent
reaches the server through a relay that loses, delays or drops its media.
At the end the worker is killed during speech, and a new one serves new agents.
The agents then end their calls, or go on with a detector of their own.
"""

import argparse
import asyncio
import json
import logging
import os
import secrets
import signal
import socket
import sys
import time
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from check_local import access, process, publisher, server
from check_media import (
    SECOND,
    Listener,
    MediaLink,
    call,
    compare,
    cross,
    impaired,
    signaling,
    speaking,
)

CALLER, ROOMS = "publisher", ("first", "second")


async def listen():
    """Run one agent. Print what its session and its room report."""
    import koetaba
    from livekit import rtc
    from livekit.agents import Agent, AgentSession, room_io
    from livekit.plugins.koetaba import KoetabaVAD

    def report(event, **values):
        print(json.dumps({"event": event} | values), flush=True)

    track = os.environ["TRACK"]
    failed = asyncio.get_running_loop().create_future()
    if path := os.environ.get("VAD_SOCKET"):
        vad = KoetabaVAD.shared(
            path, on_error=failed.set_exception, fallback="VAD_FALLBACK" in os.environ
        )
    else:
        pool = koetaba.VadPool(
            runtime_path=os.environ["ORT_LIBRARY"],
            model_path=os.environ["SILERO_MODEL"],
        )
        vad = KoetabaVAD.silero_defaults(pool, on_error=failed.set_exception)
    room = rtc.Room()
    for event in ("reconnecting", "reconnected"):
        room.on(event, lambda event=event: report(event))
    # Without the timeout, only the detector changes the user's state.
    session = AgentSession(
        vad=vad, turn_handling={"turn_detection": "manual"}, user_away_timeout=None
    )

    @session.on("user_state_changed")
    def changed(event):
        state = "speech" if event.new_state == "speaking" else "quiet"
        moved = {"moved": True} if vad.fallback_reason else {}
        report(state, track=track, **moved)

    # A server that knows this host's addresses would answer past the relay.
    hidden = rtc.RtcConfiguration(
        ice_transport_type=rtc.IceTransportType.TRANSPORT_NOHOST
    )
    await room.connect(
        os.environ["LIVEKIT_URL"],
        os.environ["LIVEKIT_TOKEN"],
        rtc.RoomOptions(rtc_config=hidden),
    )
    await session.start(
        agent=Agent(instructions="Listen."),
        room=room,
        room_options=room_io.RoomOptions(
            participant_identity=CALLER,
            audio_output=False,
            text_input=False,
            text_output=False,
        ),
        record=False,
    )
    report("ready")
    try:
        await failed
    except koetaba.StreamClosed:
        # The owner of a call ends it. A second error would raise in on_error.
        await session.aclose()
        await room.disconnect()
        report("failed")


async def follow(listener):
    """Collect events until the agent stops, which only a reported failure allows."""
    try:
        await listener.read()
    except RuntimeError:
        if [item for _, item in listener.events][-1] != {"event": "failed"}:
            raise


async def check_network(link, agents, references, network):
    """Impair the first call. The second shares its worker and must not notice."""
    start, end, counts = await impaired(link, link.target, 15, **network)
    await asyncio.sleep(5)
    ours, theirs = agents[1].events, references[1].events
    compare(ours, theirs, "second", start, end)
    try:
        # A worker that mixed up two calls would report the first one here.
        mixed = cross(agents[0].events, "first", "second")
        compare(mixed, theirs, "second", start, end)
    except AssertionError:
        pass
    else:
        raise AssertionError("The comparison missed exchanged calls")
    heard, expected = (
        speaking(item.events, "first", start, end)
        for item in (agents[0], references[0])
    )
    return counts | {"speech_heard": round(heard / expected, 2)}


async def check_outage(link, agents, references, seconds):
    agent = agents[0]
    await agent.wait({"speech"}, "first", after=time.monotonic())
    link.cut, cut = True, time.monotonic()
    ended = await agent.wait({"quiet"}, "first", after=cut, seconds=3)
    await asyncio.sleep(cut + seconds - time.monotonic())
    if early := [item for at, item in agent.events if at > ended and "track" in item]:
        raise AssertionError(f"State changed without media: {early}")
    link.cut, restored = False, time.monotonic()
    speech = await agent.wait({"speech"}, "first", after=restored, seconds=60)
    settled = await agent.wait({"quiet"}, "first", after=speech)
    await asyncio.sleep(13)
    compare(agent.events, references[0].events, "first", settled, settled + 8)
    compare(agents[1].events, references[1].events, "second", cut, settled + 8)
    return {
        "ended_after": round(ended - cut, 2),
        "speech_after": round(speech - restored, 2),
        "room": [
            item["event"]
            for at, item in agent.events
            if at > cut and "track" not in item
        ],
    }


async def check_worker_loss(serve, agents, references):
    """Kill the worker during speech. Both of its calls must end, and only those."""
    async with (
        serve(expected_exit=-signal.SIGKILL) as worker,
        agents(ends=True) as pair,
    ):
        for (_, agent), room in zip(pair, ROOMS, strict=True):
            await agent.wait({"speech"}, room)
        start = time.monotonic()
        await asyncio.sleep(10)
        for (_, agent), reference, room in zip(pair, references, ROOMS, strict=True):
            compare(agent.events, reference.events, room, start, start + 6)
        await pair[0][1].wait({"speech"}, ROOMS[0], after=time.monotonic())
        worker.kill()
        lost = time.monotonic()
        ended = [
            await agent.wait({"failed"}, after=lost, seconds=10) for _, agent in pair
        ]
    return {"failed_after": [round(at - lost, 2) for at in ended]}


async def check_fallback(serve, agents, references):
    """Kill the worker during speech. Both calls go on, and new ones use the next."""
    async with (
        serve(expected_exit=-signal.SIGKILL) as worker,
        agents(VAD_FALLBACK="1") as pair,
    ):
        for (_, agent), room in zip(pair, ROOMS, strict=True):
            await agent.wait({"speech"}, room)
        start = time.monotonic()
        await asyncio.sleep(5)
        await pair[0][1].wait({"speech"}, ROOMS[0], after=time.monotonic())
        worker.kill()
        lost = time.monotonic()
        await asyncio.sleep(15)
        for (_, agent), reference, room in zip(pair, references, ROOMS, strict=True):
            compare(agent.events, reference.events, room, start, lost + 10)
            for at, item in agent.events:
                if "track" in item and ("moved" in item) != (at > lost):
                    raise AssertionError(f"Wrong detector {at - lost} s after: {item}")
    return {"utterances": "same as without a worker"}


async def check(args):
    speech = args.speech.read_bytes()
    keys = secrets.token_hex(12), secrets.token_urlsafe(32)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    # Keep the server from finding a way around the relay.
    config = {
        "udp_port": port,
        "use_ice_lite": True,
        "ips": {"includes": ["127.0.0.1/32"]},
    }
    results = []

    def report(**values):
        results.append(values)
        print(json.dumps(values), flush=True)

    async with AsyncExitStack() as stack:
        folder = stack.enter_context(TemporaryDirectory(dir="/tmp"))
        path = f"{folder}/vad.sock"
        await stack.enter_async_context(asyncio.timeout(720))
        url, *_ = await stack.enter_async_context(
            server(args.server, keys=keys, rtc=config)
        )

        def token(room, identity, *, publish=False):
            return access(keys, identity, publish=publish, minutes=10, room=room)

        @asynccontextmanager
        async def agent(room, identity, *, ends=False, **variables):
            async with (
                MediaLink(port) as link,
                signaling(url, port, link.port) as relayed,
                process(
                    sys.executable, __file__, "--listen",
                    expected_exit=0 if ends else -signal.SIGINT,
                    LIVEKIT_URL=relayed, LIVEKIT_TOKEN=token(room, identity),
                    TRACK=room, **variables,
                ) as child,
                asyncio.TaskGroup() as tasks,
            ):  # fmt: skip
                listener = Listener(child)
                reading = tasks.create_task(follow(listener))
                await listener.wait({"ready"}, seconds=30)
                yield link, listener
                if ends:
                    await child.wait()
                reading.cancel()

        @asynccontextmanager
        async def agents(**options):
            async with (
                agent(ROOMS[0], "agent", VAD_SOCKET=path, **options) as first,
                agent(ROOMS[1], "agent", VAD_SOCKET=path, **options) as second,
            ):
                yield first, second

        @asynccontextmanager
        async def serve(**options):
            async with process(
                sys.executable, "-m", "koetaba", "serve", path,
                "--runtime", os.environ["ORT_LIBRARY"],
                "--model", os.environ["SILERO_MODEL"], **options,
            ) as worker:  # fmt: skip
                if await worker.stdout.readline() != f"Listening on {path}\n".encode():
                    raise AssertionError("The shared worker did not start")
                yield worker

        references, patterns = [], (
            bytes(SECOND) + speech + bytes(SECOND),
            bytes(2 * SECOND) + speech[: 3 * SECOND // 2],
        )  # fmt: skip
        for room, pattern in zip(ROOMS, patterns, strict=True):
            publish = await stack.enter_async_context(
                publisher(url, token(room, CALLER, publish=True))
            )
            _, reference = await stack.enter_async_context(agent(room, "reference"))
            references.append(reference)
            _, source, _ = await publish("voice")
            await stack.enter_async_context(call(source, pattern))
        async with serve(), agents() as ((link, first), (_, second)):
            for item, room in zip((first, second, *references), ROOMS * 2, strict=True):
                await item.wait({"speech"}, room)
            (link.target,) = link.newest
            start = time.monotonic()
            await asyncio.sleep(14)
            pair = first, second
            for item, reference, room in zip(pair, references, ROOMS, strict=True):
                compare(item.events, reference.events, room, start, start + 10)
            print("Both agents matched their references before any impairment")
            for network in ({"loss": 0.1}, {"jitter": 0.04}):
                counts = await check_network(link, pair, references, network)
                report(**network, **counts)
            for seconds in (2, 20, 45):
                times = await check_outage(link, pair, references, seconds)
                report(outage=seconds, **times)
        for cycle in range(1, 4):
            times = await check_worker_loss(serve, agents, references)
            report(worker_loss=cycle, **times)
        for cycle in range(1, 4):
            report(
                worker_loss_with_fallback=cycle,
                **await check_fallback(serve, agents, references),
            )
    if args.output:
        args.output.write_text(json.dumps(results, indent=2) + "\n")


if __name__ == "__main__":
    logging.getLogger("livekit").setLevel(logging.CRITICAL)
    if sys.argv[1:] == ["--listen"]:
        signal.signal(signal.SIGINT, signal.SIG_DFL)  # Stop without a traceback.
        asyncio.run(listen())
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("server", type=Path)
        parser.add_argument("speech", type=Path)
        parser.add_argument("--output", type=Path)
        asyncio.run(check(parser.parse_args()))
