"""One iterator per mono LiveKit track. Share the pool across tracks."""

from collections.abc import AsyncIterable, AsyncIterator

from koetaba import VadPool
from livekit import rtc


async def probabilities(
    pool: VadPool, events: AsyncIterable[rtc.AudioFrameEvent]
) -> AsyncIterator[float]:
    stream = pool.stream()
    pending = b""
    async for event in events:
        frame = event.frame
        if frame.sample_rate != 16000 or frame.num_channels != 1:
            raise ValueError("Configure AudioStream for 16 kHz mono PCM")
        # AudioFrame.data is an int16 view. Only consume the declared samples.
        data = pending + frame.data.cast("B")[: 2 * frame.samples_per_channel]
        end = len(data) - len(data) % 1024
        pending = data[end:]
        for offset in range(0, end, 1024):
            yield await stream.score(data[offset : offset + 1024])
    # A partial final window is discarded with this track, never carried forward.
