"""Call a LiveKit AgentServer in many rooms at once.

Every call is a room with a caller who publishes speech over WebRTC and a job
in a process of its own, which hears it with an AgentSession. By default callers
leave at staggered moments and new rooms replace them. AgentServer, its jobs and
the shared worker have CPUs of their own. LiveKit Server and the callers use
the rest. See ROOMS.md.
"""

import argparse
import asyncio
import json
import logging
import math
import os
import signal
import sys
import time
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [
    str(ROOT / "examples/livekit-agents/src/livekit/plugins/koetaba/_replay"),
    str(ROOT / "examples/livekit-go"),
    str(ROOT / "benchmarks/pipecat"),
]
from checks import identity, timing

# Jobs import this file. Everything that costs memory is imported where it is used.
NAME, CALLER = "koetaba-rooms", "caller"
PRELOAD = "LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE"
RATE, WINDOW = 16000, 512
PERIOD = 4.16  # Seconds from one utterance to the next.
SETTLE = 10.0  # Seconds between the last first call and the measurement.
LIMIT_MS = 20
DIFFER = 0.001  # of the utterances, for audio that WebRTC lost on a busy host
ARMS = {
    "D": "LiveKit's bundled detector",
    "S": "Shared worker, bundled rules",
    "L": "Bundled detector on the loop of AgentServer",
    "P": "Paired windows on the loop of AgentServer",
    "T": "Paired windows on a thread of AgentServer",
    "M": "Paired windows on multiple threads of AgentServer",
    "I": "Koetaba inline in the job",
    "A": "livekit-plugins-silero",
    "B": "Koetaba in every job",
    "C": "Shared worker, plugin rules",
    "F": "Shared worker killed halfway, jobs fall back",
}
clock = time.monotonic  # The same clock in every process of a host.
logging.getLogger("livekit").setLevel(logging.CRITICAL)
logging.getLogger("livekit.agents").setLevel(logging.ERROR)


def prewarm(proc):
    """Load the plugin's model before a call arrives, as its examples do."""
    from livekit.plugins import silero

    proc.userdata["vad"] = silero.VAD.load()


def job_groups(cpus, calls, width):
    """Give replacement jobs the same CPUs as the calls they replace."""
    if width is None:
        return []
    return [
        [cpus[(slot * width + i) % len(cpus)] for i in range(width)]
        for slot in range(calls)
    ]


def worker_cpu(cpus, arm, index):
    """Only pin the T selector thread, within the existing agent budget."""
    return sorted(cpus)[index] if arm == "T" and index is not None else None


def worker_socket(plan, slot):
    # A replacement call keeps its slot and opens a new connection.
    if plan["arm"] == "M":
        return f"{plan['socket']}.{slot % len(plan['worker_cpus'])}"
    return plan["socket"]


def worker_totals(rows):
    if len(rows) == 1:
        return rows[0]
    fields = (
        "connections",
        "succeeded",
        "errors",
        "paired",
        "active_streams",
        "resets",
        "model_cpu_ns",
    )
    return {key: sum(row[key] for row in rows) for key in fields} | {"threads": rows}


def bind_job(cpus):
    """Bind this Linux job process before connecting to its room."""
    # Linux affinity is per thread. The SDK may have started threads before
    # calling our entry point. New threads inherit their creator's mask.
    for task in Path("/proc/self/task").iterdir():
        with suppress(ProcessLookupError):
            os.sched_setaffinity(int(task.name), cpus)


