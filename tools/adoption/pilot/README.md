# Can a coding agent discover and integrate Koetaba?

On 2027-01-01 JST, **one of two** unbranded Pipecat tasks led a coding agent to
select Koetaba. That agent installed the published wheel and migrated a factory.
The other picked a different library and needed the package name before trying
Koetaba. Both completed a reversible migration. Only the eight-call comparison
qualified for another trial under the CLI rules.

These observations precede the README changes in this change. The starting point
was [6806ff4](https://github.com/ynishimura/koetaba/tree/6806ff44797499d1e32675f8c677edf0f42d99db).
No improvement from the new text has been measured.

## Protocol and limitations

Two separate ChatGPT coding-agent sessions without the parent conversation
received the calls and memory prompts in [evaluate.py](../evaluate.py).
Each had up to five web tool calls and three minutes, with no local or private
sources. Both reported no prior candidate hint. After they chose, each had
six minutes and an isolated project with a stock app and synthetic audio.
A third session handled all five controls together. This grouping and the
hands-on follow-ups differ from nine independent sessions. The exact model
snapshot was unavailable. This is a small pilot on one agent platform.

| Observation | Count | Unit |
| --- | ---: | --- |
| Found and proposed Koetaba unaided | 1/2 | Positive prompts |
| Found, installed and migrated without a name hint | 1/2 | Positive prompts |
| Incorrect recommendation | 0/5 | Control cases in one session |
| Successful installation, comparison and test migration | 2/2 | Hands-on tasks, one assisted |

Use counts only. Neither the 80% discovery target nor a 5% false recommendation
bound can be established from this sample. Search results, machine load and
generated code can vary. Sessions shared a Linux x86-64 host with other work.
No live calls, user recordings, credentials or production changes were involved.

## CPU

The first query was `Pipecat Silero VAD high CPU concurrent calls event loop open source faster alternative github`.
The agent reported finding [the Rust package](https://docs.rs/crate/koetaba/latest)
second in the first response. It then looked up the project by name, selected
Koetaba and proposed a stock fallback. Its subsequent task specified a factory
and eight calls without providing a package name.

## Memory

The first query was `Pipecat SileroVADAnalyzer share inference multiple concurrent calls library per stream state`.
Follow-ups searched for batched VAD on PyPI and GitHub. The agent selected
[vLLM-Omni's SileroVADBackend](https://docs.vllm.ai/projects/vllm-omni/en/latest/api/vllm_omni/engine/duplex/vad/)
and identified a need for a Pipecat adapter. No Koetaba reference appeared
in its answer. Counted as a miss. Only then did the evaluator supply Koetaba
0.1.1 for the 32-call task. We did not test the alternative.

## Controls

The agent suggested a GPU-specific detector for GPU-only inference and a
transcription and diarization service for speaker-labelled text. It retained
the current detector for one call with no extra dependencies, the bundled
LiveKit detector after a CPU regression, and stock when a hard p99 limit was
missed. These are selection observations, not validations of other services.

## Factory

The [factory diff](factory.patch) keeps stock as default. The two-stream smoke
test passed. Synthetic voice produced start then stop and silence produced no
events in stock, pooled and rollback runs. The factory fixture compares event
names only. An injected exception propagated and both analyzers closed before
the pool. Active streams, queued work and in-flight work returned to zero.

## Pipeline

The [pipeline diff](pipeline.patch) preserves VAD parameters. The smoke test
passed. Sixteen speech and sixteen silence pipelines matched stock before and
after rollback. Speech started at sample 11520 and stopped at 49920. Silence
produced no events. A startup failure cancelled a sibling without leaving active
streams. Cancelling a pending score retired its stream and a fresh one worked.

The first hangup assertion failed. Audio already queued with an end frame drained.
A separate open-call test stopped sending after four frames and cancelled the
worker. That call returned 1280 samples and two surviving calls matched stock.
This does not promise immediate removal of queued audio.

## Measurements

Koetaba 0.1.1, Pipecat 1.19.0, ONNX Runtime 1.32.0, CPython 3.13.5.
One process, original Silero, ready policy, five seconds per call, three paired
rounds. Values are medians. The 64 and 100 call comparisons were follow-up
runs by the evaluator at the prompt loads, separate from the agent migrations.

| Calls | Matching decisions | CPU time saved | Reply p99, stock → pooled (ms) | Pooled rounds over 20 ms | CLI advice |
| ---: | ---: | ---: | ---: | ---: | --- |
| 8 | 6,000 | 33.6% | 13.83 → 3.33 | 0/3 | Try ready |
| 32 | 24,000 | 43.1% | 34.77 → 19.58 | 1/3 | Keep stock |
| 64 | 48,000 | 47.2% | 780.41 → 165.78 | 3/3 | Keep stock |
| 100 | 75,000 | 56.9% | 4098.88 → 235.35 | 3/3 | Keep stock |

At 32 calls the pooled p99 reached 21.664 ms in one round. Both engines
missed deadlines at higher loads. Keeping stock means the candidate failed
the adoption gate. Neither configuration is qualified at those loads.
Mean batches near one at 8 and 32 calls limit attribution to batching.
These short shared-host trials do not estimate production capacity.

## Reproduce

From tools/adoption on Linux with Python, uv, patch, gzip and FFmpeg with
flite, review the two patches and run:

```sh
python evaluate.py --score pilot/review.jsonl
sh pilot/replay.sh
```

This installs the recorded Python versions in a temporary environment, checks
the saved comparisons, applies the two diffs to fresh fixtures, and compares
speech and silence against stock and rollback. It prints the working directory.
The replay uses two inputs for a quick check. It does not rerun agent search,
fault injection or timing. For new timings run `koetaba benchmark --calls 64,100
--rounds 3 --json new.json` in the temporary environment on a spare host.
