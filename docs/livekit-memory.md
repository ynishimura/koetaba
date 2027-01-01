# Reduce LiveKit Agents job memory

First identify the detector. An AgentSession with bundled Silero and an explicit plugin can have very different costs. Compare the whole process tree including parent and shared worker under matching preload and loop settings.

## Run a comparison

See the [setup and decision guide](adoption.md). Use the separate LiveKit environment below.

```sh
uv run --isolated --no-project --python 3.13 --with 'koetaba==0.1.1' --with 'koetaba-livekit-agents[silero]==0.1.1' koetaba benchmark --profile livekit --calls 1,8,32 --json jobs.json
```

The [local profile](benchmarks.md) needs three CPUs and sufficient memory. It replays sessions without rooms. Compare peak PSS, CPU time, event timing and decisions against your actual baseline. In [real rooms](../examples/livekit-agents/ROOMS.md) the tested worker consumed 5–17% more CPU than bundled Silero at 4–48 calls.

## When to stop

Retain the bundled detector unless representative trials justify a change. Test [worker failure](../examples/livekit-agents/README.md#when-the-worker-fails) before switching new jobs. Restore the original session factory to roll back.

[Migration and rollback checklist](adoption.md#migrate-and-revert)
