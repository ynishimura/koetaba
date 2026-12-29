# Inspect saved capacity trials

Run from the repository root with Python 3.13. The report uses the standard
library and reads [initial](results/soak/initial) and [latest](results/soak)
recordings by default. To select trials, pass one or more JSONL files or
directories. Directories include only their immediate JSONL files.

```sh
uv run --no-project --python 3.13 python benchmarks/pipecat/soak_report.py
uv run --no-project --python 3.13 python benchmarks/pipecat/soak_report.py --json
uv run --no-project --python 3.13 python benchmarks/pipecat/soak_report.py \
  benchmarks/pipecat/results/soak/{initial/128,128}.jsonl
```

A successful exit means the report could be read. Use
[quality](../../QUALITY.md) to score the current implementation. Check
`source_matches` before using a recording as evidence for the checkout.

To compare peak sampled server RSS and CPU time at one load, use
`--pair stock/128.jsonl koetaba/128.jsonl` with or without `--json`.
Both recordings need a complete workload, matching VAD state digests,
source and input/output audio hashes, and identical replay settings.
The engine, Koetaba batch wait and start time can differ. Older trials
without fixture hashes remain readable as single trials. Check the p99
budget separately for each engine before inferring capacity.

- **Complete** trials include overall p99. Check the worst minute as well.
  A single minute above 20 ms fails the budget even with a low overall p99.
- **Join** measures the first reply after each replacement from the original
  scheduled frame time. The p99 of that subset must also stay within 20 ms.
  Check the separate send and after-send percentiles for the same subset
  and the number of first replies over 20 ms.
- **Overload** records the outstanding replies at a checkpoint. The interval
  summary ends before that checkpoint. **Incomplete** means no terminal
  event was recorded. Neither status supplies a full-run percentile.
- **Send** measures lag before the client starts sending. Check sender
  scheduling and reconnections. **After** includes both endpoints and
  transport. Trace receive scheduling, transport and server processing
  separately. Both counts include the overlapping intervals reported as
  **both**. The percentiles can come from different frames.
- **Late** counts observed replies over 20 ms. Compare the zero-based process
  arrays with the separate outstanding arrays. Both server and client arrays
  count the same slots. Older trials use slot number modulo process count.
  With `routing=rotate`, each repetition of the joint turnover and process
  cycle shifts that assignment one place. Check the slot counts per process
  before interpreting an imbalance. Unknown means evidence is absent.

For example, the [128-call recheck](results/soak/19be890/128.jsonl) had 283,947 to
288,280 late replies per server over 39 recorded minutes. At the next
checkpoint server 7 accounted for 2,718 of 3,069 outstanding replies.
Check for transient stalls around the checkpoint. To isolate a code change,
alternate revisions on a quiet host with the same fixture, CPU assignments,
workers, calls and turnover. Compare completed work and state digests
before interpreting latency differences. See [capacity notes](CAPACITY.md).

## Compare call limits

Run both engines with the same worker count and Linux replay settings.
Use a fresh directory per trial and vary `CALLS` in multiples of `WORKERS`.
Start with coarse steps, then test every step around the transition.
Include failures and repeats in the same comparison. For example, with
one directory per engine containing only the JSONL files for that sweep,
run the following from the repository root.

```sh
uv run --no-project --python 3.13 python benchmarks/pipecat/limits.py \
  benchmarks/pipecat/.audio/stock benchmarks/pipecat/.audio/koetaba
```

Check `source_matches`, `settings.seconds` and the CPU masks. A recorded
overload counts as a failure. A truncated run has no verdict. The script
requires matching audio and source hashes and checks the VAD state digest
when completed trials share a call count. It reports a ratio only if each
engine passes at one load and first fails exactly one worker group above it.
Conflicts at the same load or a lower failure leave the ratio undefined.
The result describes the observed grid at this duration and worker layout.
Repeat the boundary trials for an hour before citing an hourly limit.
