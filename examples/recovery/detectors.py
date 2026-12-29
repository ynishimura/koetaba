"""Use stock Silero for Pipecat calls while the shared worker is unavailable.

One Detectors object serves all calls of a process. New calls use the worker as
long as it scores a probe. A call that loses the worker starts over with stock
Silero. A call never returns to the worker, so it changes at most once.
"""

import asyncio
import random
from collections import Counter
from contextlib import suppress
from time import monotonic

from koetaba import InferenceError, PoolClosed, QueueFull, StreamClosed
from koetaba.shared import IncompatibleWorker, RemotePool
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADAnalyzer, VADState

UNAVAILABLE = PoolClosed, StreamClosed, InferenceError, IncompatibleWorker


class NoDetector(RuntimeError):
    """The worker is unavailable and every fallback is taken. End the call."""


class Detectors:
    """Watch the worker at a socket and choose the detector of every call.

    max_fallbacks bounds the stock sessions of this process, which take memory
    and CPU time that the worker saves otherwise. Reserve both on the host.
    """

    def __init__(
        self,
        path,
        *,
        sample_rate=16000,
        max_fallbacks=4,
        interval=1.0,
        steady=5.0,
        timeout=1.0,
        max_backoff=10.0,
    ):
        self.pool = RemotePool(path, sample_rate=sample_rate, timeout=timeout)
        self.max_fallbacks = max_fallbacks
        self.interval, self.steady = interval, steady
        self.max_backoff = max_backoff
        self.healthy = False  # New calls use the worker.
        self.reason = "not probed yet"
        self.fallbacks = 0
        self.counts = Counter()
        self._loading = asyncio.Lock()
        self._spare = self._task = None

    async def __aenter__(self):
        # Load one stock session now. A missing model must not wait for an outage.
        if self.max_fallbacks:
            self._spare = await self._load()
        with suppress(QueueFull):
            self.healthy = await self._probe()
        self._task = asyncio.create_task(self._watch(), name="koetaba-probe")
        return self

    async def __aexit__(self, *exc):
        self._task.cancel()
        with suppress(asyncio.CancelledError):
            await self._task
        if self._spare is not None:
            await self._spare.cleanup()

    async def open(self, *, params=None):
        """Return an analyzer for one new call, or raise NoDetector."""
        if self.healthy:
            self.counts["shared"] += 1
            return CallAnalyzer(self, self.pool.analyzer(params=params), params)
        try:
            return CallAnalyzer(self, await self.fall_back(params), params)
        except NoDetector:
            self.counts["refused"] += 1
            raise

    async def fall_back(self, params):
        """Take a stock analyzer. Sessions load one after another, off the loop."""
        if self.fallbacks >= self.max_fallbacks:
            raise NoDetector(f"{self.reason}, and all fallbacks are taken")
        self.fallbacks += 1
        self.counts["fallback"] += 1
        try:
            async with self._loading:
                analyzer, self._spare = self._spare, None
                analyzer = analyzer or await self._load()
        except BaseException:
            self.fallbacks -= 1
            raise
        if params is not None:
            analyzer.set_params(params)
        return analyzer

    async def _load(self):
        rate = self.pool.sample_rate
        analyzer = await asyncio.to_thread(SileroVADAnalyzer, sample_rate=rate)
        analyzer.set_sample_rate(rate)
        return analyzer

    async def _probe(self):
        """Score real audio like a call would. Raises QueueFull if there is no room."""
        stream = self.pool.stream()
        try:
            await stream.score(bytes(self.pool._window))
        except UNAVAILABLE as exc:
            self.reason = str(exc)
            return False
        finally:
            await stream.aclose()
        return True

    async def _watch(self):
        delay, since = self.interval, monotonic()
        while True:
            # Many processes lose one worker at once. Do not return in step.
            await asyncio.sleep(delay * random.uniform(0.5, 1))
            try:
                works = await self._probe()
            except QueueFull:
                # A full worker is busy, not broken. Leave everything as it is.
                self.counts["full"] += 1
                continue
            if not works:
                self.healthy, since = False, None
                delay = min(2 * delay, self.max_backoff)
                continue
            delay, since = self.interval, since or monotonic()
            # Return only after the worker has kept working for a while.
            if monotonic() - since >= self.steady:
                self.healthy = True


class CallAnalyzer(VADAnalyzer):
    """The detector of one call, which survives the loss of the worker once."""

    def __init__(self, detectors, analyzer, params):
        super().__init__(sample_rate=detectors.pool.sample_rate, params=params)
        self._detectors = detectors
        self._analyzer = analyzer
        self._first = b""  # Audio of a call that has no score yet.
        self._refused = False
        self.set_sample_rate(detectors.pool.sample_rate)

    @property
    def shared(self):
        stock = isinstance(self._analyzer, SileroVADAnalyzer)
        return self._analyzer is not None and not stock

    def num_frames_required(self):
        return self._detectors.pool.sample_rate * 32 // 1000

    def voice_confidence(self, buffer):
        return self._analyzer.voice_confidence(buffer)

    def set_sample_rate(self, sample_rate):
        # The analyzer of the worker refuses a rate that its pool does not have.
        self._analyzer.set_sample_rate(sample_rate)
        super().set_sample_rate(sample_rate)

    def set_params(self, params):
        super().set_params(params)
        if self._analyzer is not None:
            self._analyzer.set_params(params)

    async def analyze_audio(self, buffer):
        if self._analyzer is None:
            await self._replace()
        if self._first is not None:
            self._first += buffer
        try:
            self._vad_state = await self._analyzer.analyze_audio(buffer)
        except (QueueFull, *UNAVAILABLE) as exc:
            if self._first is not None and not isinstance(exc, StreamClosed):
                # The worker has no place for this call or is gone. It accepted
                # nothing, so the next detector can have all of the audio.
                await self._replace()
                self._vad_state = await self._analyzer.analyze_audio(self._first)
            elif isinstance(exc, QueueFull):
                # The worker is busy. Skip this audio and keep the state.
                self._detectors.counts["skipped"] += 1
            else:
                # The worker may have scored this audio, so nobody does it again.
                # QUIET ends an utterance that was open. The next detector starts
                # without history and reports speech again if the caller talks.
                self._detectors.counts["lost"] += 1
                await self._drop()
                self._vad_state = VADState.QUIET
        if self._first is not None and len(self._first) >= self._vad_frames_num_bytes:
            self._first = None
        return self._vad_state

    async def _replace(self):
        await self._drop()
        try:
            # Audio that arrives while a session loads waits for it.
            self._analyzer = await self._detectors.fall_back(self._params)
        except NoDetector:
            self._detectors.counts["refused"] += not self._refused
            self._refused = True
            raise

    async def _drop(self):
        analyzer, self._analyzer = self._analyzer, None
        if analyzer is not None:
            if isinstance(analyzer, SileroVADAnalyzer):
                self._detectors.fallbacks -= 1
            await analyzer.cleanup()

    async def cleanup(self):
        await super().cleanup()
        await self._drop()
