# When does a shared VAD help LiveKit Agents?

For the Linux SDK's bundled VAD and a four-way comparison at 1–64 jobs,
see the [Linux replay](LINUX.md). The macOS measurements below use the
explicit Silero plugin as the control.

If each job loads its own Silero model, try [one worker on the same host](README.md#share-a-worker-across-jobs).
Keep each job in its own process. The worker holds one ONNX Runtime session
and keeps separate history for each connection.

At eight concurrent jobs, sharing saved private memory and CPU time in
all four pairs on one Mac. The median reductions were 18.8% and 8.1%.
All 12,480 per-window speaking flags matched, along with the start and
end positions of all 96 utterances. Latency varied. In one pair p99
rose from 6.248 to 11.045 ms. Check your own latency budget.

For a single job the extra process cost more CPU time and memory in
both pairs. With 16 jobs CPU time fell about 10% in both pairs, but
private memory went up in one and down in the other. A model count
alone cannot predict total memory use.

## Recorded pairs

Apple M2 Max, macOS arm64, CPython 3.13.13, LiveKit Agents and Silero
1.9.7, RTC 1.3.0 and ONNX Runtime 1.32.0. The wheels were built from
source on top of `079af70`. The recordings include hashes of the model,
input PCM for each job, measurement script, socket code and VAD plugin.
Each job ran three synthetic utterances in 12.48 seconds, or 390 windows.
The host was not dedicated to this test.

Positive savings mean the shared configuration used less. The table
shows each pair. The reductions above are medians of paired percentages.

| Jobs | First run | CPU saved | USS saved | RSS saved | Stock p99 (ms) | Shared p99 (ms) |
| ---: | --- | ---: | ---: | ---: | ---: | ---: |
| 1 | Stock | -7.2% | -12.3% | -16.0% | 4.778 | 4.684 |
| 1 | Shared | -4.3% | -16.3% | -18.9% | 4.416 | 5.203 |
| 8 | Stock | 3.5% | 18.7% | 22.4% | 5.319 | 5.597 |
| 8 | Shared | 10.6% | 18.9% | 22.6% | 5.478 | 5.501 |
| 8 | Stock | 5.5% | 6.7% | 14.5% | 6.248 | 11.045 |
| 8 | Shared | 11.3% | 19.2% | 22.7% | 8.068 | 5.409 |
| 16 | Stock | 10.2% | -13.6% | 4.3% | 25.729 | 11.330 |
| 16 | Shared | 9.8% | 22.0% | 25.8% | 11.703 | 11.156 |

All 25,740 windows per configuration completed with matching decisions.
Only the 16-job runs had events more than 32 ms late, 40 with stock
and 12 with sharing. At eight jobs the worker ran 3,079–3,116 batches
for 3,121 windows per trial. Most batches held just one window. These
results measure the entire change of VAD implementation and transport
and cannot isolate the effect of batching.

Raw measurements for [one job](results/m2-max-1.json),
[eight jobs](results/m2-max-8.json) and [16 jobs](results/m2-max-16.json)
include the per-process samples, per-window timings and worker counters.

## What ran

[compare_jobs.py](compare_jobs.py) starts one Python process per job.
Each runs an actual `AgentSession` with manual turn handling and recording
disabled. Each stock job loads `livekit.plugins.silero.VAD.load()`.
The shared jobs use `KoetabaVAD.shared` with the same decision policy.
One extra process serves the same ONNX file over a private Unix socket.
It scores one silent window before accepting clients. The batch limit is
eight, with zero additional wait. The worker counters include this warmup.

- Jobs receive 10 ms frames of 16 kHz mono PCM in real time. The controller
  staggers job clocks across 32 ms and shifts speech within each track.
  It alternates which implementation runs first in each pair.
- Each job gets identical audio in both runs. The comparison rejects missing
  or reordered windows, different PCM hashes, different speaking flags,
  mismatched transition positions and incomplete session state changes.
  Probabilities can differ. See the [independent score check](README.md#compare-with-the-livekit-silero-plugin).
- CPU is the sum of user and system seconds across all jobs **plus the
  shared worker** during replay. It excludes startup, shutdown and the
  controller. Memory is sampled once with all processes still alive after
  replay. USS counts private resident pages. Summed RSS also counts shared
  pages once per process. Neither is a peak measurement.
- Latency runs from the scheduled arrival of the frame completing a 32 ms
  window to delivery of its inference event to the session. It includes
  scheduling delays and socket overhead. It excludes the time to collect
  the audio, turn detection, network transport, STT, LLM and TTS.

These short runs isolate the VAD path. They do not establish Linux
capacity, end-to-end conversational latency or accuracy on real calls.
[The room test](../livekit-go/LOOPBACK.md) separately dispatches two
concurrent jobs through a local LiveKit server.

## Reproduce

From the repository root, [build both wheels](README.md#build-the-wheels)
and prepare the synthetic fixture with ffmpeg and Kyoko or espeak-ng.
Use a fresh Python 3.13 environment on Linux or macOS.

```sh
./scripts/ci speech
venv="$PWD/target/agents-compare"
uv venv --python 3.13 "$venv"
uv pip install --python "$venv/bin/python" "$dist"/koetaba-*.whl \
  "$dist"/koetaba_livekit_agents-*.whl livekit-agents==1.9.7 \
  livekit-plugins-silero==1.9.7 onnxruntime==1.32.0
"$venv/bin/python" -I examples/livekit-agents/compare_jobs.py \
  --jobs 8 --pairs 4 --loops 3 > target/jobs8.json
jq '.pairs[] | {order, cpu_saved_pct, uss_saved_pct, rss_saved_pct,
  p99_delta_ms, windows: .shared.windows, batches: .shared.worker.batches}' target/jobs8.json
```

Repeat with your job count. Try `--wait-us` only after measuring zero
wait. Positive p99 deltas mean a slower tail. Process arrays list the worker first when present.
The input fixture should contain a single complete utterance.