async def run_job(ctx):
    from contextlib import ExitStack

    from livekit.agents import Agent, AgentSession, inference, room_io, vad

    plan = json.loads(os.environ["ROOMS_PLAN"])
    if os.environ.get(PRELOAD, "unset") != plan["preload"]:
        raise RuntimeError("The job did not inherit the requested model preload")
    if plan["job_uvloop"]:
        import uvloop

        if not isinstance(asyncio.get_running_loop(), uvloop.Loop):
            raise RuntimeError("The job did not inherit uvloop")
    row = {"pid": os.getpid(), "started": clock(), "errors": [], "states": []}
    slot = int(ctx.job.metadata.split("-")[0])
    if groups := plan["job_groups"]:
        bind_job(groups[slot])
        row["cpus"] = sorted(os.sched_getaffinity(0))
    due, late = [], []
    closed = asyncio.Event()

    def failed(exc):
        row["errors"].append(type(exc).__name__)
        session.shutdown(drain=False)

    pools, options = ExitStack(), {}
    if plan["arm"] == "A":
        options["vad"] = ctx.proc.userdata["vad"]
    elif plan["arm"] != "D":
        from livekit.plugins.koetaba import KoetabaVAD, silero_pool

        if plan["arm"] == "I":
            options["vad"] = KoetabaVAD.inline(on_error=failed)
        elif plan["arm"] == "B":
            pool = pools.enter_context(silero_pool())
            options["vad"] = KoetabaVAD.silero_defaults(pool, on_error=failed)
        else:
            options["vad"] = KoetabaVAD.shared(
                worker_socket(plan, slot),
                on_error=failed,
                policy="plugin" if plan["arm"] == "C" else "builtin",
                paired=plan["arm"] in ("P", "T", "M"),
                fallback=plan["arm"] == "F",
            )
    session = AgentSession(
        **options, turn_handling={"turn_detection": "manual"}, user_away_timeout=None
    )
    detector = session.vad
    if plan["arm"] == "D":
        if not isinstance(detector, inference.VAD) or detector.model != "silero":
            raise RuntimeError("The bundled detector is not active")
    elif detector is not options["vad"]:
        raise RuntimeError("The session replaced the detector")
    row["detector"] = type(detector).__module__
    open_stream = detector.stream

    class Observed:
        """Time each window from the frame that completes it to its event."""

        def __init__(self):
            self.stream, self.samples = open_stream(), 0
            self.flush, self.aclose = self.stream.flush, self.stream.aclose

        def push_frame(self, frame):
            if frame.sample_rate != RATE:
                raise ValueError(f"Unexpected sample rate {frame.sample_rate}")
            self.samples += frame.samples_per_channel
            now = clock()
            while WINDOW * (len(due) + 1) <= self.samples:
                due.append(now)
            self.stream.push_frame(frame)

        async def __aiter__(self):
            async for event in self.stream:
                if event.type == vad.VADEventType.INFERENCE_DONE:
                    late.append(round(1000 * (clock() - due[len(late)]), 3))
                yield event

    detector.stream = Observed
    session.on(
        "user_state_changed", lambda e: row["states"].append((clock(), e.new_state))
    )
    session.on("close", lambda _: closed.set())
    await ctx.connect()
    await session.start(
        agent=Agent(instructions="Listen."),
        room=ctx.room,
        room_options=room_io.RoomOptions(
            participant_identity=CALLER,
            audio_input=room_io.AudioInputOptions(sample_rate=RATE),
            audio_output=False,
            text_input=False,
            text_output=False,
        ),
        record=False,
    )
    row["ready"] = clock()
    await closed.wait()
    row |= {"closed": clock(), "due": [round(t, 3) for t in due], "late": late}
    row["fallback"] = str(getattr(detector, "fallback_reason", None) or "")
    save_job(Path(plan["folder"]), ctx.job.metadata, row)
    pools.close()
    ctx.shutdown()


def save_job(folder, name, row):
    """The driver reads a report as soon as it exists, so it has to be whole then."""
    path = folder / f"job-{name}.part"
    path.write_text(json.dumps(row))
    path.rename(path.with_suffix(".json"))


async def agent_server():
    from livekit.agents import AgentServer

    plan = json.loads(os.environ["ROOMS_PLAN"])
    arm = plan["arm"]
    preload = {
        "D": [],
        "A": ["livekit.plugins.silero"],
        "I": ["livekit.plugins.koetaba.vad"],
        "B": ["livekit.plugins.koetaba.vad"],
    }.get(arm, ["livekit.plugins.koetaba.vad", "koetaba.shared"])
    if plan["job_uvloop"]:
        preload.append("preload_uvloop")
    workers = []
    if arm in ("L", "P"):
        from livekit.plugins.koetaba.worker import LoopSileroWorker

        workers = [LoopSileroWorker(plan["socket"])]
    elif arm in ("T", "M"):
        from livekit.plugins.koetaba.worker import SharedSileroWorker

        workers = [
            SharedSileroWorker(worker_socket(plan, i), in_process=True, cpu=cpu)
            for i, cpu in enumerate(plan.get("worker_cpus", [plan["worker_cpu"]]))
        ]
    server = AgentServer(
        preload_modules=preload,
        setup_fnc=prewarm if arm == "A" else None,
        ws_url=plan["url"],
        api_key=plan["keys"][0],
        api_secret=plan["keys"][1],
        host="127.0.0.1",
        port=0,
        # Take every call of the plan. The SDK would refuse some on a busy host.
        load_fnc=lambda: 0.0,
    )

    async def accept(request):
        for worker in workers:
            await worker.start()
        await request.accept()

    server.rtc_session(run_job, agent_name=NAME, on_request=accept)
    server.on("worker_registered", lambda *_: print("registered", flush=True))
    stop = asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGINT, stop.set)
    async with asyncio.TaskGroup() as tasks:
        running = tasks.create_task(server.run())
        await stop.wait()
        await server.drain(timeout=20)
        await server.aclose()
        if workers:
            # Read counters only after all jobs have drained, outside the measurement.
            stats = worker_totals([worker.stats() for worker in workers])
            (Path(plan["folder"]) / "loop.json").write_text(json.dumps(stats))
            for worker in workers:
                await worker.aclose()
        running.cancel()


