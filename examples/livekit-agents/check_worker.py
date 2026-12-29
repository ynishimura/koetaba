"""Dispatch isolated jobs in separate rooms to a single shared VAD worker."""

import argparse
import asyncio
import logging
import os
import secrets
import signal
import sys
from contextlib import AsyncExitStack
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import koetaba
from check_local import process, publisher, server
from check_recovery import feed
from livekit import api
from livekit.agents import (
    Agent,
    AgentServer,
    AgentSession,
    JobContext,
    JobExecutorType,
    inference,
    room_io,
)
from livekit.plugins.koetaba import release_idle_pages

NAME = "koetaba-local"


async def run_job(ctx: JobContext):
    from livekit.plugins.koetaba import KoetabaVAD

    # AgentServer imports this entrypoint in a separate worker process.
    tuned = os.environ["KOETABA_TEST_TUNED"] == "1"
    if tuned:
        import uvloop

        if not isinstance(asyncio.get_running_loop(), uvloop.Loop):
            raise AssertionError("The dispatched job did not inherit uvloop")
    if os.environ["KOETABA_TEST_TRIM"] == "1":
        release_idle_pages()
    await ctx.connect()
    result = asyncio.get_running_loop().create_future()
    closed = asyncio.Event()
    states = []

    def failed(exc):
        if not result.done():
            result.set_exception(exc)
        session.shutdown(drain=False)

    # A dispatcher can choose the SDK default for *new* rooms during an
    # outage. Keep the choice fixed for the lifetime of each session.
    fallback = ctx.job.metadata == "builtin"
    options = {}
    if ctx.job.metadata == "inline":
        options["vad"] = KoetabaVAD.inline(on_error=failed)
    elif not fallback:
        options["vad"] = KoetabaVAD.shared(
            os.environ["KOETABA_TEST_SOCKET"],
            on_error=failed,
            policy="builtin"
            if tuned or ctx.job.metadata in ("shared-sdk", "parent-sdk", "loop-sdk")
            else "plugin",
        )
    session = AgentSession(**options, turn_handling={"turn_detection": "manual"})
    if fallback and not isinstance(session.vad, inference.VAD):
        raise AssertionError("Expected the bundled detector in the fallback job")
    if not fallback and session.vad is not options["vad"]:
        raise AssertionError("The requested Koetaba detector was replaced")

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
        await notify(f"ready {os.getpid()}")
        try:
            await asyncio.wait_for(result, 40)
        except koetaba.PoolClosed:
            # Wait for on_error's shutdown before reporting a clean failure.
            # Leave the exception (including socket details) inside the job.
            await asyncio.wait_for(closed.wait(), 5)
            await notify("stale-speech" if "speaking" in states else "unavailable")
        else:
            if (
                ctx.job.metadata in ("parent-sdk", "loop-sdk")
                and "koetaba._native" in sys.modules
            ):
                raise AssertionError("A remote SDK job loaded the ONNX pool extension")
            await notify("builtin" if fallback else "heard")
    finally:
        await session.aclose()
        ctx.shutdown()


async def start_job(stack, admin, url, keys, room, *, metadata=""):
    events = asyncio.Queue()

    def on_data(packet):
        if packet.topic == NAME:
            events.put_nowait(packet.data)

    token = (
        api.AccessToken(*keys)
        .with_identity("publisher")
        .with_ttl(timedelta(minutes=2))
        .with_grants(api.VideoGrants(room_join=True, room=room, can_subscribe=False))
        .to_jwt()
    )
    publish = await stack.enter_async_context(publisher(url, token, on_data=on_data))
    _, source, _ = await publish("voice")
    await admin.agent_dispatch.create_dispatch(
        api.CreateAgentDispatchRequest(agent_name=NAME, room=room, metadata=metadata)
    )
    state, pid = (await events.get()).split()
    if state != b"ready" or int(pid) == os.getpid():
        raise AssertionError("Dispatched agent did not start in a child process")
    return source, events, pid


