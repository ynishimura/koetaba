# Comparing Koetaba with bundled Silero

For the newer [matched Linux trials](MATCHED.md), the job loop, SDK
preload and CPU masks stay the same within each pair. The inline path
can keep the SDK's normal model preload.

Use this Linux configuration for a workload that needs VAD and **does
not run the local end-of-turn model**, including as a fallback. A job
still owns its own `AgentSession`. All jobs use one Koetaba worker.
The 16 kHz mono path now assembles complete 512-sample windows before
waking the scorer. Ten 10 ms packets produce three scoring requests,
and a flush discards the remaining partial window.

## When to use it

Check the model that the application actually runs. In LiveKit Agents
1.9.7, omitting `vad` selects the bundled detector. Using `vad=None`
disables it. The explicit Silero plugin has a different
[decision policy](README.md#share-a-worker-across-jobs).

Linux normally shares the SDK's preloaded local models across jobs.
[LiveKit's preload setting](https://docs.livekit.io/agents/logic/turns/turn-detector/#local-model-preloading)
affects **both** VAD and the local turn detector. Disabling preloading
does not disable either detector. If a job later uses the local turn
model, it can load its own weights. Keep normal preloading in that case.

## Setup

Build and install [both wheels](README.md#build-the-wheels) from this
checkout. Use Python 3.13 on Linux. On the worker, install
`livekit-plugins-silero==1.9.7`, `onnxruntime==1.32.0` and
`uvloop==0.24.0`. From the checkout, convert the supported original
model once with the [matrix converter](../../docs/models.md#optional-matrix-model).
It checks scores and recurrent state before writing the file.

```sh
mkdir -m 700 -p "$HOME/.koetaba"
original=$(python -c 'from importlib.metadata import distribution
print(distribution("livekit-plugins-silero").locate_file("livekit/plugins/silero/resources/silero_vad.onnx"))')
matrix="$HOME/.koetaba/matrix.onnx"
uv run --no-project --python 3.13 --with-requirements tools/matrix/requirements.txt \
  python tools/matrix/convert.py "$original" "$matrix"
taskset -c 6-7 koetaba serve "$HOME/.koetaba/vad.sock" \
  --model "$matrix" --max-wait-us 1800 --uvloop
```

In the agent environment, install `uvloop==0.24.0` and put
[preload_uvloop.py](preload_uvloop.py) on the Python import path.
Configure the server before it creates the Linux forkserver. Include
these entries alongside any existing preload modules. The module sets
the Python 3.13 event loop policy in the forkserver, so **all job I/O**
uses uvloop. Confirm the loop and the active detector in the job.
See [check_worker.py](check_worker.py) for an example.

```python
from pathlib import Path

from livekit.agents import AgentServer, AgentSession
from livekit.plugins.koetaba import KoetabaVAD

server = AgentServer(preload_modules=["koetaba.shared", "preload_uvloop"])


def make_session(on_error):
    return AgentSession(
        vad=KoetabaVAD.shared(
            Path.home() / ".koetaba/vad.sock", policy="builtin", on_error=on_error
        ),
        turn_handling={"turn_detection": "manual"},
    )
```

The replay uses manual turn handling. Keep your application's turn
handling and [failure callback](README.md#share-a-worker-across-jobs).
Start the application on CPUs 0–5 with the worker on 6–7, for example
`LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE=0 taskset -c 0-5 python agent.py start`.
Adapt the masks to your container. Do not change the preload setting
globally. Remove the prefix and the added preload modules to restore
the original startup configuration. Roll back new jobs by omitting
`vad` and let existing sessions drain.

## Results at 64 jobs

The complete deployment used less CPU and memory than stock Agents
in the three pairs that met the latency budget. Median paired savings
were **19.2% CPU time and 21.3% peak PSS**. Changing the job loop and
skipping an unused model preload contribute to the result. When both
sides used the same loop and preload settings, the tests did **not**
show a consistent CPU advantage for sharing.

Each cell below shows **CPU seconds / peak PSS in MiB / p99 in ms**.
The order column identifies which ran first. D denotes the bundled
detector. X denotes shared Koetaba with the builtin policy, the
converted model, two of eight CPUs for the worker, uvloop and a maximum
1.8 ms batch wait. The 1.8 ms wait applies to this experiment only.
The operating point changed from the [earlier sweep](LINUX.md), which
used the original graph, the previous frame handling and zero wait.

### Complete deployment versus stock

[Raw summary](results/linux-stock.json). D uses the SDK's normal Linux
preload and asyncio jobs. X skips local model preloading and uses uvloop
jobs. This comparison changes the application configuration as well as
the detector. Both use manual turn handling.

| Order | Stock (D) | VAD-only deployment (X) | CPU saved | PSS saved | p99 gate |
| --- | ---: | ---: | ---: | ---: | --- |
| DX | 13.40 / 1723 / 20.85 | 8.60 / 1360 / 4.51 | 35.8% | 21.1% | Failed on D |
| XD | 11.85 / 1726 / 5.57 | 7.79 / 1354 / 4.42 | 34.3% | 21.5% | Passed |
| DX | 13.62 / 1720 / 12.27 | 11.21 / 1362 / 17.79 | 17.7% | 20.8% | Passed |
| XD | 12.09 / 1726 / 8.02 | 9.77 / 1359 / 6.31 | 19.2% | 21.3% | Passed |

The first pair is excluded from the savings estimate. In the third
pair X traded a slower tail for lower resource use. The budget was
20 ms for both event and publisher p99, set before each trial.

### Same job loop and preload settings

[Normal SDK preload](results/linux-builtin-default.json). Both use
uvloop jobs. The bundled detector used less CPU and memory in every pair.

| Order | Bundled (D) | Shared (X) | CPU saved | PSS saved |
| --- | ---: | ---: | ---: | ---: |
| DX | 9.80 / 1736 / 8.36 | 11.06 / 1773 / 8.89 | -12.9% | -2.1% |
| XD | 7.68 / 1729 / 7.70 | 10.12 / 1767 / 5.27 | -31.8% | -2.2% |
| DX | 6.65 / 1735 / 2.07 | 9.87 / 1757 / 7.68 | -48.4% | -1.3% |
| XD | 10.59 / 1717 / 6.29 | 11.42 / 1748 / 10.38 | -7.8% | -1.8% |

[Preloading disabled on both sides](results/linux-builtin-off.json).
Both use uvloop jobs. X used 4.8–6.3% less PSS. CPU savings changed
sign, with a median of -0.5%. All eight pairs with matching SDK
settings passed the p99 gate.

| Order | Bundled (D) | Shared (X) | CPU saved | PSS saved |
| --- | ---: | ---: | ---: | ---: |
| DX | 9.20 / 1440 / 2.75 | 8.54 / 1351 / 4.16 | 7.2% | 6.2% |
| XD | 11.54 / 1440 / 8.69 | 9.20 / 1352 / 4.43 | 20.3% | 6.1% |
| DX | 10.64 / 1435 / 4.09 | 12.15 / 1366 / 9.42 | -14.2% | 4.8% |
| XD | 8.49 / 1441 / 3.06 | 9.18 / 1350 / 8.38 | -8.1% | 6.3% |

### Correctness and limits

Each series used 64 staggered synthetic tracks, a 1.28 s warm-up and
8.32 s of measured 16 kHz audio per job in each of four rounds.
The [Linux setup and timing boundary](LINUX.md#measurement-boundary)
apply. The replay includes the worker and jobs, including the cost of
feeding audio. It excludes cold start, AgentServer, WebRTC and other
AI services. The host was a shared Apple M2 Max running a Linux arm64 VM.
These trials cannot predict the price or capacity of a production instance.

All 199,680 measured windows per side across the three series matched
on speaking flags, event positions and durations. The greatest score
difference against bundled Silero was below 0.00000513.
[Replaying the same tracks](linux_reference.py) through isolated
Koetaba streams with the original ONNX graph and a batch limit of one
produced [identical scores](results/linux-references.json) for the
converted worker in every series. The same 64 tracks repeat across
rounds. This measures consistency on synthetic speech.

## Reproduce the three comparisons

Use the [Linux replay setup](LINUX.md#reproduce), including the two
raw fixtures under `$work`, and the matrix graph generated above.
Run the series separately on an idle machine. Compare one deployment
at a time and keep the failed pairs.

```sh
unset LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE
run_pairs() {
  name=$1
  shift
  "$py" "$series" "$work/$name" --data "$work" --calls 64 \
    --rounds 4 --loops 2 --builtin-matrix "$matrix" "$@"
  "$py" "$series" "$work/$name" --summarize > "$work/$name.json"
  "$py" examples/livekit-agents/linux_reference.py "$work/$name" \
    --data "$work" > "$work/$name-reference.json"
}
run_pairs builtin-default --job-uvloop
LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE=0 run_pairs builtin-off --job-uvloop
run_pairs stock --deployment
```

For the separate dispatch check, use a local LiveKit server executable
and 48 kHz mono PCM16LE. Set `ORT_LIBRARY` and `SILERO_MODEL` to
the original runtime and graph as in the [local checks](README.md#try-it-locally).
The check starts two rooms, exercises rollback with the worker stopped
and dispatches two fresh rooms to a separate worker running the matrix
graph. It checks the job event loop. It does not measure performance.

```sh
PYTHONPATH="$PWD/examples/livekit-go" "$py" examples/livekit-agents/check_worker.py \
  "$(command -v livekit-server)" "$work/48000.raw" --matrix "$matrix" --disable-preload
```
