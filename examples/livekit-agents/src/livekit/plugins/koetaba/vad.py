"""LiveKit Agents VAD with shared inference or a job-local SDK model."""

import asyncio
import logging
import math
import time
from collections import deque
from collections.abc import Callable
from contextlib import aclosing, suppress

from livekit import rtc
from livekit.agents import vad
from livekit.agents.utils import ExpFilter
from livekit.agents.utils.audio import AudioByteStream
from livekit.agents.vad import VADEventType as Event

_RATE = 16000
_WINDOW = 512
_RAW_PCM = (bytearray, tuple)  # A complete mono window or two from one packet.
_INTERVAL = _WINDOW / _RATE
_METRICS_WINDOWS = math.ceil(1 / _INTERVAL)
_PREFIX = 5  # 160 ms of audio preceding the trigger
_HISTORY = int(30 / _INTERVAL)
_SPEECH_BYTES = 121 * _RATE  # 60.5 s of mono PCM16, including the prefix
_CONTEXT = 31  # 1 s that a call's next detector hears again

_log = logging.getLogger(__package__)


def _windows(seconds: float) -> int:
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("Minimum durations must be positive finite seconds")
    return math.ceil(seconds / _INTERVAL)


class _InlinePool:
    @staticmethod
    def stream():
        return _InlineStream()


class _InlineStream:
    def __init__(self):
        import numpy as np
        from livekit.local_inference import VAD

        self._model = VAD()
        self._samples = np.frombuffer

    async def score(self, pcm):
        # Yield even for backlogged audio. Never run a burst of native
        # predictions in a single turn of the job's event loop.
        await asyncio.sleep(0)
        return self._model.predict(self._samples(pcm, dtype="<i2"))

    async def score_pair(self, first, second):
        return await self.score(first), await self.score(second)

    async def reset(self):
        self._model.reset()

    async def aclose(self):
        self._model.close()


def _worker_failures():
    # Two of these load the native module, which a job needs only now.
    from koetaba import InferenceError, PoolClosed, QueueFull, StreamClosed
    from koetaba.shared import IncompatibleWorker

    return InferenceError, PoolClosed, QueueFull, StreamClosed, IncompatibleWorker


class _FallbackPool:
    """The shared worker until it fails, then a model in this job for good."""

    def __init__(self, pool):
        self.pool = pool
        self.reason = None

    def stream(self):
        return _InlineStream() if self.reason else _FallbackStream(self)


class _FallbackStream:
    def __init__(self, pool):
        self._pool = pool
        self._scorer = pool.pool.stream()
        self._recent = deque(maxlen=_CONTEXT)

    async def score(self, pcm):
        if self._recent is None:
            return await self._scorer.score(pcm)
        try:
            score = await self._scorer.score(pcm)
        except _worker_failures() as exc:
            await self._replace(exc)
            # Nobody has seen a score for this window, and the worker's history
            # is gone. The next detector can have it without counting it twice.
            return await self._scorer.score(pcm)
        self._recent.append(pcm)
        return score

    async def score_pair(self, first, second):
        if self._recent is None:
            return await self._scorer.score_pair(first, second)
        try:
            scores = await self._scorer.score_pair(first, second)
        except _worker_failures() as exc:
            # Neither result was published. Restore only previously completed
            # windows before scoring both members of this pair locally.
            await self._replace(exc)
            return await self._scorer.score_pair(first, second)
        self._recent.extend((first, second))
        return scores

    async def _replace(self, reason):
        await self._scorer.aclose()
        _log.warning("The shared worker failed. This job scores its audio: %s", reason)
        self._pool.reason = reason
        self._scorer = _InlineStream()
        # A model without context can take speech for silence and end a turn.
        recent, self._recent = self._recent, None
        for pcm in recent:
            await self._scorer.score(pcm)

    async def reset(self):
        from koetaba import StreamClosed

        # The next window finds out if the worker is gone.
        with suppress(StreamClosed):
            await self._scorer.reset()
        if self._recent is not None:
            self._recent.clear()

    async def aclose(self):
        await self._scorer.aclose()


