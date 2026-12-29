"""Run two local Pipecat calls from a short 16 kHz mono PCM16LE clip."""

import argparse
import asyncio
import json
from pathlib import Path

from pipecat.frames.frames import (
    InputAudioRawFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.audio.vad_processor import VADProcessor
from pipecat.processors.frame_processor import FrameProcessor
from pipecat.workers.runner import WorkerRunner


class SpeechEvents(FrameProcessor):
    def __init__(self):
        # Count the audio already forwarded by VADProcessor when each event
        # arrives, without a second queue that can reorder system frames.
        super().__init__(enable_direct_mode=True)
        self.samples = 0
        self.events = []

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        if isinstance(frame, InputAudioRawFrame):
            self.samples += frame.num_frames
        elif isinstance(frame, VADUserStartedSpeakingFrame):
            self.record("start", frame.start_secs)
        elif isinstance(frame, VADUserStoppedSpeakingFrame):
            self.record("stop", frame.stop_secs)
        await self.push_frame(frame, direction)

    def record(self, event, seconds):
        self.events.append({"event": event, "sample": self.samples, "seconds": seconds})


async def run_pipeline(pcm, vad):
    sink = SpeechEvents()
    worker = PipelineWorker(
        Pipeline([vad, sink]),
        params=PipelineParams(audio_in_sample_rate=16000),
        enable_rtvi=False,
    )
    runner = WorkerRunner(handle_sigint=False)
    await runner.add_workers(worker)
    for offset in range(0, len(pcm), 640):
        await worker.queue_frame(
            InputAudioRawFrame(
                audio=pcm[offset : offset + 640], sample_rate=16000, num_channels=1
            )
        )
    await worker.stop_when_done()
    await runner.run()
    return {"samples": sink.samples, "events": sink.events}


def run_app(serve):
    parser = argparse.ArgumentParser(description="One 16 kHz PCM16LE clip per call")
    parser.add_argument("clips", type=Path, nargs="+")
    clips = [path.read_bytes() for path in parser.parse_args().clips]
    print(json.dumps(asyncio.run(serve(clips))))


async def serve(pcm, new_analyzer):
    # A fresh analyzer per call. Finish both pipelines before closing the pool.
    async def call(pcm):
        result = await run_pipeline(pcm, VADProcessor(vad_analyzer=new_analyzer()))
        return [event["event"] for event in result["events"]]

    async with asyncio.TaskGroup() as calls:
        voice = calls.create_task(call(pcm))
        silence = calls.create_task(call(bytes(len(pcm))))
    return {"voice": voice.result(), "silence": silence.result()}


async def main(args):
    pcm = args.clip.read_bytes() + bytes(16000)  # End with 500 ms of silence.
    if args.engine == "stock":
        from pipecat.audio.vad.silero import SileroVADAnalyzer

        return await serve(pcm, SileroVADAnalyzer)

    from koetaba import VadPool

    with VadPool() as pool:
        return await serve(pcm, pool.analyzer)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", choices=["koetaba", "stock"], default="koetaba")
    parser.add_argument("clip", type=Path)
    print(json.dumps(asyncio.run(main(parser.parse_args()))))
