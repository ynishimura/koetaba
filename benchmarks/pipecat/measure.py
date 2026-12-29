"""Server CPU attribution for multiple concurrent Pipecat calls."""

import argparse
import asyncio
import gc
import json
import os
import sys
import time
import weakref
from array import array
from pathlib import Path

os.environ.setdefault("LOGURU_LEVEL", "WARNING")

from latency import tail_breakdown
from pipecat.frames.frames import InputAudioRawFrame, OutputAudioRawFrame
from pipecat.pipeline.base_pipeline import BasePipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.audio.vad_processor import VADProcessor
from pipecat.processors.frame_processor import FrameProcessor
from pipecat.serializers.twilio import TwilioFrameSerializer
from pipecat.workers.runner import WorkerRunner
from traffic import AUDIO, INTERVAL, WARMUP, packets
from websockets.asyncio.server import serve


class PassThrough(FrameProcessor):
    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        await self.push_frame(frame, direction)


class Completion(BasePipeline):
    """A single stage with the source and sink supplied by PipelineWorker."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.done = asyncio.Event()

    async def process_frame(self, frame, direction):
        # VADProcessor forwards audio *before* analysis. A sink alone would
        # undercount the tail. Signal only after process_frame has returned.
        await super().process_frame(frame, direction)
        if isinstance(frame, InputAudioRawFrame):
            self.done.set()


class WithVAD(Completion, VADProcessor):
    pass


class WithoutVAD(Completion, PassThrough):
    pass


class Call:
    def __init__(
        self, index, meter, *, trace_timing=True, direct_vad=False, turn_tracking=True
    ):
        self.trace_timing = trace_timing
        self.index = index
        self.count = 0
        self.arrival = array("q")
        self.finished = array("q")
        self.delays = array("q")
        self.meter = meter
        # Call owns the analyzer through shutdown. Pipecat's processor
        # graph can outlive it until the next cyclic collection.
        self.stage = (
            WithVAD(vad_analyzer=weakref.proxy(meter), enable_direct_mode=direct_vad)
            if meter is not None
            else WithoutVAD()
        )
        self.params = PipelineParams(
            audio_in_sample_rate=16000, audio_out_sample_rate=24000
        )
        self.codec = TwilioFrameSerializer(
            str(index), params=TwilioFrameSerializer.InputParams(auto_hang_up=False)
        )
        self.worker = PipelineWorker(
            self.stage,
            params=self.params,
            enable_rtvi=False,
            enable_turn_tracking=turn_tracking,
            idle_timeout_secs=None,
        )
        ready = self.ready = asyncio.Event()

        @self.worker.event_handler("on_pipeline_started")
        async def started(worker, frame):
            ready.set()

    async def setup(self):
        await self.codec.setup(self.params)
        runner = WorkerRunner(handle_sigint=False)
        await runner.add_workers(self.worker)
        self.task = asyncio.create_task(runner.run())
        await self.ready.wait()

    async def handle(self, raw, outgoing, burst_us):
        if self.trace_timing and self.count >= WARMUP:
            self.arrival.append(time.monotonic_ns())
        (frame,) = await self.codec.deserialize(raw)
        # Apply the same finite amount of extra server-side work to each
        # call, even if the handler falls behind the sender's schedule.
        if burst_us and 100 <= self.count - WARMUP < 200:
            until = time.thread_time_ns() + burst_us * 1000
            while time.thread_time_ns() < until:
                pass
        before = time.monotonic_ns()
        self.stage.done.clear()
        await self.worker.queue_frame(frame)
        await self.stage.done.wait()
        if self.trace_timing and self.count >= WARMUP:
            self.delays.append(time.monotonic_ns() - before)
        # Fixed bidirectional load independent of what VAD detected.
        pcm = outgoing[(self.count + 17 * self.index) % len(outgoing)]
        reply = OutputAudioRawFrame(audio=pcm, num_channels=1, sample_rate=24000)
        (message,) = await self.codec.serialize(reply)
        if self.trace_timing and self.count >= WARMUP:
            self.finished.append(time.monotonic_ns())
        self.count += 1
        return message

    async def close(self):
        if not self.task.done():
            await self.worker.stop_when_done()
        await self.task


async def drive(n, frames, ports):
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        str(Path(__file__).with_name("traffic.py")),
        str(n),
        str(frames),
        *map(str, ports),
        stdout=asyncio.subprocess.PIPE,
    )
    try:
        data, _ = await asyncio.wait_for(
            proc.communicate(), timeout=45 + frames * INTERVAL * 4
        )
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    if proc.returncode:
        raise RuntimeError("Traffic generator failed")
    return json.loads(data)


async def trial(
    n,
    enabled,
    frames,
    *,
    factory=None,
    direct_vad=False,
    turn_tracking=True,
    on_start=None,
    burst_us=0,
    offset=0,
    port_pipe=None,
):
    stopped = asyncio.Event()
    burst_start = []
    burst_end = []
    instrumented = factory is None
    if instrumented:
        from meter import MeteredSilero

        factory = MeteredSilero
    calls = [
        Call(
            offset + i,
            factory() if enabled else None,
            direct_vad=direct_vad,
            turn_tracking=turn_tracking,
        )
        for i in range(n)
    ]
    meters = [c.meter for c in calls if c.meter]
    outgoing = packets((AUDIO / "out.raw").read_bytes(), 960, bytes(1))
    report = {"calls": n, "vad": enabled, "frames_per_call": frames}
    await asyncio.gather(*(c.setup() for c in calls))

    async def handler(ws):
        call = calls[int(ws.request.path[1:]) - offset]
        async for msg in ws:
            if msg == "start":
                if any(c.count != WARMUP for c in calls):
                    raise ValueError("Incomplete warmup")
                for m in meters:
                    m.reset_counters()
                if on_start is not None:
                    on_start()
                start = time.monotonic_ns()
                cpu = time.process_time_ns()
                await ws.send("ready")
            elif msg == "stop":
                report["cpu_ns"] = time.process_time_ns() - cpu
                report["elapsed_ns"] = time.monotonic_ns() - start
                if port_pipe is not None:
                    report["started_ns"] = start
                await ws.send("done")
                stopped.set()
                # Long runs can spend seconds sorting a million timestamps
                # in the client. Retire the pipelines before idle timers fire.
                await asyncio.gather(*(c.close() for c in calls))
            else:
                if burst_us and call.count == WARMUP + 100:
                    burst_start.append((time.monotonic_ns(), time.thread_time_ns()))
                await ws.send(await call.handle(msg, outgoing, burst_us))
                if burst_us and call.count == WARMUP + 200:
                    burst_end.append((time.monotonic_ns(), time.thread_time_ns()))

    try:
        async with serve(
            handler, "127.0.0.1", 0, compression=None, ping_interval=None
        ) as server:
            port = server.sockets[0].getsockname()[1]
            if port_pipe is None:
                report.update(await drive(n, frames, [port]))
            else:
                port_pipe.send(port)
                await stopped.wait()
        if any(c.count != frames + WARMUP for c in calls):
            raise RuntimeError("Incomplete replay")
        if burst_us:
            start, cpu = min(burst_start)
            stop, end_cpu = max(burst_end)
            report["burst_threads"] = [
                {"elapsed_ns": stop - start, "cpu_ns": end_cpu - cpu}
            ]
        if enabled and any(m.windows == 0 for m in meters):
            raise RuntimeError("No model windows")
        report["windows"] = sum(m.windows for m in meters)
        if instrumented:
            for key in ("vad_ns", "score_ns", "speaking"):
                report[key] = sum(getattr(m, key) for m in meters)
        else:
            import hashlib

            if any(len(m.states) != frames for m in meters):
                raise RuntimeError("Missing state decisions")
            states = b"".join(m.states for m in meters)
            if port_pipe is not None:
                report.update(
                    states=states,
                    arrival=[c.arrival for c in calls],
                    finished=[c.finished for c in calls],
                    delays=[c.delays for c in calls],
                )
                return report
            report["states_sha256"] = hashlib.sha256(states).hexdigest()
        report["slowest_1pct"] = tail_breakdown(
            report.pop("tail"),
            [c.arrival for c in calls],
            [c.finished for c in calls],
            [c.delays for c in calls],
        )
        delays = sorted(delay for c in calls for delay in c.delays)
        report["pipeline_p99_ms"] = round(
            delays[(99 * len(delays) - 1) // 100] / 1e6, 3
        )
        return report
    finally:
        await asyncio.gather(*(c.close() for c in calls))


async def main(args):
    with args.out.open("x") as output:
        for rep in range(args.pairs):
            for n in args.calls if rep % 2 == 0 else reversed(args.calls):
                for enabled in [True, False] if rep % 2 == 0 else [False, True]:
                    gc.collect()
                    async with asyncio.timeout(120 + args.frames * INTERVAL * 4):
                        record = await trial(n, enabled, args.frames)
                    record["pair"] = rep + 1
                    print(json.dumps(record), file=output, flush=True)
                    print(record, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--calls", type=int, nargs="+", default=[1, 8, 32, 64])
    parser.add_argument("--pairs", type=int, default=4)
    parser.add_argument("--frames", type=int, default=240)
    parser.add_argument("--out", type=Path, required=True)
    asyncio.run(main(parser.parse_args()))