class _BuiltinHistory:
    """Match the SDK's 500 ms prefix and 60 s speech buffer at 16 kHz."""

    def __init__(self):
        self._pcm = bytearray()
        self._hint = 0
        self._used = 0
        self._oldest = 0

    def silence(self, pcm):
        # A full 500 ms prefix occupies _RATE bytes of PCM16. Rotate in
        # place instead of reallocating the buffer every few quiet windows.
        if self._used != _RATE:
            self._pcm.extend(pcm)
            del self._pcm[:-_RATE]
            self._used = len(self._pcm)
            return
        end = self._oldest + 2 * _WINDOW
        if end <= _RATE:
            self._pcm[self._oldest : end] = pcm
        else:
            data = memoryview(pcm).cast("B")
            split = _RATE - self._oldest
            self._pcm[self._oldest :] = data[:split]
            self._pcm[: end - _RATE] = data[split:]
        self._oldest = end % _RATE

    def append(self, pcm):
        if self._oldest:
            # Restore chronological order once, on the first positive score.
            data = memoryview(self._pcm)
            self._pcm = bytearray().join(
                (data[self._oldest :], data[: self._oldest], pcm)
            )
            self._oldest = 0
            self._used = len(self._pcm)
            return
        end = self._used + 2 * _WINDOW
        if end > _SPEECH_BYTES:
            if self._used == _SPEECH_BYTES:
                return
            end = _SPEECH_BYTES
            pcm = memoryview(pcm).cast("B")[: end - self._used]
        if self._used < len(self._pcm):
            # A repeated short turn can fill the reserved space in place.
            self._pcm[self._used : end] = pcm
        else:
            self._pcm.extend(pcm)
        self._used = end

    def frames(self, *, finished):
        if finished:
            # Hand off exactly the audio received. Keep a bounded size hint,
            # never the allocation itself, through the next silence.
            del self._pcm[self._used :]
            data = memoryview(self._pcm).toreadonly()
            # A long monologue gives no useful estimate for a short reply.
            self._hint = self._used if self._used <= 4 * 2 * _RATE else 0
            self._pcm = self._pcm[-_RATE:]
            self._used = len(self._pcm)
        elif self._hint > self._used:
            # The reserved buffer takes over from the prefix. Give the old
            # storage to the onset event instead of making a second copy.
            prefix = self._pcm
            self._pcm = bytearray(self._hint)
            self._pcm[: self._used] = prefix
            data = memoryview(prefix).toreadonly()
        else:
            data = bytes(self._pcm)
        return [rtc.AudioFrame(data, _RATE, 1, len(data) // 2)]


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
        self._policy = None
        self._shared_builtin = False
        self._paired = False

    @classmethod
    def inline(cls, *, on_error):
        """One real-time call per job, using LiveKit's bundled Silero weights.

        A synchronous prediction occupies the job loop for one 32 ms window's
        compute time. Use shared() for isolation or multiple busy streams.
        """
        return cls.silero_defaults(_InlinePool(), on_error=on_error, policy="builtin")

    @classmethod
    def shared(
        cls,
        socket_path,
        *,
        on_error,
        timeout=5.0,
        policy="plugin",
        fallback=False,
        paired=False,
    ):
        """Use LiveKit's Silero policy and one connection per stream.

        Create this in each job. The first complete window connects to the
        worker. Handle errors in the session that owns this detector.
        With the builtin policy and a compatible worker, paired=True sends
        two ready windows together without waiting for the next packet.

        With fallback=True the call goes on with LiveKit's bundled Silero in
        this job when the worker fails, is full or is absent. It stays there.
        on_error then only reports a failure of that model.
        """
        if paired and policy != "builtin":
            raise ValueError("paired windows require policy='builtin'")
        try:
            from koetaba.shared import RemotePool
        except ModuleNotFoundError as exc:
            raise RuntimeError(
                "Install a Koetaba build with shared worker support"
            ) from exc
        options = {"paired": True} if paired else {}
        pool = RemotePool(socket_path, timeout=timeout, **options)
        detector = cls.silero_defaults(
            _FallbackPool(pool) if fallback else pool, on_error=on_error, policy=policy
        )
        detector._shared_builtin = policy == "builtin"
        detector._paired = paired
        return detector

    @classmethod
    def silero_defaults(cls, pool, *, on_error=None, policy="plugin"):
        """Use the explicit plugin or bundled AgentSession policy in Agents 1.9.7."""
        if policy not in ("plugin", "builtin"):
            raise ValueError("policy must be 'plugin' or 'builtin'")
        detector = cls(
            pool,
            on_error=on_error,
            min_speech_duration=0.05,
            min_silence_duration=0.55 if policy == "plugin" else 0.25,
            activation_threshold=0.5,
            deactivation_threshold=0.35,
        )
        detector._policy = policy
        return detector

    @property
    def fallback_reason(self) -> Exception | None:
        """Why this detector left the shared worker, or None."""
        return getattr(self._pool, "reason", None)

    @property
    def model(self):
        return "silero"

    @property
    def provider(self):
        return "koetaba"

    def stream(self):
        return _Stream(self)


class _StreamQueue:
    """Unbounded, loop-local queue for builtin streams."""

    __slots__ = ("_items", "_loop", "_waiters", "closed")

    def __init__(self):
        self._loop = asyncio.get_running_loop()
        self._items = deque()
        self._waiters = deque()
        self.closed = False

    def send_nowait(self, item):
        # The stream checks for closed input before pushing. Its output
        # closes only once the scoring task has stopped producing events.
        self._items.append(item)
        if self._waiters:
            self._wake()

    def close(self):
        self.closed = True
        self._wake()

    def _wake(self):
        # One ready item needs just one reader. On close wake everyone.
        while self._waiters:
            waiter = self._waiters.popleft()
            if not waiter.done():
                waiter.set_result(None)
                if not self.closed:
                    return

    def __aiter__(self):
        return self

    async def __anext__(self):
        while not self._items:
            if self.closed:
                raise StopAsyncIteration
            waiter = self._loop.create_future()
            self._waiters.append(waiter)
            try:
                await waiter
            except asyncio.CancelledError:
                if waiter in self._waiters:
                    self._waiters.remove(waiter)
                elif self._items:
                    # Cancelled after notification but before taking the item.
                    self._wake()
                raise
        return self._items.popleft()

    recv = __anext__


class _Stream(vad.VADStream):
    def __init__(self, detector):
        self._detector = detector
        self._index = 0
        self._packetizer = bytearray()
        # Inline and shared can both score owned PCM and deliver events
        # directly. Only shared keeps the scorer across flush boundaries.
        self._direct = detector._shared_builtin or isinstance(
            detector._pool, _InlinePool
        )
        if not self._direct:
            super().__init__(detector)
            return

        # LiveKit 1.9.x normally tees every event to a metrics task. Accumulate
        # the same counters as we produce the events and queue each event once.
        self._vad = detector
        self._input_ch = _StreamQueue()
        self._event_ch = self._event_aiter = _StreamQueue()
        self._last_activity_time = time.perf_counter()
        self._count = 0
        self._duration = 0.0
        self._task = asyncio.create_task(self._main_task())
        self._task.add_done_callback(lambda _: self._event_ch.close())

    async def aclose(self):
        if not self._direct:
            return await super().aclose()
        from livekit.agents.utils import aio

        self._input_ch.close()
        await aio.cancel_and_wait(self._task)
        self._event_ch.close()

    def _report_metrics(self):
        from livekit.agents.metrics import VADMetrics
        from livekit.agents.metrics.base import Metadata

        self._vad.emit(
            "metrics_collected",
            VADMetrics(
                timestamp=time.time(),
                idle_time=time.perf_counter() - self._last_activity_time,
                inference_count=self._count,
                inference_duration_total=self._duration,
                label=self._vad._label,
                metadata=Metadata(
                    model_name=self._vad.model, model_provider=self._vad.provider
                ),
            ),
        )
        self._duration = 0.0
        self._count = 0

    def push_frame(self, frame):
        # At 16 kHz wake the scoring task once per window, not per packet.
        # Leave downmixing and other sample rates on the SDK path. Forward
        # any partial frame first so the consumer can detect a rate change.
        if self._packetizer is not None:
            if frame.sample_rate == _RATE and frame.num_channels == 1:
                if self._input_ch.closed or self._event_ch.closed:
                    self._check_input_not_ended()
                    self._check_not_closed()
                # Copy incoming samples straight into the next event's buffer.
                # The caller may reuse the packet as soon as push_frame returns.
                samples = frame.data
                pending = self._packetizer
                take = _WINDOW - len(pending) // 2
                size = len(samples)
                if size < take:
                    pending.extend(samples)
                    return
                pending.extend(samples if size == take else samples[:take])
                while True:
                    # A 50 ms room packet often completes a second window.
                    if self._detector._paired and size - take >= _WINDOW:
                        second = bytearray(samples[take : take + _WINDOW])
                        self._input_ch.send_nowait((pending, second))
                        take += _WINDOW
                    elif self._direct:
                        self._input_ch.send_nowait(pending)
                    else:
                        self._input_ch.send_nowait(
                            rtc.AudioFrame(pending, _RATE, 1, _WINDOW)
                        )
                    if size - take < _WINDOW:
                        self._packetizer = (
                            bytearray(samples[take:]) if size > take else bytearray()
                        )
                        return
                    pending = bytearray(samples[take : take + _WINDOW])
                    take += _WINDOW
            if self._packetizer:
                tail = self._packetizer
                super().push_frame(rtc.AudioFrame(tail, _RATE, 1, len(tail) // 2))
            self._packetizer = None
        super().push_frame(frame)

    def flush(self):
        super().flush()
        self._packetizer = bytearray()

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
        if self._detector._shared_builtin:
            # One connection for the stream lifetime. The next request carries
            # FRESH so a boundary never races the preceding prediction.
            async with aclosing(self._detector._pool.stream()) as scorer:
                async for first in self._input_ch:
                    if isinstance(first, self._FlushSentinel):
                        continue
                    if self._index:
                        await scorer.reset()
                        self._index = 0
                    await self._segment(scorer, first)
            return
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
        rate = _RATE if isinstance(frame, _RAW_PCM) else frame.sample_rate
        policy = self._detector._policy
        self._filter = ExpFilter(alpha=0.35) if policy == "plugin" else None
        resampler = None
        if rate != _RATE:
            quality = rtc.AudioResamplerQuality
            resampler = rtc.AudioResampler(
                rate, _RATE, quality=quality.QUICK if policy else quality.MEDIUM
            )
        self._audio = None
        self._history = (
            _BuiltinHistory() if policy == "builtin" else deque(maxlen=_HISTORY)
        )
        self._speaking = False
        self._published_silence = 0
        self._positive = self._negative = self._length = 0
        # Only the initial run of mono windows arrives as raw PCM.
        # After a format switch push_frame stays on the SDK path until flush.
        while isinstance(frame, _RAW_PCM):
            start = time.perf_counter()
            if isinstance(frame, tuple):
                first, frame = frame
                previous, score = await scorer.score_pair(first, frame)
                elapsed = (time.perf_counter() - start) / 2
                self._step(
                    rtc.AudioFrame(first, _RATE, 1, _WINDOW), first, previous, elapsed
                )
            else:
                score = await scorer.score(frame)
                elapsed = time.perf_counter() - start
            self._step(rtc.AudioFrame(frame, _RATE, 1, _WINDOW), frame, score, elapsed)
            frame = await self._input_ch.recv()
        while not isinstance(frame, self._FlushSentinel):
            if rate != frame.sample_rate:
                raise ValueError("Flush before changing the input sample rate")
            if (
                self._audio is None
                and not resampler
                and frame.samples_per_channel == _WINDOW
            ):
                await self._score(scorer, frame)
            else:
                if self._audio is None:
                    self._audio = AudioByteStream(_RATE, 1, _WINDOW)
                await self._score_frames(
                    scorer, resampler.push(frame) if resampler else [frame]
                )
            frame = await self._input_ch.recv()
        if self._detector._shared_builtin:
            # SDK hard flush drops the resampler tail and active speech. An
            # STT end-of-turn has already told the session about that speech.
            self._history = None
            return
        if resampler:
            await self._score_frames(scorer, resampler.flush())
        if self._speaking:
            self._end_speech()

    async def _score_frames(self, scorer, frames):
        for frame in frames:
            for window in self._audio.push(frame.data.cast("B")):
                await self._score(scorer, window)

    async def _score(self, scorer, window):
        start = time.perf_counter()
        pcm = window.data
        score = await scorer.score(
            pcm if self._detector._shared_builtin else bytes(pcm)
        )
        self._step(window, pcm, score, time.perf_counter() - start)

    def _emit(self, kind, *, frames, score=0.0, elapsed=0.0, positive=0, negative=0):
        if self._detector._policy is None:
            positive = self._positive
            negative = self._negative
            silence = self._negative
        else:
            silence = self._published_silence
        if self._direct:
            if kind is Event.INFERENCE_DONE:
                self._count += 1
                self._duration += elapsed
                if self._count == _METRICS_WINDOWS:
                    self._report_metrics()
            else:
                self._last_activity_time = time.perf_counter()
        # While a turn is active _length includes the current pause. Only
        # count that pause as speech once speech actually resumes.
        speech = (self._length - self._negative) * _INTERVAL if self._length else 0.0
        self._event_ch.send_nowait(
            vad.VADEvent(
                type=kind,
                samples_index=self._index,
                timestamp=self._index / _RATE,
                speech_duration=speech,
                silence_duration=silence * _INTERVAL if silence else 0.0,
                frames=frames,
                probability=score,
                inference_duration=elapsed,
                speaking=self._speaking,
                raw_accumulated_speech=positive * _INTERVAL if positive else 0.0,
                raw_accumulated_silence=negative * _INTERVAL if negative else 0.0,
            )
        )

    def _step(self, frame, pcm, score, elapsed):
        self._index += _WINDOW
        detector = self._detector
        if detector._policy:
            # Silero reports the preceding threshold counters on inference
            # and zeroes on transitions. Published silence tracks user state.
            previous_positive = self._positive
            previous_negative = self._negative
            if not self._speaking:
                self._published_silence += 1
            if self._filter is not None:
                score = self._filter.apply(exp=1.0, sample=score)
            positive = score >= detector._activate or (
                self._speaking and score > detector._deactivate
            )
        else:
            positive = score >= (
                detector._deactivate if self._speaking else detector._activate
            )
        if detector._policy != "builtin":
            self._history.append(frame)
        elif self._speaking or positive:
            self._history.append(pcm)
        else:
            self._history.silence(pcm)
        self._positive = self._positive + 1 if positive else 0
        self._negative = 0 if positive else self._negative + 1

        if self._speaking:
            self._length += 1
        # Stock publishes the inference before a state change. Preserve
        # Koetaba's existing start-before-inference order in ordinary mode.
        if detector._policy:
            self._emit(
                Event.INFERENCE_DONE,
                frames=[frame],
                score=score,
                elapsed=elapsed,
                positive=previous_positive,
                negative=previous_negative,
            )
            # Builtin already trims its prefix in silence. A matching score
            # cannot change the current speech state.
            if detector._policy == "builtin" and self._speaking == positive:
                return
        if not self._speaking:
            if (
                detector._policy != "builtin"
                and len(self._history) > _PREFIX + detector._start
            ):
                self._history.popleft()
            if self._positive >= detector._start:
                self._speaking = True
                self._published_silence = 0
                self._length = self._positive
                self._emit(Event.START_OF_SPEECH, frames=self._speech_frames())

        if detector._policy is None:
            self._emit(
                Event.INFERENCE_DONE, frames=[frame], score=score, elapsed=elapsed
            )
        if self._speaking and self._negative >= detector._stop:
            self._end_speech()

    def _speech_frames(self):
        if self._detector._policy == "builtin":
            return self._history.frames(finished=not self._speaking)
        return list(self._history)

    def _end_speech(self):
        self._speaking = False
        self._published_silence = self._negative
        self._emit(Event.END_OF_SPEECH, frames=self._speech_frames())
        if self._detector._policy != "builtin":
            self._history.clear()
        self._length = 0
