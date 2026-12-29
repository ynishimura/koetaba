"""Break the shared worker below running calls, and time how they recover.

Without options this runs the tests. --drill FILE repeats every fault in turn
with several processes and saves what happened.
"""

import argparse
import asyncio
import json
import os
import platform
import resource
import signal
import socket
import sys
import threading
import time
import unittest
from collections import Counter
from contextlib import suppress
from importlib.metadata import version
from itertools import pairwise
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from koetaba import QueueFull, VadPool, __version__, shared
from koetaba._benchmark.audio import little_endian, speech
from koetaba.shared import serve
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams, VADState
from pipecat.processors.audio.vad_processor import VADProcessor

EXAMPLES = Path(__file__).resolve().parents[2] / "examples/recovery"
sys.path[:0] = [str(EXAMPLES), str(EXAMPLES.parent / "pipecat")]
from calls import run_pipeline
from capacity import fingerprint
from detectors import CallAnalyzer, Detectors, NoDetector

CHUNK, PACKET = 640, 0.02
PARAMS = VADParams(start_secs=0.16, stop_secs=0.32)
SPEAKING, QUIET = VADState.SPEAKING, VADState.QUIET
FAST = [
    "--interval=0.2", "--timeout=0.5", "--steady=1", "--backoff=0.1",
    "--max-backoff=0.4", "--grace=1",
]  # fmt: skip
ROUTING = {"interval": 0.2, "timeout": 0.5, "steady": 1.0, "max_backoff": 0.5}
# Seconds that a drill may take, on a machine that is not overloaded.
BUDGET = {"notice": 2.0, "replaced": 10.0, "returned": 15.0}


