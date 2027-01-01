"""Pipecat-specific buffering, resets and speech state transitions."""

import asyncio
import threading

try:
    from pipecat.audio.utils import exp_smoothing
    from pipecat.audio.vad.vad_analyzer import VADAnalyzer, VADState
    from pipecat.audio.volume import VOLUME_WINDOW_SECS
except ModuleNotFoundError as exc:
    if exc.name != "pipecat":
        raise
    raise ImportError(
        "SharedVADAnalyzer needs Pipecat. Install koetaba[pipecat]"
    ) from None

import numpy as np

from . import InferenceError, PoolClosed, QueueFull, StreamClosed


class SharedVADAnalyzer(VADAnalyzer):
    """Preserve Pipecat 1.19's VAD and reset policy without a session per call."""

    def __init__(self, pool, *, params=None):
        super().__init__(sample_rate=pool.sample_rate, params=params)
        self._pool = pool
        self._stream = pool._open()
        self._windows_since_reset = self._low_confidence_windows = 0
        self._silent_window = bytes(pool._window)
        self._meter_bytes = VOLUME_WINDOW_SECS * pool.sample_rate * 2
        self._silent_bytes = 0
        self._lock = asyncio.Lock()
        self._score = None
        self.set_sample_rate(pool.sample_rate)

    def num_frames_required(self):
        return self._pool._window // 2

    @property
    def closed(self) -> bool:
        """True if this call can no longer accept audio, or its pool cannot."""
        return bool(self._stream is None or self._pool._closed or self._pool._failure)

    def _get_smoothed_volume(self, audio):
        # Only a full meter of digital silence has known loudness. Keep
        # updating the rolling buffer and smoothing on every model window.
        self._silent_bytes = (
            self._silent_bytes + len(audio) if audio == self._silent_window else 0
        )
        if self._silent_bytes < self._meter_bytes:
            return super()._get_smoothed_volume(audio)
        self._volume_tracker.update(audio, self.sample_rate)
        return exp_smoothing(0.0, self._prev_volume, self._smoothing_factor)

    def _maybe_reset_model(self, score):
        # Pipecat 1.19 resets only after two seconds of 32 ms windows and five
        # low-confidence windows, and only while the prior state is quiet.
        self._windows_since_reset += 1
        self._low_confidence_windows = (
            self._low_confidence_windows + 1 if score < 0.1 else 0
        )
        if (
            self._windows_since_reset * 32 >= 2000
            and self._low_confidence_windows >= 5
            and self._vad_state == VADState.QUIET
        ):
            self._stream = self._pool._reset(self._stream)
            self._windows_since_reset = 0

    def set_sample_rate(self, sample_rate):
        if sample_rate != self._pool.sample_rate:
            raise ValueError(
                f"This pool scores audio at {self._pool.sample_rate} Hz, not "
                f"{sample_rate} Hz. Use the same value for audio_in_sample_rate "
                "in PipelineParams and for sample_rate in the pool"
            )
        super().set_sample_rate(sample_rate)

    def _check_open(self):
        self._pool._check_open()
        if self._stream is None:
            raise StreamClosed("analyzer closed")

    def _retire(self):
        stream, self._stream = self._stream, None
        if stream is not None:
            self._pool._discard(stream)

    async def analyze_audio(self, buffer):
        self._pool._check_loop()
        async with self._lock:
            self._check_open()
            if self._pool._inline:
                return self._run_analyzer(buffer)
            n = self._vad_frames_num_bytes
            total = len(self._vad_buffer) + len(buffer)
            if total >= 2 * n:
                # Pipecat finalizes speech transitions once per input chunk.
                # For multi-window chunks let its executor drive that exact loop.
                prefix = self._vad_buffer
                work = self._pool.loop.run_in_executor(
                    self._executor, self._run_analyzer, buffer
                )
                try:
                    return await asyncio.shield(work)
                except asyncio.CancelledError:
                    # A second hangup cannot stop the running executor thread.
                    # Keep the lock until it exits, even if pool shutdown makes
                    # its last submission fail. Preserve the caller's cancellation.
                    drain = asyncio.gather(work, return_exceptions=True)
                    while not drain.done():
                        try:
                            await asyncio.shield(drain)
                        except asyncio.CancelledError:
                            continue
                    self._retire()
                    raise
                except Exception as exc:
                    # Pipecat removes each window before scoring it. Only a
                    # failure on the first window leaves the model unchanged.
                    first = len(self._vad_buffer) == total - n
                    unchanged = QueueFull, InferenceError, PoolClosed
                    if first and isinstance(exc, unchanged):
                        self._vad_buffer = prefix
                    else:
                        self._retire()
                    raise
            if total >= n:
                pcm = (self._vad_buffer + buffer)[:n]
                try:
                    self._score = await self._pool._score(self._stream, pcm)
                except (asyncio.CancelledError, StreamClosed):
                    # The worker may already have advanced the RNN state.
                    self._retire()
                    raise
            return self._run_analyzer(buffer)

    def voice_confidence(self, buffer):
        score, self._score = self._score, None
        if score is None:
            self._check_open()
            pool = self._pool
            if pool._inline:
                score = pool._score_now(self._stream, buffer)
            elif threading.get_ident() == pool._loop_thread:
                raise RuntimeError("Use await analyze_audio() on the event loop")
            else:
                score = asyncio.run_coroutine_threadsafe(
                    pool._score(self._stream, buffer), pool.loop
                ).result()
        self._maybe_reset_model(score)
        return np.float32(score)

    async def cleanup(self):
        self._pool._check_loop()
        async with self._lock:
            self._retire()
            await super().cleanup()