async def callers():
    """Publish every caller. Print each call when it is over."""
    from aiohttp import ClientError
    from check_local import access
    from livekit import api, rtc

    plan = json.loads(os.environ["ROOMS_PLAN"])
    voice = Path(plan["voice"]).read_bytes()
    period = voice.ljust(round(PERIOD * RATE) * 2, b"\0")
    step = RATE // 25 * 2  # 40 ms, a whole number of which fill a period
    url, keys, slots = plan["url"], plan["keys"], plan["calls"]
    refused = (
        rtc.ConnectError,
        rtc.participant.PublishTrackError,
        api.TwirpError,
        ClientError,
    )

    async def call(admin, slot, generation, end):
        name = f"{slot}-{generation}"
        room = rtc.Room()
        token = access(keys, CALLER, publish=True, minutes=90, room=name)
        source = rtc.AudioSource(RATE, 1, queue_size_ms=100)
        row = {"call": name}
        try:
            await room.connect(url, token, rtc.RoomOptions(auto_subscribe=False))
            await room.local_participant.publish_track(
                rtc.LocalAudioTrack.create_audio_track("voice", source),
                rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE),
            )
            row["dispatched"] = clock()
            await admin.agent_dispatch.create_dispatch(
                api.CreateAgentDispatchRequest(
                    agent_name=NAME, room=name, metadata=name
                )
            )
            start, sent, behind = clock(), 0, 0.0
            while clock() < end:
                at = sent % len(period)
                data = period[at : at + step]
                await source.capture_frame(
                    rtc.AudioFrame(data, RATE, 1, len(data) // 2)
                )
                sent += len(data)
                # The queue is empty, and the track silent, once this is above 0.
                behind = max(behind, clock() - start - sent / 2 / RATE)
            row |= {"start": start, "end": clock(), "behind_s": round(behind, 3)}
        except refused as exc:  # Report it, and let the other calls go on.
            row["failed"] = type(exc).__name__
        finally:
            print(json.dumps(row), flush=True)
            await room.disconnect()
            await source.aclose()

    async def slot_calls(admin, slot):
        await asyncio.sleep(plan["start"] + slot * plan["ramp"] - clock())
        if plan["turnover"] is None:
            await call(admin, slot, 0, plan["finish"])
            return
        # The first call of a slot ends early, so that later ones never coincide.
        end = plan["begin"] + plan["turnover"] * (slot + 0.5) / slots
        generation = 0
        while True:
            last = end >= plan["begin"] + plan["seconds"]
            await call(admin, slot, generation, plan["finish"] if last else end)
            if last:
                return
            generation, end = generation + 1, end + plan["turnover"]

    async with api.LiveKitAPI(url, *keys) as admin, asyncio.TaskGroup() as tasks:
        for slot in range(slots):
            tasks.create_task(slot_calls(admin, slot))


def utterances(call, job, speech):
    """Compare what the caller said with the states of the session.

    Returns the delay of each start and the number of differences. Speech
    while the job was starting or the caller was leaving does not count.
    """
    onset, length = speech
    delays, wrong = [], 0
    said = []
    at = call["start"] + onset
    while at + length + 1.5 <= call["end"]:
        if at >= job["ready"] + 0.5:
            said.append(at)
        at += PERIOD
    for at in said:
        states = [
            (t, state)
            for t, state in job["states"]
            if at - 0.1 <= t < at + PERIOD - 0.1
        ]
        if [state for _, state in states] != ["speaking", "listening"]:
            wrong += 1
        else:
            delays.append(1000 * (states[0][0] - at))
    return delays, len(said), wrong


def reconcile(plan, calls, jobs, speech):
    """Match every call with its job. Return minutes, totals and what is missing."""
    problems = []
    begin, seconds = plan["begin"], plan["seconds"]
    minutes = [[] for _ in range(math.ceil(seconds / 60))]
    first, ready, delays, gaps = [], [], [], []
    said = differ = windows = 0
    spans = []
    for name, call in calls.items():
        if "failed" in call:
            problems.append(f"call {name} failed with {call['failed']}")
            continue
        job = jobs.get(name)
        if job is None:
            problems.append(f"call {name} had no job")
            continue
        if job["errors"]:
            problems.append(f"job {name} failed with {job['errors']}")
            continue
        if groups := plan.get("job_groups"):
            expected = groups[int(name.split("-")[0])]
            if job.get("cpus") != sorted(expected):
                problems.append(f"job {name} did not run on {expected}")
        done = len(job["late"])
        # LiveKit adds half a second of silence when a caller leaves and closes
        # the session, perhaps with the last windows of the call on their way.
        lost = sum(at < call["end"] for at in job["due"][done:])
        if not done or lost > 2:
            problems.append(f"job {name} returned {done} windows and lost {lost}")
            continue
        heard = done * WINDOW / RATE
        if heard < call["end"] - job["ready"] - 1.5:
            problems.append(f"job {name} heard {heard:.1f} s")
        spans.append((job["ready"], call["end"]))
        ready.append(1000 * (job["ready"] - call["dispatched"]))
        first.append(job["late"][0])
        gaps += [b - a for a, b in zip(job["due"], job["due"][1:], strict=False)]
        found, count, wrong = utterances(call, job, speech)
        if plan.get("quick"):
            if job["ready"] > begin or call["end"] < begin + seconds:
                problems.append(f"job {name} did not cover the measurement")
            if not count:
                problems.append(f"job {name} had no complete utterance")
        delays += found
        said += count
        differ += wrong
        for at, late in zip(job["due"], job["late"], strict=False):
            if 0 <= at - begin < seconds:
                minutes[int(at - begin) // 60].append(late)
                windows += 1
    if differ > said * DIFFER:
        problems.append(f"the jobs missed or split {differ} of {said} utterances")
    if extra := jobs.keys() - calls.keys():
        problems.append(f"{len(extra)} jobs had no call")
    if plan.get("quick") and len(calls) != plan["calls"]:
        problems.append(f"expected {plan['calls']} calls, got {len(calls)}")
    rows = []
    for i, values in enumerate(minutes):
        start = begin + 60 * i
        end = min(start + 60, begin + seconds)
        active = sum(max(0, min(b, end) - max(a, start)) for a, b in spans)
        rows.append(
            {"minute": i + 1, "mean_calls": round(active / (end - start), 2)}
            | (timing(values) if values else {"n": 0})
        )
        # A new job needs a moment to start, so a slot is not always in a call.
        if active < 0.9 * plan["calls"] * (end - start):
            problems.append(f"minute {i + 1} had {rows[-1]['mean_calls']} calls")
    samples = {
        "events_ms": [x for values in minutes for x in values],
        "first_event_ms": first,
        "dispatch_to_ready_ms": ready,
        "speech_start_ms": delays,
        "frame_gap_ms": [1000 * x for x in gaps],
    }
    return {
        "minutes": rows,
        "windows": windows,
        "utterances": said,
        "missed_or_split": differ,
        "problems": problems,
        **{name: timing(values) for name, values in samples.items() if values},
    }


def verdict(report):
    """Say whether this run is evidence at all, and whether it met the limit."""
    plan, problems = report["plan"], list(report["problems"])
    if len(report["minutes"]) * 60 < plan["seconds"] or any(
        not row["n"] for row in report["minutes"]
    ):
        problems.append("a minute is missing")
    if report["detectors"] != [
        "livekit.agents.inference.vad"
        if plan["arm"] == "D"
        else "livekit.plugins.silero.vad"
        if plan["arm"] == "A"
        else "livekit.plugins.koetaba.vad"
    ]:
        problems.append(f"unexpected detectors {report['detectors']}")
    if report["behind_s"] > 0.5:
        problems.append(f"a caller fell {report['behind_s']} s behind")
    if report["left_over"]:
        problems.append(f"{report['left_over']} processes were left over")
    if plan["arm"] in "SC":
        pool = report["worker"]["pool"]
        if pool["queue_full"] or pool["inference_errors"] or pool["inflight"]:
            problems.append(f"the worker did not finish its work: {pool}")
    if plan["arm"] in ("L", "P", "T", "M"):
        worker = report["worker"]
        # Counters also include warm-up and drain, unlike measured windows.
        if (
            not worker
            or worker["errors"]
            or worker.get("active_streams")
            or worker["connections"] < report["jobs"]
            or worker["succeeded"] < report["windows"]
        ):
            problems.append(f"incomplete parent worker results: {worker}")
        elif plan.get("worker_cpu") is not None and worker.get("cpus") != [
            plan["worker_cpu"]
        ]:
            problems.append(f"unexpected worker CPUs: {worker.get('cpus')}")
        elif (
            plan["arm"] != "L"
            and not 0 < worker.get("paired", 0) <= worker["succeeded"] // 2
        ):
            problems.append(f"unexpected number of paired requests: {worker}")
        if plan["arm"] == "M":
            threads = (worker or {}).get("threads", [])
            if len(threads) != len(plan["worker_cpus"]) or any(
                not row["connections"]
                or not 0 < row["paired"] <= row["succeeded"] // 2
                or (cpu is not None and row.get("cpus") != [cpu])
                for cpu, row in zip(plan["worker_cpus"], threads, strict=True)
            ):
                problems.append(f"incomplete or misplaced worker threads: {threads}")
    over = [row["minute"] for row in report["minutes"] if row.get("p99", 0) > LIMIT_MS]
    return {
        "complete": not problems,
        "problems": problems,
        "minutes_over_limit": over,
        "within_limit": not problems
        and not over
        and report["events_ms"]["p99"] <= LIMIT_MS,
    }


def tree(processes):
    """CPU seconds of the processes and all their children, also ended ones."""
    import psutil

    while True:
        try:
            family = [p for m in processes for p in [m, *m.children(recursive=True)]]
            return sum(sum(p.cpu_times()[:4]) for p in family)
        except psutil.NoSuchProcess:
            continue  # A job ended. Its parent has its time now.


def memory(processes):
    """PSS counts a page that several processes share once."""
    import psutil

    pss = files = count = 0
    for process in processes:
        for child in [process, *process.children(recursive=True)]:
            try:
                rows = Path(f"/proc/{child.pid}/smaps_rollup").read_text().splitlines()
                files += child.num_fds()
            except (FileNotFoundError, ProcessLookupError, psutil.NoSuchProcess):
                continue  # It ended since the list was made.
            count += 1
            pss += next(int(row.split()[1]) for row in rows if row.startswith("Pss:"))
    return pss, files, count


def spent(before, after):
    """What the agents, the worker, the callers and LiveKit Server used."""
    names = (
        "agents_cpu_s",
        "worker_cpu_s",
        "callers_cpu_s",
        "server_cpu_s",
        "parent_cpu_s",
    )
    used = {
        name: round(b - a, 2)
        for name, a, b in zip(names, before[:-1], after[:-1], strict=True)
    }
    # The parent and its descendants are already included in agents_cpu_s.
    used["children_cpu_s"] = round(used["agents_cpu_s"] - used["parent_cpu_s"], 2)
    if after[-1]:
        batches = after[-1].batches - before[-1].batches
        windows = after[-1].succeeded - before[-1].succeeded
        used |= {
            "windows_per_batch": round(windows / max(1, batches), 3),
            "waiting": after[-1].queued,
        }
    return used


PEAKS = ("pss_kib", "pss_mib", "open_files", "processes")


def peaks(samples):
    pss, files, count = map(max, zip(*samples, strict=True))
    return {
        "pss_kib": pss,
        "pss_mib": pss // 1024,
        "open_files": files,
        "processes": count,
    }


def agent_environment(plan):
    """check_local.process strips all LIVEKIT_* variables, including SDK settings."""
    variables = {"ROOMS_PLAN": json.dumps(plan)}
    if plan["preload"] != "unset":
        variables[PRELOAD] = plan["preload"]
    return variables


async def read_calls(publishing):
    """Read each call when it ends. A full pipe would stop all the callers."""
    calls = {}
    while line := await publishing.stdout.readline():
        row = json.loads(line)
        calls[row["call"]] = row
    if await publishing.wait():
        raise RuntimeError("The callers failed")
    return calls


async def finished_calls(calls, timeout):
    """Avoid waiting indefinitely when WebRTC cannot establish a media path."""
    try:
        async with asyncio.timeout(timeout):
            return await calls
    except TimeoutError:
        raise TimeoutError(
            "Callers stalled. Check the local WebRTC network interfaces."
        ) from None


def speech_bounds(voice):
    """Where the sound of the fixture starts, and how long it lasts, in seconds."""
    from array import array

    samples = array("h", voice)
    loud = [i for i, x in enumerate(samples) if abs(x) > 500]
    return loud[0] / RATE, (loud[-1] - loud[0]) / RATE


@asynccontextmanager
async def stopping(finished):
    """Keep the report of a run whose processes did not stop as they should."""
    try:
        yield
    except RuntimeError as failed:
        if finished() is None:
            raise
        finished()["problems"].append(str(failed))


def schedule(args, slots, now):
    """Use a whole speech period to settle after the quick ramp."""
    ramp, lead, settle, drain = (
        (0.125, 1, PERIOD, 1) if args.quick else (0.5, 3, SETTLE, 5)
    )
    start = now + lead
    begin = start + slots * ramp + settle
    return {
        "ramp": ramp,
        "start": start,
        "begin": begin,
        "finish": begin + args.seconds + drain,
    }


async def trial(args, arm, slots, cpus):
    import psutil
    from check_local import process, server
    from koetaba.shared import RemotePool
    from livekit.plugins.koetaba import _replay

    ours, theirs = cpus
    keys = os.urandom(6).hex(), os.urandom(24).hex()
    report = None
    async with stopping(lambda: report), AsyncExitStack() as stack:
        folder = Path(stack.enter_context(TemporaryDirectory(dir="/tmp")))
        _replay.fixture(folder)
        voice = folder / "16000.raw"
        settings = {
            "arm": arm, "calls": slots, "seconds": args.seconds,
            "turnover": args.turnover, "quick": args.quick, "preload": args.preload,
            "job_uvloop": args.job_uvloop,
            "job_groups": job_groups(sorted(ours), slots, args.job_cpus),
            "worker_cpu": worker_cpu(ours, arm, args.worker_cpu),
            "cpus": len(ours), "load_cpus": len(theirs),
        }  # fmt: skip
        if arm == "M":
            start, count = args.worker_cpu, args.worker_threads
            settings["worker_cpus"] = (
                [None] * count if start is None else sorted(ours)[start : start + count]
            )
        plan = settings | {
            "folder": str(folder),
            "voice": str(voice),
            "socket": str(folder / "vad.sock"),
            "keys": keys,
        }
        os.sched_setaffinity(0, theirs)
        # The jobs may send their media to any address of this host.
        url, *_ = await stack.enter_async_context(server(args.server, keys=keys))
        plan["url"] = url
        os.sched_setaffinity(0, ours)
        measured, shared = [], arm in "SC"
        if shared or arm == "F":
            model = await stack.enter_async_context(
                process(sys.executable, "-m", "koetaba", "serve", plan["socket"], "--livekit",
                        expected_exit=-signal.SIGKILL if arm == "F" else 0)
            )  # fmt: skip
            line = await model.stdout.readline()
            if not line.startswith(b"Listening"):
                raise RuntimeError("The shared worker did not start")
            if shared:
                measured.append(psutil.Process(model.pid))
        agents = await stack.enter_async_context(
            process(
                sys.executable, __file__, "--role", "agents", **agent_environment(plan)
            )
        )
        if await agents.stdout.readline() != b"registered\n":
            raise RuntimeError("AgentServer did not register")
        measured.append(psutil.Process(agents.pid))
        os.sched_setaffinity(0, theirs)
        await asyncio.sleep(1 if args.quick else 5)  # Let the idle processes start.
        idle = memory(measured)
        plan |= schedule(args, slots, clock())
        publishing = await stack.enter_async_context(
            process(sys.executable, __file__, "--role", "callers",
                    ROOMS_PLAN=json.dumps(plan))
        )  # fmt: skip
        reading = asyncio.create_task(read_calls(publishing))
        await asyncio.sleep(plan["begin"] - clock())
        lost = plan["begin"] + args.seconds / 2
        if arm == "F":
            asyncio.get_running_loop().call_at(lost, model.kill)
        load = [psutil.Process(publishing.pid)]
        executable = str(args.server.resolve())
        media = [p for p in psutil.Process().children() if p.exe() == executable]

        async def mark():
            """CPU time and the counters of the worker until now."""
            pool = (await RemotePool(plan["socket"]).stats()).pool if shared else None
            groups = measured[-1:], measured[:-1], load, media
            parent = sum(measured[-1].cpu_times()[:2])
            return *map(tree, groups), parent, pool

        started = clock()
        marks, usage = [await mark()], []
        while (left := plan["begin"] + args.seconds - clock()) > 0:
            end = clock() + min(60, left)
            samples = []
            while (now := clock()) < end:
                samples.append(memory(measured))
                await asyncio.sleep(min(1 if args.quick else 10, end - now))
            ended = clock()
            marks.append(await mark())
            usage.append(spent(*marks[-2:]) | peaks(samples))
        calls = await finished_calls(reading, timeout=6 if args.quick else None)
        paths = [folder / f"job-{name}.json" for name in calls]
        for _ in range(50 if args.quick else 200):
            if all(path.exists() for path in paths):
                break
            await asyncio.sleep(0.1)
        jobs = {
            path.stem.removeprefix("job-"): json.loads(path.read_text())
            for path in folder.glob("job-*.json")
        }
        worker = None
        if shared:
            stats = await RemotePool(plan["socket"]).stats()
            worker = stats._asdict() | {"pool": stats.pool._asdict()}
        family = [p for m in measured for p in [m, *m.children(recursive=True)]]
        # Every call of the last minute ends at once. Give their jobs time.
        agents.send_signal(signal.SIGINT)
        with suppress(TimeoutError):
            async with asyncio.timeout(10 if args.quick else 90):
                await agents.wait()
        if arm in ("L", "P", "T", "M") and (folder / "loop.json").exists():
            worker = json.loads((folder / "loop.json").read_text())
        report = {
            "plan": settings,
            "measurement_s": round(ended - started, 6),
            "start_lag_s": round(started - plan["begin"], 6),
            "environment": identity(),
            **reconcile(plan, calls, jobs, speech_bounds(voice.read_bytes())),
            "jobs": len(jobs),
            "job_processes": len({job["pid"] for job in jobs.values()}),
            "detectors": sorted({job["detector"] for job in jobs.values()}),
            "behind_s": max(call.get("behind_s", 0) for call in calls.values()),
            "idle_pss_mib": idle[0] // 1024,
            "idle_pss_kib": idle[0],
            "usage": spent(marks[0], marks[-1])
            | {key: max(row[key] for row in usage) for key in PEAKS},
            "worker": worker,
        }
        if arm == "F":
            moved = {name for name, job in jobs.items() if job["fallback"]}
            later = {name for name, call in calls.items() if call["end"] > lost + 0.5}
            report["moved"] = len(moved)
            if moved != later:
                report["problems"].append(f"{len(moved ^ later)} jobs did not move")
        for row, used in zip(report["minutes"], usage, strict=True):
            row |= used
    alive = psutil.wait_procs(family, timeout=5)[1]
    for child in alive:
        child.kill()
    report["left_over"] = len(alive)
    return report | {"verdict": verdict(report)}


def line(report):
    """One line for the terminal."""
    plan, used, found = report["plan"], report["usage"], report["verdict"]
    cpu = used["agents_cpu_s"] + used["worker_cpu_s"]
    worst = max(row.get("p99", 0) for row in report["minutes"])
    state = "INCOMPLETE: " + "; ".join(found["problems"][:3])
    if found["complete"]:
        state = f"{'within' if found['within_limit'] else 'over'} {LIMIT_MS} ms"
    label = f"Quick {plan['seconds']} s without turnover, " if plan.get("quick") else ""
    interval = f"{report['windows']} windows" if label else f"worst minute {worst} ms"
    return (
        f"{label}{ARMS[plan['arm']]}, {plan['calls']} calls, {report['jobs']} jobs: "
        f"CPU {cpu:.2f} s (parent {used['parent_cpu_s']:.2f} s, "
        f"children {used['children_cpu_s']:.2f} s), {used['pss_kib'] / 1024:.2f} MiB, "
        f"p99 {report.get('events_ms', {}).get('p99')} ms, {interval}, "
        f"{used.get('windows_per_batch', 1)} windows a batch, {state}, "
        f"elapsed {report['elapsed_s']:.1f} s"
    )


def series(args):
    """Run every detector at every load. Turn the order around in every round."""
    from capacity import fingerprint

    every = sorted(os.sched_getaffinity(0))
    cpus = set(every[: args.cpus]), set(every[args.cpus :])
    if not cpus[1]:
        raise SystemExit("Leave at least one CPU for LiveKit Server and the callers")
    result = {"schema": 1, "fingerprint": fingerprint(), "runs": []}
    for number in range(args.rounds):
        for slots in args.calls:
            for arm in args.arms[:: -1 if number % 2 else 1]:
                started = clock()
                report = asyncio.run(trial(args, arm, slots, cpus))
                report["elapsed_s"] = round(clock() - started, 3)
                result["runs"].append({"round": number} | report)
                args.output.write_text(json.dumps(result, indent=1) + "\n")
                print(line(report), flush=True)
    return result


def summary(files):
    """A table of every detector against the first one in the same rounds."""
    cells, first = {}, None
    settings = {}
    common = (
        "seconds",
        "turnover",
        "quick",
        "cpus",
        "load_cpus",
        "job_groups",
        "job_uvloop",
        "preload",
    )
    for number, path in enumerate(files):
        for run in json.loads(path.read_text())["runs"]:
            plan = run["plan"]
            arm, calls = plan["arm"], plan["calls"]
            trial = tuple(plan.get(k) for k in common)
            placement = plan.get("worker_cpu"), plan.get("worker_cpus")
            if (
                settings.setdefault(calls, trial) != trial
                or settings.setdefault((calls, arm), placement) != placement
            ):
                return (
                    f"Different settings at {calls} calls. Summarize these trials separately.",
                    False,
                )
            first = first or arm
            cells.setdefault((calls, arm), {})[number, run["round"]] = run
    lines = [
        "| Calls | Detector | Complete runs | CPU time | Change | Memory | Change | Event p99 | Change | Highest p99 | Events over 20 ms |",
        "| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    enough = True
    for (calls, arm), runs in sorted(
        cells.items(), key=lambda c: (c[0][0], c[0][1] != first, c[0][1])
    ):
        other = cells.get((calls, first), {})
        both = [
            (run, other[key])
            for key, run in sorted(runs.items())
            if run["verdict"]["complete"]
            and key in other
            and other[key]["verdict"]["complete"]
        ]
        row = f"| {calls} | {ARMS[arm]} | {len(both)}/{len(runs)} |"
        if not both:
            enough = False
            lines.append(row + " |" * 8)
            continue

        def cpu(run):
            return run["usage"]["agents_cpu_s"] + run["usage"]["worker_cpu_s"]

        def memory(run):
            used = run["usage"]
            return used["pss_kib"] / 1024 if "pss_kib" in used else used["pss_mib"]

        def p99(run):
            return run["events_ms"]["p99"]

        for value, form in (
            (cpu, "{:.1f} s"),
            (memory, "{:.0f} MiB"),
            (p99, "{:.3f} ms"),
        ):
            changes = [100 * value(a) / value(b) - 100 for a, b in both]
            row += " " + form.format(median(value(a) for a, _ in both)) + " |"
            row += (
                f" {median(changes):+.1f}% ({min(changes):+.1f} to {max(changes):+.1f}) |"
                if arm != first
                else " |"
            )
        highest = max(p99(a) for a, _ in both)
        late = sum(a["events_ms"]["over_20"] for a, _ in both)
        lines.append(row + f" {highest:.3f} ms | {late} |")
    return "\n".join(lines), enough


def arguments(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--role", choices=("agents", "callers"), help=argparse.SUPPRESS)
    parser.add_argument("--server", type=Path, help="livekit-server executable")
    parser.add_argument("--arms", nargs="+", choices=ARMS)
    parser.add_argument("--calls", nargs="+", type=int, default=[8])
    parser.add_argument("--rounds", type=int, default=1)
    parser.add_argument(
        "--seconds", type=int, help="measurement length (default 120, quick 12.48)"
    )
    parser.add_argument(
        "--turnover", type=int, help="replace each call every N seconds (default 60)"
    )
    parser.add_argument(
        "--quick",
        action="store_true",
        help="screen changes without turnover (default arms D L)",
    )
    parser.add_argument("--cpus", type=int, default=8, help="for the agents")
    parser.add_argument(
        "--worker-threads",
        type=int,
        help="number of shared threads in M (default 2, at most one per call and CPU)",
    )
    parser.add_argument(
        "--worker-cpu",
        type=int,
        help="pin T or M starting at this zero-based index in the agent CPU set",
    )
    parser.add_argument(
        "--job-cpus",
        type=int,
        help="spread calls over groups of this many agent CPUs (default no binding)",
    )
    parser.add_argument(
        "--job-uvloop", action="store_true", help="use uvloop in the jobs of every arm"
    )
    parser.add_argument("--output", type=Path, help="write the reports to this file")
    parser.add_argument("--summarize", type=Path, nargs="+", help="earlier reports")
    args = parser.parse_args(argv)
    if args.summarize:
        return args
    args.preload = os.environ.get(PRELOAD, "unset")
    if args.preload not in ("unset", "0", "1"):
        parser.error(f"{PRELOAD} must be 0, 1, or unset")
    if not args.role and (not args.server or not args.output):
        parser.error("--server and --output are required")
    if min(args.rounds, args.cpus, *args.calls) <= 0:
        parser.error("--rounds, --cpus and --calls must be positive")
    if args.job_cpus is not None and not 1 <= args.job_cpus <= args.cpus:
        parser.error("--job-cpus must be between 1 and --cpus")
    if args.quick and args.turnover is not None:
        parser.error("--quick disables turnover")
    if args.seconds is not None and args.seconds <= 0:
        parser.error("--seconds must be positive")
    if args.turnover is not None and args.turnover <= 0:
        parser.error("--turnover must be positive")
    args.arms = args.arms or (["D", "L"] if args.quick else ["D", "S"])
    if args.worker_threads is not None and "M" not in args.arms:
        parser.error("--worker-threads requires M")
    if args.worker_threads is None:
        args.worker_threads = 2
    threads = args.worker_threads if "M" in args.arms else 1
    if "M" in args.arms and not 2 <= threads <= min(args.cpus, *args.calls):
        parser.error("M requires 2 or more threads within the CPU and call budgets")
    if args.worker_cpu is not None and (
        not {"T", "M"}.intersection(args.arms)
        or not 0 <= args.worker_cpu <= args.cpus - threads
    ):
        parser.error("--worker-cpu requires T or M and enough consecutive agent CPUs")
    args.seconds = args.seconds or (3 * PERIOD if args.quick else 120)
    if not args.quick and args.turnover is None:
        args.turnover = 60
    return args


if __name__ == "__main__":
    args = arguments()
    if args.summarize:
        table, enough = summary(args.summarize)
        print(table)
        sys.exit(not enough)
    if args.role:
        asyncio.run({"agents": agent_server, "callers": callers}[args.role]())
    else:
        runs = series(args)["runs"]
        sys.exit(not all(run["verdict"]["complete"] for run in runs))
