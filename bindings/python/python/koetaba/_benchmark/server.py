"""A Pipecat server for paced calls that measures its own CPU time and memory."""

import asyncio
import base64
import sys
import time
import weakref
from array import array
from contextlib import nullcontext

from pipecat.frames.frames import InputAudioRawFrame, OutputAudioRawFrame
from pipecat.pipeline.base_pipeline import BasePipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.audio.vad_processor import VADProcessor
from pipecat.processors.frame_processor import FrameProcessor
from pipecat.serializers.twilio import TwilioFrameSerializer
from pipecat.workers.runner import WorkerRunner
from websockets.asyncio.server import serve

from .audio import little_endian, speech
from .traffic import WARMUP, packets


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


class Trace:
    """Identical observation points in both variants, outside model logic."""

    def __init__(self, *args):
        super().__init__(*args)
        self.reset_counters()

    def reset_counters(self):
        self.states = bytearray()
        self.windows = 0

    def voice_confidence(self, buffer):
        self.windows += 1
        score = super().voice_confidence(buffer)
        if isinstance(score, int):
            raise TypeError("Silero inference failed")
        return score

    async def analyze_audio(self, buffer):
        result = await super().analyze_audio(buffer)
        self.states.append(result.value)
        return result


class Call:
    def __init__(
        self,
        index,
        meter,
        *,
        sample_rate=16000,
        trace_timing=True,
        direct_vad=False,
        turn_tracking=True,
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
            audio_in_sample_rate=sample_rate, audio_out_sample_rate=24000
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

    async def handle(self, raw, outgoing, burst_us=0):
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


def peak_rss():
    """Return this process's highest resident memory in bytes, if known."""
    if sys.platform == "linux":
        # ru_maxrss can include the parent from before exec.
        with open("/proc/self/status") as status:
            for line in status:
                if line.startswith("VmHWM:"):
                    return int(line.split()[1]) * 1024
    if sys.platform == "darwin":
        import resource

        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return None


def analyzers(engine, sample_rate, **policy):
    """Return the pool, if any, and a function that creates one analyzer."""
    if engine == "stock":
        from pipecat.audio.vad.silero import SileroVADAnalyzer

        class Stock(Trace, SileroVADAnalyzer):
            pass

        return nullcontext(), Stock
    from .. import SharedVADAnalyzer, VadPool

    class Shared(Trace, SharedVADAnalyzer):
        pass

    pool = VadPool(sample_rate=sample_rate, **policy)
    return pool, lambda: Shared(pool)


async def run(send, *, indexes, frames, engine, sample_rate, **policy):
    """Serve some of the calls. Send the port, and the counters when they end."""
    context, analyzer = analyzers(engine, sample_rate, **policy)
    outgoing = packets(little_endian(x for x in speech() for _ in range(3)), 960, b"\0")
    stopped = asyncio.Event()
    report = {}
    with context as pool:
        calls = {i: Call(i, analyzer(), sample_rate=sample_rate) for i in indexes}
        await asyncio.gather(*(call.setup() for call in calls.values()))

        async def handler(ws):
            call = calls[int(ws.request.path[1:])]
            async for message in ws:
                if message == "start":
                    if any(c.count != WARMUP for c in calls.values()):
                        raise ValueError("Incomplete warmup")
                    for c in calls.values():
                        c.meter.reset_counters()
                    report["batches"] = pool.batches if pool else 0
                    report["elapsed_ns"] = time.monotonic_ns()
                    report["cpu_ns"] = time.process_time_ns()
                    await ws.send("ready")
                elif message == "stop":
                    report["cpu_ns"] = time.process_time_ns() - report["cpu_ns"]
                    report["elapsed_ns"] = time.monotonic_ns() - report["elapsed_ns"]
                    report["peak_rss"] = peak_rss()
                    await ws.send("done")
                    stopped.set()
                else:
                    await ws.send(await call.handle(message, outgoing))

        async with serve(
            handler, "127.0.0.1", 0, compression=None, ping_interval=None
        ) as server:
            send({"port": server.sockets[0].getsockname()[1]})
            await stopped.wait()
        await asyncio.gather(*(call.close() for call in calls.values()))
        windows = sum(call.meter.windows for call in calls.values())
        # Pipecat's own analyzer runs one inference per window.
        batches = pool.batches - report["batches"] if pool else windows
    delays = array("I", (x // 1000 for c in calls.values() for x in c.delays))
    send(
        report
        | {
            "windows": windows,
            "batches": batches,
            "states": {i: bytes(c.meter.states).hex() for i, c in calls.items()},
            "delays_us": base64.b64encode(delays.tobytes()).decode(),
        }
    )
