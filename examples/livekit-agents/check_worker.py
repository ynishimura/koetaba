"""Dispatch an isolated AgentServer job to a local room and a shared VAD."""

import asyncio
import logging
import os
import secrets
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from check_local import publisher, server
from check_recovery import feed
from koetaba import StreamClosed, VadPool
from livekit import api
from livekit.agents import (
    Agent,
    AgentServer,
    AgentSession,
    JobContext,
    JobExecutorType,
    room_io,
)
from livekit.plugins.koetaba import KoetabaVAD
from shared_pool import RemotePool, serve

NAME = "koetaba-local"


async def run_job(ctx: JobContext):
    # AgentServer imports this entrypoint in a separate worker process.
    await ctx.connect()
    result = asyncio.get_running_loop().create_future()
    closed = asyncio.Event()
    states = []

    def failed(exc):
        if not result.done():
            result.set_exception(exc)
        session.shutdown(drain=False)

    pool = RemotePool(os.environ["KOETABA_TEST_SOCKET"])
    session = AgentSession(
        vad=KoetabaVAD(pool, on_error=failed),
        turn_handling={"turn_detection": "manual"},
    )

    @session.on("user_state_changed")
    def changed(event):
        states.append(event.new_state)
        if states[-2:] == ["speaking", "listening"] and not result.done():
            result.set_result(None)

    @session.on("close")
    def on_close(_):
        closed.set()

    async def notify(state):
        await ctx.room.local_participant.publish_data(
            state.encode(), reliable=True, topic=NAME
        )

    try:
        await session.start(
            agent=Agent(instructions="Listen."),
            room=ctx.room,
            room_options=room_io.RoomOptions(
                participant_identity="publisher",
                audio_output=False,
                text_input=False,
                text_output=False,
            ),
            record=False,
        )
        await notify("ready")
        try:
            await asyncio.wait_for(result, 20)
        except StreamClosed:
            # Wait for on_error's shutdown before reporting a clean failure.
            # Leave the exception (including socket details) inside the job.
            await asyncio.wait_for(closed.wait(), 5)
            await notify("stale-speech" if "speaking" in states else "unavailable")
        else:
            await notify("heard")
    finally:
        await session.aclose()
        ctx.shutdown()


async def dispatch(executable, speech, *, expected):
    keys = secrets.token_hex(12), secrets.token_urlsafe(32)
    events = asyncio.Queue()

    def on_data(packet):
        if packet.topic == NAME:
            events.put_nowait(packet.data)

    async with (
        server(executable, keys=keys) as (url, sender, _, admin),
        publisher(url, sender, on_data=on_data) as publish,
    ):
        _, source, _ = await publish("voice")
        worker = AgentServer(
            ws_url=url,
            api_key=keys[0],
            api_secret=keys[1],
            host="127.0.0.1",
            port=0,
            num_idle_processes=0,
            job_executor_type=JobExecutorType.PROCESS,
            multiprocessing_context="spawn",
            initialize_process_timeout=30,
        )
        worker.rtc_session(run_job, agent_name=NAME)
        registered = asyncio.Event()
        worker.on("worker_registered", lambda *_: registered.set())
        async with asyncio.TaskGroup() as group:
            group.create_task(worker.run())
            try:
                await registered.wait()
                await admin.agent_dispatch.create_dispatch(
                    api.CreateAgentDispatchRequest(agent_name=NAME, room="local-test")
                )
                if await events.get() != b"ready":
                    raise AssertionError("Dispatched agent did not start")
                await feed(source, bytes(48000) + speech + bytes(96000))
                if await asyncio.wait_for(events.get(), 10) != expected:
                    raise AssertionError("Unexpected dispatched agent outcome")
                await worker.drain(timeout=15)
                if not events.empty():
                    raise AssertionError("Unexpected events after job completion")
            finally:
                await worker.aclose()


async def main():
    # Keep external LiveKit credentials and model paths out of spawned jobs.
    for key in list(os.environ):
        if key.startswith("LIVEKIT_"):
            del os.environ[key]
    with (
        TemporaryDirectory(dir="/tmp") as tmp,
        VadPool(
            runtime_path=os.environ.pop("ORT_LIBRARY"),
            model_path=os.environ.pop("SILERO_MODEL"),
        ) as pool,
    ):
        path = Path(tmp) / "agent.sock"
        os.environ["KOETABA_TEST_SOCKET"] = str(path)
        executable = Path(sys.argv[1])
        speech = Path(sys.argv[2]).read_bytes()
        async with asyncio.timeout(75), serve(path, pool):
            await dispatch(executable, speech, expected=b"heard")
        stats = pool.stats()
        if not stats.succeeded or stats.inference_errors or stats.inflight:
            raise AssertionError(f"Unexpected shared worker results {stats}")
        print(
            "AgentServer dispatched a process, detected speech through IPC and drained"
        )
        async with asyncio.timeout(75):
            await dispatch(executable, speech, expected=b"unavailable")
        if pool.stats().succeeded != stats.succeeded:
            raise AssertionError("Stopped worker accepted audio")
        print("AgentServer reported the stopped worker and drained without speech")


if __name__ == "__main__":
    logging.getLogger("livekit").setLevel(logging.CRITICAL)
    asyncio.run(main())
