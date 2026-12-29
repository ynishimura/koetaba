# How much CPU does Pipecat spend on voice activity detection?

See [the shared worker comparison](COMPARISON.md) for the Rust results.

Use this baseline before changing the inference path. One server process
handles many simultaneous WebSocket calls on the loopback interface. A
separate Python process plays the caller and checks the replies. This
measures the media path of a local phone bot. It excludes external telephony,
speech recognition, language models and speech synthesis.

## Reproduce

From this directory, use uv, Python 3.13 and ffmpeg. To generate speech
offline, install `espeak-ng` on Linux. On macOS the default remains
`say` with the Kyoko voice. Or use a short local speech clip you have
permission to use by running `./prepare.sh ./speech.wav` instead of the
bare `./prepare.sh` below. Paths are relative to the calling directory.

From the repository root, `./scripts/ci --pipecat` prepares missing
audio before compiling. It reuses both tracks in the ignored
`benchmarks/pipecat/.audio/` directory if present, so a checkout with
prepared tracks needs neither a synthesizer nor ffmpeg. To replace the
tracks, rerun `./benchmarks/pipecat/prepare.sh` explicitly. Keep both
audio hashes fixed for comparisons. Different synthesizers and voices
produce different inputs.

The [pinned Pillow fix](../../SECURITY.md#checks-before-sharing-a-build)
builds from source. Install a C compiler and JPEG and zlib development
headers first (on macOS, Xcode Command Line Tools and Homebrew jpeg-turbo).
The Linux soak runner installs the headers in its own container.

```sh
uv sync --frozen
./prepare.sh
uv run --frozen python measure.py --calls 1 8 32 64 --frames 240 --pairs 4 --out .audio/baseline.jsonl
uv run --frozen python measure.py --calls 32 --frames 800 --pairs 2 --out .audio/long.jsonl
uv run --frozen python report.py .audio/baseline.jsonl
uv run --frozen python report.py .audio/long.jsonl --json
```

Use a fresh output path for each run. The raw JSON Lines files have one
record per trial. The report rejects unpaired or duplicate observations.
Run `uv run --no-project --python 3.13 python report.py results/m2-max.jsonl`
to inspect the saved sample without installing Pipecat.

## What runs in a call

1. A client sends one 160-byte, 8 kHz, mono μ-law packet as a Twilio media
   message every 20 ms. Calls have staggered deadlines and different offsets
   in the same speech and silence cycle. The sender never waits for a reply
   to pace the next packet.
2. A per-call TwilioFrameSerializer decodes and resamples to 16 kHz.
   Each call has its own PipelineWorker. The active stage is a Pipecat
   VADProcessor with a SileroVADAnalyzer, or a pass-through processor for the
   control. Each analyzer has its own model session and executor thread.
3. The server waits for each frame's processing to finish before encoding
   the next chunk of a fixed 24 kHz response back to 8 kHz μ-law. In
   Pipecat the VAD processor forwards audio *before* analyzing it, so the
   return of process_frame marks completion here. This serializes work
   within a call. Calls run concurrently.
4. Wait for all replies from 40 warmup packets per call. Reset counters,
   start the server clock, replay the measured packets and drain all replies
   before stopping. Connection setup, model initialization, warmup, shutdown
   and client CPU are excluded. Reverse call-count and on/off order on
   alternate repetitions. Compare medians of trial ratios.

## Reading the report

- **CPU/core** is server process CPU time divided by elapsed time. 100%
  uses one logical CPU on average. This can exceed 100%.
- **VAD** is the sum of thread CPU time spent in `_run_analyzer` across
  calls divided by VAD-on server process CPU time. It covers windowing,
  scoring, volume tracking and the state machine.
- **Score** uses the same denominator and measures `voice_confidence`,
  including conversion, model invocation and reset logic. It is part of
  VAD. Both counters use the clock of the executing thread. Queue waits,
  dispatch, work on other threads and speech events can contribute to
  process CPU outside those timers.
- **On-off** is (on CPU − off CPU) / on CPU for each matched replay.
  This includes the executor, event loop and speech events. Background
  load, CPU frequency and instrumentation can affect it. It is a control
  comparison, not a prediction of batching savings.
- **Pipeline p99** spans queueing a decoded input through processor return.
  **RTT p99** spans scheduled send through receipt of the corresponding
  response. This includes sender lag and server backlog. Both columns
  show medians of per-trial p99 values in milliseconds. A trial over 20 ms
  exceeds one packet interval at the tail. Check sender lag in the JSON
  report and keep overload cases visible even when all packets drain.

## Saved sample

Apple M2 Max, macOS 26.7.2, arm64, CPython 3.13.18, Pipecat 1.19.0,
ONNX Runtime 1.32.0, CPU provider. Dependencies are in `uv.lock`.
The input is one synthetic Japanese utterance, with 0.5 s of silence on
each side. The host was shared with other workloads. Treat these as
observations from one machine, with no CI timing thresholds.

| Calls | CPU/core | VAD share | Score share | On-off | Pipeline p99 | RTT p99 |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 8.9% | 33.5% | 26.1% | 54.0% | 3.14 ms | 6.33 ms |
| 8 | 48.1% | 36.8% | 27.3% | 49.4% | 2.86 ms | 6.27 ms |
| 32 | 77.3% | 41.9% | 28.8% | 57.6% | 3.09 ms | 4.63 ms |
| 64 | 147.6% | 50.1% | 34.4% | 61.1% | 29.34 ms | 70.27 ms |

[Four pairs per load](results/m2-max.jsonl) cover 4.8 seconds per trial.
At 64 calls, all four VAD-on trials had a round-trip p99 above 20 ms.
Use 32 calls as the first optimization target and 64 as a stress case.
No Koetaba inference code is active in these measurements.

[Two longer pairs at 32 calls](results/m2-max-32-long.jsonl) used 16 seconds
per trial. The median analyzer share was 41.55% and scoring was 28.89%.
The round-trip p99 was 107.67 ms and 32.00 ms on those two runs, respectively.
The stable CPU share does not establish a sustainable call count.
The first sweep overlapped some development tooling on this host. The
second run was separate. Neither run used a dedicated machine.

For a 10% reduction in server CPU at 32 calls, optimizing scoring alone
would require about 35% less CPU in that step, assuming the other costs
stay fixed. Measure dispatch and completion costs separately in the next
implementation. The on/off gap includes work required for correct behavior.

The bundled model used for this run has SHA-256
`1a153a22f4509e292a94e67d6f9b85e8deb25b4988682b7e174c65279d8788e3`.
The generated 8 kHz input contained 21,224 samples before silence and padding.
