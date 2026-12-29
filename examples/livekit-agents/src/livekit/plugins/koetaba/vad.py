"""LiveKit Agents VAD backed by an injected Koetaba pool."""

import math
import time
from collections import deque
from collections.abc import Callable

from livekit import rtc
from livekit.agents import vad
from livekit.agents.utils import ExpFilter
from livekit.agents.utils.audio import AudioByteStream
from livekit.agents.vad import VADEventType as Event

_RATE = 16000
_WINDOW = 512
_INTERVAL = _WINDOW / _RATE
_PREFIX = 5  # 160 ms of audio preceding the trigger
_HISTORY = int(30 / _INTERVAL)


def _windows(seconds: float) -> int:
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("Minimum durations must be positive finite seconds")
    return math.ceil(seconds / _INTERVAL)


class KoetabaVAD(vad.VAD):
    """Share a pool across sessions. Durations in seconds round up to 32 ms."""

    def __init__(
        self,
        pool,
        *,
        on_error: Callable[[Exception], None] | None = None,
        min_speech_duration: float = 0.064,
        min_silence_duration: float = 0.256,
        activation_threshold: float = 0.65,
        deactivation_threshold: float = 0.35,
    ):
        super().__init__(capabilities=vad.VADCapabilities(update_interval=_INTERVAL))
        if not 0 < deactivation_threshold <= activation_threshold <= 1:
            raise ValueError(
                "Expected 0 < deactivation_threshold <= activation_threshold <= 1"
            )
        self._start = _windows(min_speech_duration)
        self._stop = _windows(min_silence_duration)
        self._activate = activation_threshold
        self._deactivate = deactivation_threshold
        self._pool = pool
        self._on_error = on_error
        self._silero_defaults = False

    @classmethod
    def silero_defaults(cls, pool, *, on_error=None):
        """Use the LiveKit Silero 1.9.7 decision policy with a Koetaba pool."""
        detector = cls(
            pool,
            on_error=on_error,
            min_speech_duration=0.05,
            min_silence_duration=0.55,
            activation_threshold=0.5,
            deactivation_threshold=0.35,
        )
        detector._silero_defaults = True
        return detector

    @property
    def model(self):
        return "silero"

    @property
    def provider(self):
        return "koetaba"

    def stream(self):
        return _Stream(self)


class _Stream(vad.VADStream):
    def __init__(self, detector):
        self._detector = detector
        self._index = 0
        super().__init__(detector)

    async def _main_task(self):
        try:
            await self._process()
        except Exception as exc:
            # AgentSession consumes this iterator in a background task. Notify
            # its owner too, so a failed VAD cannot leave a session running.
            if self._detector._on_error is not None:
                self._detector._on_error(exc)
            raise

    async def _process(self):
        async for first in self._input_ch:
            if isinstance(first, self._FlushSentinel):
                continue
            scorer = self._detector._pool.stream()
            try:
                await self._segment(scorer, first)
            finally:
                # IPC streams own a socket. Local VadStream has no close method.
                if hasattr(scorer, "aclose"):
                    await scorer.aclose()

    async def _segment(self, scorer, frame):
        # Each flush starts a new segment with fresh model and resampler state.
        rate = frame.sample_rate
        stock = self._detector._silero_defaults
        self._filter = ExpFilter(alpha=0.35) if stock else None
        resampler = None
        if rate != _RATE:
            quality = rtc.AudioResamplerQuality
            resampler = rtc.AudioResampler(
                rate, _RATE, quality=quality.QUICK if stock else quality.MEDIUM
            )
        self._audio = AudioByteStream(_RATE, 1, _WINDOW)
        self._history = deque(maxlen=_HISTORY)
        self._speaking = False
        self._published_silence = 0
        self._positive = self._negative = self._length = 0
        while not isinstance(frame, self._FlushSentinel):
            if rate != frame.sample_rate:
                raise ValueError("Flush before changing the input sample rate")
            await self._score_frames(
                scorer, resampler.push(frame) if resampler else [frame]
            )
            frame = await self._input_ch.recv()
        if resampler:
            await self._score_frames(scorer, resampler.flush())
        if self._speaking:
            self._end_speech()

    async def _score_frames(self, scorer, frames):
        for frame in frames:
            for window in self._audio.push(frame.data.cast("B")):
                start = time.perf_counter()
                score = await scorer.score(bytes(window.data))
                self._step(window, score, time.perf_counter() - start)

    def _emit(self, kind, *, frames, score=0.0, elapsed=0.0, raw=(0, 0)):
        if self._filter is None:
            raw = self._positive, self._negative
            silence = self._negative
        else:
            silence = self._published_silence
        self._event_ch.send_nowait(
            vad.VADEvent(
                type=kind,
                samples_index=self._index,
                timestamp=self._index / _RATE,
                # Count a pause as speech only if speech actually resumes.
                speech_duration=max(0, self._length - self._negative) * _INTERVAL,
                silence_duration=silence * _INTERVAL,
                frames=frames,
                probability=score,
                inference_duration=elapsed,
                speaking=self._speaking,
                raw_accumulated_speech=raw[0] * _INTERVAL,
                raw_accumulated_silence=raw[1] * _INTERVAL,
            )
        )

    def _step(self, frame, score, elapsed):
        self._index += _WINDOW
        self._history.append(frame)
        detector = self._detector
        if self._filter is not None:
            # Silero reports the preceding threshold counters on inference
            # and zeroes on transitions. Published silence tracks user state.
            previous = self._positive, self._negative
            if not self._speaking:
                self._published_silence += 1
            score = self._filter.apply(exp=1.0, sample=score)
            positive = score >= detector._activate or (
                self._speaking and score > detector._deactivate
            )
        else:
            positive = score >= (
                detector._deactivate if self._speaking else detector._activate
            )
        self._positive = self._positive + 1 if positive else 0
        self._negative = 0 if positive else self._negative + 1

        if self._speaking:
            self._length += 1
        # Stock publishes the inference before a state change. Preserve
        # Koetaba's existing start-before-inference order in ordinary mode.
        if self._filter is not None:
            self._emit(
                Event.INFERENCE_DONE,
                frames=[frame],
                score=score,
                elapsed=elapsed,
                raw=previous,
            )
        if not self._speaking:
            while len(self._history) > _PREFIX + detector._start:
                self._history.popleft()
            if self._positive >= detector._start:
                self._speaking = True
                self._published_silence = 0
                self._length = self._positive
                self._emit(Event.START_OF_SPEECH, frames=list(self._history))

        if self._filter is None:
            self._emit(
                Event.INFERENCE_DONE, frames=[frame], score=score, elapsed=elapsed
            )
        if self._speaking and self._negative >= detector._stop:
            self._end_speech()

    def _end_speech(self):
        self._speaking = False
        self._published_silence = self._negative
        self._emit(Event.END_OF_SPEECH, frames=list(self._history))
        self._history.clear()
        self._length = 0
