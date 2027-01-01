---
name: optimize-voice-agent
description: Diagnose Silero VAD CPU and memory in concurrent Pipecat calls or LiveKit Agents jobs. Compare a shared Koetaba worker with stock and decide whether to migrate or keep the baseline.
---

# Optimize a voice agent

1. Identify the current analyzer, calls per loop, processes per host, sample rate,
   latency and memory budgets. Run `python3 <skill-dir>/scripts/diagnose.py app.py`
   with explicitly selected Python sources. It parses imports without importing the app.
   Check factories and deployment settings manually. Imports alone cannot establish topology.
2. Stop for GPU-only workloads, transcription, diarization or turn prediction.
   Prefer the existing detector for a few calls unless measurements justify a trial.
   Never assume all service CPU is spent on VAD.
3. Select [Pipecat](references/pipecat.md) or [LiveKit](references/livekit.md).
   Use a fresh sandbox with synthetic data and only authorized downloads.
   Never send recordings, tokens or project sources to a service.
4. Follow the [measurement checklist](references/benchmark.md). Report the baseline,
   commands, versions, load, decision parity, p99, memory, CPU and limitations.
   Separate a candidate worth testing from a production recommendation.
5. If authorized, test the smallest reversible change on a branch. Preserve
   the old factory, lockfile and stock tests. Compare timelines, overload and recovery.
   On regressions use the original factory for new calls, drain existing streams,
   close the pool and revert only your changes. Leave production untouched.
