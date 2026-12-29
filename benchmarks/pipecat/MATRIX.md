# CPU time with the optional matrix model

These local measurements compare the original Silero v6.2.3 model with
its [FP32 matrix conversion](../../docs/models.md#optional-matrix-model).
Both ran under Koetaba on a shared Apple M2 Max with ONNX Runtime 1.32.0.
The converted file had SHA-256
`cf42aad2cd968fd7f621429ecfb18a87a0dd943c3b1616cb8100685368b11ef0`.

## Paired process CPU times

Values are milliseconds from Python's `time.process_time_ns()` after
warm-up. Read each pair of columns together. The three workloads used
separate runs. For each pair compute `100 * (1 - matrix / original)`, then
take the median of the eight percentages for that workload.

| Pair | Direct original | Direct matrix | Pipecat 0 ms original | Pipecat 0 ms matrix | Pipecat 1 ms original | Pipecat 1 ms matrix |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 83.465 | 54.386 | 336.656 | 350.918 | 214.648 | 219.199 |
| 2 | 70.383 | 63.054 | 379.612 | 332.058 | 192.291 | 162.657 |
| 3 | 78.126 | 46.800 | 316.527 | 285.865 | 173.934 | 152.123 |
| 4 | 77.243 | 54.221 | 368.949 | 363.092 | 170.272 | 152.338 |
| 5 | 80.375 | 38.697 | 360.013 | 312.659 | 202.337 | 151.374 |
| 6 | 76.960 | 52.936 | 374.556 | 295.314 | 176.594 | 143.450 |
| 7 | 66.888 | 48.486 | 305.148 | 271.778 | 181.065 | 138.718 |
| 8 | 58.779 | 40.049 | 300.041 | 255.392 | 179.812 | 168.264 |

## How to compare

Keep two warmed pools, one per model. Use fresh stream state and the same
audio for each run. Vary the order so one model does not always run first.
Exclude pool construction, call setup and teardown from the timed section.

- For direct scoring, use eight streams and `max_wait_us=1000`. Submit
  one 32 ms window per stream with `asyncio.gather`. Warm up for eight
  rounds, then time 64 rounds (512 windows). Alternate the model order.
- For Pipecat, use eight [calls](measure.py) with direct VAD dispatch and
  turn tracking off. Run `Call.handle` concurrently on one 20 ms media
  packet per call. Warm up for 40 rounds, then time 160 rounds (800 scored
  windows). Repeat with `max_wait_us=0` and `1000`. The original experiment
  also rotated two volume-tracker variants through the test order. The
  table keeps only the pair using the standard volume tracker.
- Check completed windows, scores and Pipecat speech states before comparing
  times. Each pair here produced identical scores and speech states where
  applicable. The first Pipecat pair used more CPU with the matrix model at
  both waits. Test on your own CPU and audio before switching.

These short, unpaced measurements exclude sockets and give no latency
distribution. Use a [paced replay](README.md) for service measurements.