async def dispatch(executable, speech, *, expected, metadata=""):
    keys = secrets.token_hex(12), secrets.token_urlsafe(32)
    async with (
        server(executable, keys=keys) as (url, _, _, admin),
        AsyncExitStack() as stack,
    ):
        # Keep the existing spawn outage check. Healthy deployments exercise
        # the SDK's platform default, including forkserver on Linux.
        options = {}
        loop_worker = metadata == "loop-sdk"
        in_parent = loop_worker or metadata == "parent-sdk"
        shared = in_parent or metadata == "shared-sdk"
        tuned = os.environ["KOETABA_TEST_TUNED"] == "1"
        if shared or tuned:
            options["preload_modules"] = [
                "livekit.plugins.koetaba.vad",
                "koetaba.shared",
            ]
            if tuned:
                options["preload_modules"].append("preload_uvloop")
        elif expected == b"unavailable":
            options["multiprocessing_context"] = "spawn"
        worker = AgentServer(
            **options,
            ws_url=url,
            api_key=keys[0],
            api_secret=keys[1],
            host="127.0.0.1",
            port=0,
            # The first reservation can mark a cold server full before the
            # second dispatch arrives. Provide two slots for this local test.
            num_idle_processes=2,
            load_fnc=lambda: 0.0,
            job_executor_type=JobExecutorType.PROCESS,
            initialize_process_timeout=30,
        )
        pids = []
        if shared:
            from livekit.plugins.koetaba.worker import (
                LoopSileroWorker,
                SharedSileroWorker,
            )

            path = os.environ["KOETABA_TEST_SOCKET"]
            model = (
                LoopSileroWorker(path)
                if loop_worker
                else SharedSileroWorker(path, in_process=in_parent)
            )
            stack.push_async_callback(model.aclose)
            runners = []

            async def accept(request):
                pids.append(await model.start())
                if os.environ["KOETABA_TEST_TRIM"] == "1" and not runners:
                    release_idle_pages()
                runners.append(model._server if loop_worker else model._runner)
                await request.accept()

            worker.rtc_session(run_job, agent_name=NAME, on_request=accept)
        else:
            worker.rtc_session(run_job, agent_name=NAME)
        registered = asyncio.Event()
        worker.on("worker_registered", lambda *_: registered.set())
        async with asyncio.TaskGroup() as group:
            group.create_task(worker.run())
            try:
                await registered.wait()
                jobs = [
                    await start_job(
                        stack, admin, url, keys, f"local-test-{i}", metadata=metadata
                    )
                    for i in range(2 if expected == b"heard" else 1)
                ]
                if len({pid for _, _, pid in jobs}) != len(jobs):
                    raise AssertionError("Concurrent jobs shared a process")
                audio = bytes(48000) + speech + bytes(96000)
                for i, (source, events, _) in enumerate(jobs):
                    # The other job must stay quiet until its own turn.
                    quiet = jobs[i + 1 :]
                    await asyncio.gather(
                        feed(source, audio),
                        *(feed(other, bytes(len(audio))) for other, _, _ in quiet),
                    )
                    if await asyncio.wait_for(events.get(), 10) != expected:
                        raise AssertionError("Unexpected dispatched agent outcome")
                    if any(not queue.empty() for _, queue, _ in quiet):
                        raise AssertionError("Speech leaked into the silent room")
                if shared:
                    if (
                        len(pids) != 2
                        or pids[0] != pids[1]
                        or runners[0] is not runners[1]
                        or (pids[0] == os.getpid()) != in_parent
                        or pids[0] in {int(pid) for _, _, pid in jobs}
                    ):
                        raise AssertionError(
                            "Expected two jobs and one shared SDK worker"
                        )
                    if loop_worker:
                        counters = model.stats()
                        assert counters["succeeded"] > 0 and counters["errors"] == 0
                        await model.aclose()
                    elif in_parent:
                        # Stop the serving loop without stopping AgentServer.
                        model._control.send("stop")
                    else:
                        # A hard crash leaves a stale socket.
                        model._runner.kill()
                    if not loop_worker:
                        await asyncio.to_thread(model._runner.join, 5)
                    source, events, _ = await start_job(
                        stack, admin, url, keys, "after-restart", metadata=metadata
                    )
                    await feed(source, audio)
                    if (
                        len(runners) != 3
                        or runners[-1] is runners[0]
                        or (pids[-1] == pids[0]) != in_parent
                        or await asyncio.wait_for(events.get(), 10) != b"heard"
                    ):
                        raise AssertionError(
                            "New room did not use the replacement worker"
                        )
                if expected == b"unavailable":
                    source, events, _ = await start_job(
                        stack, admin, url, keys, "local-rollback", metadata="builtin"
                    )
                    await feed(source, audio)
                    if await asyncio.wait_for(events.get(), 10) != b"builtin":
                        raise AssertionError(
                            "New job failed to use the bundled detector"
                        )
                await worker.drain(timeout=15)
                if any(not queue.empty() for _, queue, _ in jobs):
                    raise AssertionError("Unexpected events after job completion")
            finally:
                await worker.aclose()