def clip():
    """Half a second of silence, two of speech and one of silence, at 16 kHz."""
    samples = [x for a, b in pairwise([*speech(), 0]) for x in (a, (a + b) // 2)]
    pcm = bytes(16000) + little_endian(samples) + bytes(32000)
    return pcm[: len(pcm) // CHUNK * CHUNK]


async def talk(analyzer, pcm, *, pace=0.0, after=None):
    """Play a call and return its changes between speech and silence by packet."""
    changes, state, start = [], QUIET, time.perf_counter()
    for i in range(0, len(pcm), CHUNK):
        n = i // CHUNK
        await asyncio.sleep(start + n * pace - time.perf_counter())
        new = await analyzer.analyze_audio(pcm[i : i + CHUNK])
        # Pipecat announces only these two.
        if new != state and new in (SPEAKING, QUIET):
            changes.append((n, new.name))
            state = new
        if after is not None:
            after(n)
    return changes


async def control(pcm):
    analyzer = SileroVADAnalyzer(sample_rate=16000, params=PARAMS)
    analyzer.set_sample_rate(16000)
    try:
        return await talk(analyzer, pcm)
    finally:
        await analyzer.cleanup()


class Routing(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = TemporaryDirectory(dir="/tmp")
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "vad.sock"
        self.pcm = clip()

    def detectors(self, **options):
        fast = {"interval": 0.02, "steady": 0.1, "max_backoff": 0.05}
        return Detectors(self.path, **fast | options)

    async def until(self, condition):
        async with asyncio.timeout(10):
            while not condition():
                await asyncio.sleep(0.005)

    async def test_each_detector_decides_like_stock(self):
        expected = await control(self.pcm)
        self.assertEqual([state for _, state in expected], ["SPEAKING", "QUIET"])
        with VadPool() as pool:
            async with serve(self.path, pool), self.detectors() as detectors:
                call = await detectors.open(params=PARAMS)
                self.assertTrue(call.shared)
                self.assertEqual(await talk(call, self.pcm), expected)
                await call.cleanup()
        async with self.detectors() as detectors:
            self.assertFalse(detectors.healthy)
            call = await detectors.open(params=PARAMS)
            self.assertFalse(call.shared)
            self.assertEqual(await talk(call, self.pcm), expected)
            await call.cleanup()
            self.assertEqual(detectors.fallbacks, 0)

    async def test_a_lost_worker_ends_the_utterance_and_starts_clean(self):
        expected = await control(self.pcm)
        middle = len(self.pcm) // CHUNK // 2
        with VadPool() as pool:
            async with self.detectors() as detectors:
                async with serve(self.path, pool):
                    await self.until(lambda: detectors.healthy)
                    call = await detectors.open(params=PARAMS)
                    half = self.pcm[: middle * CHUNK]
                    self.assertEqual(await talk(call, half), expected[:1])
                    windows = pool.stats().accepted
                changes = await talk(call, self.pcm[middle * CHUNK :])
                # The call is still in its utterance. The loss ends it at once,
                # and stock Silero hears the rest as another one.
                self.assertEqual(
                    [state for _, state in changes], ["SPEAKING", "QUIET"] * 2
                )
                self.assertLessEqual(changes[1][0], 1)
                # Its volume meter starts again too, so the end can move a little.
                self.assertAlmostEqual(
                    changes[-1][0] + middle, expected[-1][0], delta=10
                )
                self.assertEqual(pool.stats().accepted, windows)
                self.assertEqual(detectors.counts["lost"], 1)
                self.assertFalse(call.shared)
                await call.cleanup()

    async def test_a_pipeline_announces_the_end_of_a_lost_utterance(self):
        async def events(call):
            result = await run_pipeline(self.pcm, VADProcessor(vad_analyzer=call))
            return [event["event"] for event in result["events"]]

        with VadPool() as pool:
            # One worker for both calls.
            async with self.detectors() as detectors, serve(self.path, pool):
                await self.until(lambda: detectors.healthy)
                call = await detectors.open(params=PARAMS)
                self.assertEqual(await events(call), ["start", "stop"])
                call = await detectors.open(params=PARAMS)
                analyze, packets = call.analyze_audio, iter(range(1000))

                async def analyze_until_the_loss(audio):
                    if next(packets) == len(self.pcm) // CHUNK // 2:
                        call._analyzer._stream._socket.shutdown(socket.SHUT_RDWR)
                    return await analyze(audio)

                call.analyze_audio = analyze_until_the_loss
                self.assertEqual(await events(call), ["start", "stop"] * 2)

    async def test_a_worker_without_room_loses_no_audio(self):
        expected = await control(self.pcm)
        with VadPool() as pool:
            async with (
                serve(self.path, pool, max_clients=1),
                self.detectors(interval=60) as detectors,
            ):
                first = await detectors.open(params=PARAMS)
                await first.analyze_audio(bytes(1024))
                second = await detectors.open(params=PARAMS)
                self.assertTrue(second.shared)
                self.assertEqual(await talk(second, self.pcm), expected)
                self.assertTrue(first.shared and not second.shared)
                self.assertEqual(detectors.counts["lost"], 0)
                await first.cleanup()
                await second.cleanup()

    async def test_a_busy_worker_keeps_its_calls(self):
        with VadPool() as pool:
            async with serve(self.path, pool), self.detectors() as detectors:
                call = await detectors.open(params=PARAMS)
                await talk(call, self.pcm[: 60 * CHUNK])
                full = patch.object(pool, "_score", side_effect=QueueFull("full"))
                with full:
                    for _ in range(4):
                        state = await call.analyze_audio(bytes(CHUNK))
                        self.assertEqual(state, SPEAKING)
                self.assertGreater(detectors.counts["skipped"], 0)
                self.assertEqual(detectors.counts["lost"], 0)
                self.assertTrue(call.shared)
                await call.cleanup()

    async def test_fallbacks_are_limited(self):
        async with self.detectors(max_fallbacks=1) as detectors:
            first = await detectors.open()
            with self.assertRaisesRegex(NoDetector, "no shared worker"):
                await detectors.open()
            await first.cleanup()
            await (await detectors.open()).cleanup()
            self.assertEqual(detectors.counts, {"fallback": 2, "refused": 1})

    async def test_a_running_call_without_a_fallback_fails(self):
        with (
            VadPool() as pool,
            patch("detectors.SileroVADAnalyzer", side_effect=AssertionError),
        ):
            async with self.detectors(max_fallbacks=0) as detectors:
                async with serve(self.path, pool):
                    await self.until(lambda: detectors.healthy)
                    call = CallAnalyzer(detectors, detectors.pool.analyzer(), PARAMS)
                    with patch("detectors.SileroVADAnalyzer", SileroVADAnalyzer):
                        await talk(call, bytes(4 * CHUNK))
                with patch("detectors.SileroVADAnalyzer", SileroVADAnalyzer):
                    self.assertEqual(await call.analyze_audio(bytes(1024)), QUIET)
                    for _ in range(3):
                        with self.assertRaises(NoDetector):
                            await call.analyze_audio(bytes(CHUNK))
                    self.assertEqual(detectors.counts["refused"], 1)
                    await call.cleanup()

    async def test_new_calls_return_after_a_rollback(self):
        async def answer(reader, writer):
            await reader.readexactly(shared._HELLO.size)
            writer.write(shared._WELCOME.pack(shared._MAGIC, 2, 3))
            writer.close()

        with VadPool() as pool:
            async with self.detectors() as detectors:
                newer = await asyncio.start_unix_server(answer, path=self.path)
                await self.until(lambda: "protocol 2" in detectors.reason)
                call = await detectors.open()
                self.assertFalse(call.shared)
                await call.cleanup()
                newer.close()
                self.path.unlink(missing_ok=True)
                async with serve(self.path, pool):
                    await self.until(lambda: detectors.healthy)
                    call = await detectors.open()
                    self.assertTrue(call.shared)
                    await call.cleanup()

    async def test_a_flapping_worker_does_not_switch_new_calls(self):
        async with self.detectors(steady=0.2, max_fallbacks=0) as detectors:
            outcomes = iter([True, True, False] * 20)
            seen = []

            async def probe():
                seen.append(detectors.healthy)
                return next(outcomes, True)

            detectors._probe = probe
            await self.until(lambda: len(seen) > 60)
            self.assertNotIn(True, seen[:60])
            await self.until(lambda: detectors.healthy)

    async def test_a_full_worker_is_not_a_broken_one(self):
        with VadPool() as pool:
            async with (
                serve(self.path, pool, max_clients=1),
                self.detectors(interval=0.05) as detectors,
            ):
                self.assertTrue(detectors.healthy)
                # Take the only place between two probes.
                stream, scored = detectors.pool.stream(), False
                while not scored:
                    with suppress(QueueFull):
                        await stream.score(bytes(1024))
                        scored = True
                await self.until(lambda: detectors.counts["full"] > 2)
                self.assertTrue(detectors.healthy)
                await stream.aclose()


class Supervision(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = TemporaryDirectory(dir="/tmp")
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "vad.sock"

    async def test_it_gives_up_after_repeated_failures(self):
        async with (
            asyncio.timeout(60),
            Supervisor(self.path, "--attempts=3", "--model=/no/such/model") as worker,
        ):
            await worker.event("gave up")
            self.assertEqual(await worker.process.wait(), 1)
        names = [event["event"] for event in worker.events]
        self.assertEqual(names.count("started"), 3)
        self.assertNotIn("ready", names)
        first, second = (e["seconds"] for e in worker.events if e["event"] == "waiting")
        self.assertTrue(0.05 <= first <= 0.1 <= second <= 0.2)

    async def test_it_leaves_other_workers_alone(self):
        with VadPool() as pool:
            async with asyncio.timeout(30), serve(self.path, pool):
                async with Supervisor(self.path) as second:
                    refusal = await second.event("refused")
                    self.assertIn("another worker", refusal["reason"])
                self.assertTrue(self.path.exists())
                with patch.object(shared, "_VERSION", 2):
                    async with Supervisor(self.path) as other:
                        event = await other.event("gave up")
                        self.assertIn("the same Koetaba version", event["reason"])
            self.assertNotIn("started", [e["event"] for e in other.events])

    async def test_it_ends_with_its_worker(self):
        async with asyncio.timeout(60), Supervisor(self.path) as worker:
            pid = (await worker.event("ready"))["pid"]
            worker.process.terminate()
            await worker.event("stopped")
            self.assertEqual(await worker.process.wait(), 0)
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)
            self.assertFalse(self.path.exists())

    async def test_calls_survive_each_fault(self):
        report = await drill(["agent", "kill", "hang"], clients=2)
        for fault in report["faults"]:
            for name in BUDGET.keys() & fault.keys():
                self.assertLessEqual(fault[name], BUDGET[name], fault)


class Lines:
    """A process that prints one JSON object per line."""

    def __init__(self, *command):
        self.command = command
        self.events = []
        self.changed = asyncio.Condition()

    async def __aenter__(self):
        self.process = await asyncio.create_subprocess_exec(
            sys.executable, *map(str, self.command),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            # The database of that telemetry would count as open files.
            env=os.environ | {"ORT_DISABLE_TELEMETRY": "1"},
        )  # fmt: skip
        self.task = asyncio.create_task(self._read())
        return self

    async def _read(self):
        async for line in self.process.stdout:
            async with self.changed:
                self.events.append(json.loads(line))
                self.changed.notify_all()

    async def event(self, name, after=0.0, **fields):
        """Wait for an event with these fields and return it."""
        want = {"event": name, **fields}.items()

        def found():
            return next(
                (e for e in self.events if e["time"] > after and want <= e.items()),
                None,
            )

        async with self.changed:
            await self.changed.wait_for(found)
            return found()

    async def __aexit__(self, *exc):
        with suppress(ProcessLookupError):
            self.process.terminate()
        await self.process.wait()
        await self.task


class Supervisor(Lines):
    def __init__(self, path, *options):
        super().__init__(EXAMPLES / "supervise.py", path, *FAST, *options)


class Client(Lines):
    def __init__(self, path):
        super().__init__(__file__, "--client", path)


async def client(path):
    """Hold two calls after another until SIGTERM, and print what they see."""
    stop, pcm, calls = asyncio.Event(), clip(), Counter()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)

    def report(event, **fields):
        print(json.dumps({"time": time.time(), "event": event, **fields}), flush=True)

    async def lane(number, detectors):
        await asyncio.sleep(number * 1.7)
        while not stop.is_set():
            calls["all"] += 1
            name = calls["all"]
            analyzer = await detectors.open(params=PARAMS)
            begun = analyzer.shared
            report("open", call=name, shared=begun)
            lost = []

            def notice(packet, analyzer=analyzer, name=name, lost=lost, begun=begun):
                if begun and not analyzer.shared and not lost:
                    lost.append(packet)
                    report("lost", call=name, packet=packet)

            changes = await talk(analyzer, pcm, pace=PACKET, after=notice)
            await analyzer.cleanup()
            # Keep this call's frame out of the counts of open files below.
            del analyzer
            report(
                "end", call=name, shared=begun, lost=lost, changes=changes,
                files=len(os.listdir("/dev/fd")), threads=threading.active_count(),
            )  # fmt: skip

    async with Detectors(path, **ROUTING) as detectors, asyncio.TaskGroup() as lanes:
        for number in range(2):
            lanes.create_task(lane(number, detectors))
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    peak *= 1 if sys.platform == "darwin" else 1024
    report("summary", counts=detectors.counts, peak_mib=round(peak / 2**20, 1))


async def break_worker(fault, pid, worker, processes):
    """Time how the supervisor and every process get over the loss."""
    broken = time.time()
    # A stopped process keeps its socket, accepts connections and never answers.
    os.kill(pid, {"kill": signal.SIGKILL, "hang": signal.SIGSTOP}[fault])
    noticed = [await p.event("lost", broken) for p in processes]
    lost = await worker.event("lost", broken)
    ready = await worker.event("ready", broken)
    back = [await p.event("open", ready["time"], shared=True) for p in processes]
    with suppress(ProcessLookupError):
        os.kill(pid, 0)
        raise AssertionError(f"Worker {pid} still exists")
    return {
        "fault": fault,
        "reason": lost["reason"],
        "notice": round(max(e["time"] for e in noticed) - broken, 3),
        "supervisor_notice": round(lost["time"] - broken, 3),
        "replaced": round(ready["time"] - broken, 3),
        "returned": round(max(e["time"] for e in back) - broken, 3),
    }, ready["pid"]


async def replace_agent(processes):
    """End one process in the middle of its calls. The others must not notice."""
    broken = time.time()
    processes[0].process.kill()
    await processes[0].__aexit__()
    processes[0] = await Client(processes[0].command[-1]).__aenter__()
    back = await processes[0].event("open", broken, shared=True)
    for process in processes[1:]:
        # This call was open when the other process ended.
        assert (await process.event("end", broken, shared=True))["lost"] == []
    return {"fault": "agent", "returned": round(back["time"] - broken, 3)}


async def drill(faults, clients):
    """Run calls in several processes, break their worker and check each call."""
    expected = [[n, state] for n, state in await control(clip())]
    results = []
    with TemporaryDirectory(dir="/tmp") as folder:
        path = Path(folder) / "vad.sock"
        async with asyncio.timeout(60 + 60 * len(faults)), Supervisor(path) as worker:
            pid = (await worker.event("ready"))["pid"]
            processes = [Client(path) for _ in range(clients)]
            try:
                for process in processes:
                    await process.__aenter__()
                for fault in faults:
                    # Let every process hold a call that is in its utterance.
                    now = time.time()
                    for process in processes:
                        await process.event("open", now, shared=True)
                    await asyncio.sleep(1.2)
                    if fault == "agent":
                        results.append(await replace_agent(processes))
                    else:
                        result, pid = await break_worker(fault, pid, worker, processes)
                        results.append(result)
            finally:
                for process in processes:
                    await process.__aexit__()
    ends = [[e for e in p.events if e["event"] == "end"] for p in processes]
    calls = [call for end in ends for call in end]
    check_calls(calls, expected)
    for end in ends:
        for key in ("files", "threads"):
            most = max(call[key] for call in end[:4])
            assert all(call[key] <= most + 4 for call in end), (key, end)
    summaries = [p.events[-1] for p in processes]
    return {
        "koetaba": __version__,
        "pipecat-ai": version("pipecat-ai"),
        "python": platform.python_version(),
        "platform": f"{platform.system()} {platform.machine()}",
        "cpus": os.cpu_count(),
        "fingerprint": fingerprint(),
        "supervisor": FAST,
        "detectors": ROUTING,
        "budget": BUDGET,
        "clients": clients,
        "faults": results,
        "calls": len(calls),
        "calls_that_lost_the_worker": sum(bool(call["lost"]) for call in calls),
        "calls_on_a_fallback_from_the_start": sum(not c["shared"] for c in calls),
        "extra_speech_starts": sum(len(c["changes"]) // 2 - 1 for c in calls),
        "counts": sum((Counter(s["counts"]) for s in summaries), Counter()),
        "peak_mib": [s["peak_mib"] for s in summaries],
        "open_files": [[e["files"] for e in end] for end in ends],
        "threads": [[e["threads"] for e in end] for end in ends],
    }


def check_calls(calls, expected):
    """Every call must end quiet, and an undisturbed one like stock Pipecat."""
    for call in calls:
        states = [state for _, state in call["changes"]]
        assert states == ["SPEAKING", "QUIET"] * (len(states) // 2), call
        if not call["lost"]:
            assert call["changes"] == expected, call


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--client", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--drill", type=Path, metavar="FILE")
    parser.add_argument("--cycles", type=int, default=3)
    parser.add_argument("--clients", type=int, default=4)
    args, rest = parser.parse_known_args()
    if args.client:
        asyncio.run(client(args.client))
    elif args.drill:
        result = asyncio.run(
            drill(["agent", "kill", "hang"] * args.cycles, args.clients)
        )
        args.drill.write_text(json.dumps(result, indent=1) + "\n", encoding="utf-8")
        print(json.dumps(result, indent=1))
    else:
        unittest.main(argv=[sys.argv[0], *rest])
