"""A Pipecat service that constructs a VAD processor for every call."""

import asyncio

from calls import run_app, run_pipeline
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams
from pipecat.processors.audio.vad_processor import VADProcessor


async def serve(clips):
    async def handle(pcm):
        params = VADParams(start_secs=0.16, stop_secs=0.32)
        vad = VADProcessor(vad_analyzer=SileroVADAnalyzer(params=params))
        return await run_pipeline(pcm, vad)

    async with asyncio.TaskGroup() as calls:
        tasks = [calls.create_task(handle(pcm)) for pcm in clips]
    return [task.result() for task in tasks]


if __name__ == "__main__":
    run_app(serve)