async def main(args):
    # Keep external LiveKit credentials and model paths out of spawned jobs.
    for key in list(os.environ):
        if key.startswith("LIVEKIT_"):
            del os.environ[key]
    os.environ["KOETABA_TEST_TUNED"] = "1" if args.matrix or args.job_uvloop else "0"
    os.environ["KOETABA_TEST_TRIM"] = "1" if args.trim else "0"
    if args.disable_preload:
        os.environ["LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE"] = "0"
    if args.shared_sdk or args.parent_sdk or args.loop_sdk:
        mode = (
            "loop-sdk"
            if args.loop_sdk
            else "parent-sdk"
            if args.parent_sdk
            else "shared-sdk"
        )
        with TemporaryDirectory(dir="/tmp") as tmp:
            os.environ["KOETABA_TEST_SOCKET"] = str(Path(tmp) / "agent.sock")
            async with asyncio.timeout(90):
                await dispatch(
                    args.server,
                    args.speech.read_bytes(),
                    expected=b"heard",
                    metadata=mode,
                )
        print(f"Two jobs shared {mode}. A fresh room used a replacement worker")
        return
    if args.inline:
        async with asyncio.timeout(75):
            await dispatch(
                args.server,
                args.speech.read_bytes(),
                expected=b"heard",
                metadata="inline",
            )
        print("Two independent job processes detected speech through inline VAD")
        return
    from koetaba import VadPool
    from koetaba.shared import serve

    runtime = os.environ.pop("ORT_LIBRARY")
    model = os.environ.pop("SILERO_MODEL")
    with (
        TemporaryDirectory(dir="/tmp") as tmp,
        VadPool(runtime_path=runtime, model_path=model) as pool,
    ):
        path = Path(tmp) / "agent.sock"
        os.environ["KOETABA_TEST_SOCKET"] = str(path)
        executable = args.server
        speech = args.speech.read_bytes()
        async with asyncio.timeout(75), serve(path, pool):
            await dispatch(executable, speech, expected=b"heard")
        stats = pool.stats()
        if not stats.succeeded or stats.inference_errors or stats.inflight:
            raise AssertionError(f"Unexpected shared worker results {stats}")
        print(
            "Two concurrent AgentServer processes detected speech in their own rooms and drained"
        )
        async with asyncio.timeout(75):
            await dispatch(executable, speech, expected=b"unavailable")
        if pool.stats().succeeded != stats.succeeded:
            raise AssertionError("Stopped worker accepted audio")
        print("AgentServer reported the stopped worker. A new room used bundled Silero")
        # A new worker on the same path must accept fresh jobs. Never replay
        # an interrupted call into the replacement model.
        if args.native:
            restart = process(
                args.native,
                path,
                expected_exit=-signal.SIGINT,
                ORT_LIBRARY=runtime,
                SILERO_MODEL=str(args.matrix),
            )
        else:
            restart = process(
                sys.executable,
                "-m",
                "koetaba",
                "serve",
                path,
                "--runtime",
                runtime,
                "--model",
                args.matrix or model,
                *(["--uvloop", "--max-wait-us", "1800"] if args.matrix else []),
            )
        async with asyncio.timeout(75), restart as replacement:
            if await replacement.stdout.readline() != f"Listening on {path}\n".encode():
                raise AssertionError("Replacement worker did not start")
            await dispatch(executable, speech, expected=b"heard")
        print("Two new rooms detected speech through the replacement worker")


if __name__ == "__main__":
    logging.getLogger("livekit").setLevel(logging.CRITICAL)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("server", type=Path)
    parser.add_argument("speech", type=Path)
    parser.add_argument(
        "--matrix",
        type=Path,
        help="test the optimized Linux setup and restart with this model",
    )
    parser.add_argument("--disable-preload", action="store_true")
    parser.add_argument(
        "--trim", action="store_true", help="release idle heap pages in parent and jobs"
    )
    parser.add_argument(
        "--job-uvloop", action="store_true", help="check uvloop in dispatched jobs"
    )
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument(
        "--loop-sdk",
        action="store_true",
        help="share the SDK worker on the AgentServer loop",
    )
    modes.add_argument(
        "--parent-sdk",
        action="store_true",
        help="share one SDK worker thread in the AgentServer process",
    )
    modes.add_argument(
        "--shared-sdk",
        action="store_true",
        help="share the SDK model in a forkserver child",
    )
    modes.add_argument(
        "--inline", action="store_true", help="dispatch jobs without a worker"
    )
    modes.add_argument(
        "--native", type=Path, help="restart with the Rust shared_worker executable"
    )
    arguments = parser.parse_args()
    if arguments.trim and not arguments.loop_sdk:
        parser.error("--trim requires --loop-sdk")
    if arguments.native and not arguments.matrix:
        parser.error("--native requires --matrix")
    asyncio.run(main(arguments))
