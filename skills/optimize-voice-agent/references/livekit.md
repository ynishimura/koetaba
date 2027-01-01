# LiveKit Agents

Identify the SDK, bundled detector versus explicit Silero plugin, process
preload and event loop. Preserve one process per job. Use Linux with at least
three CPUs and sufficient free memory for a disposable local replay.

```sh
uv run --isolated --no-project --python 3.13 --with 'koetaba==0.1.1' --with 'koetaba-livekit-agents[silero]==0.1.1' python -m livekit.plugins.koetaba
uv run --isolated --no-project --python 3.13 --with 'koetaba==0.1.1' --with 'koetaba-livekit-agents[silero]==0.1.1' koetaba benchmark --profile livekit --calls 1,8,32 --json jobs.json
```

Measure the whole process tree including the worker. Compare against the actual
detector with the same speech rules. Do not transfer Pipecat numbers to rooms.
The experimental worker [used more CPU in some rooms](https://github.com/ynishimura/koetaba/blob/main/examples/livekit-agents/ROOMS.md).
Keep stock pending real room results. Verify worker loss, socket permissions,
fallback and reconnect before rollout. Restore the old session factory for new jobs.
