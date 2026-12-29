"""Optional CPU instrumentation for the VAD-on/off experiment."""

import time

from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADState


class MeteredSilero(SileroVADAnalyzer):
    """Read the CPU clock inside Pipecat's per-call executor thread."""

    def __init__(self):
        super().__init__()
        self.reset_counters()

    def reset_counters(self):
        self.vad_ns = self.score_ns = self.windows = self.speaking = 0

    def _run_analyzer(self, buffer):
        start = time.thread_time_ns()
        result = super()._run_analyzer(buffer)
        self.vad_ns += time.thread_time_ns() - start
        self.speaking += int(result == VADState.SPEAKING)
        return result

    def voice_confidence(self, buffer):
        start = time.thread_time_ns()
        score = super().voice_confidence(buffer)
        self.score_ns += time.thread_time_ns() - start
        self.windows += 1
        if isinstance(score, int):
            raise TypeError("Silero returned the inference error fallback")
        return score
