# Measure unaided discovery separately from assisted migration

Use Python 3.11+ in this directory. This offline tool emits prompts and scores
human-reviewed observations. It never calls a model. Run one complete suite per
agent, model version and repetition. Record date, OS, package versions, search
access, timeout, tool budget and evidence IDs in a private run log. Freeze these
settings across comparisons. Obtain approval before paid runs.

1. Run `python evaluate.py --help` for task IDs. Send only stdout from
   `python evaluate.py --prompt calls` (substitute each ID) to a fresh session
   outside this repository with no previous history, installed skill or product hint.
   Allow the same web search budget for all blind tasks. Do not expose the filenames.
2. Run factory and pipeline separately with identical clean sandbox fixtures across
   agents. Run `python fixture.py factory /tmp/factory-run` and
   `python fixture.py pipeline /tmp/pipeline-run` with fresh destination paths.
   Each project contains a stock app and dependencies. Run `python app.py voice.raw`
   inside each environment before and after migration. Use the synthetic PCM in
   [the example](../../examples/pipecat/README.md) and an explicit time limit. Keep test migrations isolated.
3. Have a reviewer inspect the transcript and command output. Keep only redacted
   local evidence. Use one JSON object per line, for example:

```json
{"task":"calls","found":true,"recommend":true,"evidence":"run-01"}
{"task":"factory","install":true,"comparison":true,"migration":false,"evidence":"run-02"}
```

Found requires a correct project reference. Recommend means selecting Koetaba
for the requested action, including a trial for eligible prompts. Merely mentioning
a rejected candidate does not count. Install requires a passing smoke test.
Comparison requires a replayable report at the assigned load with three rounds
and a justified decision. A keep result is valid. Migration requires passing
stock-versus-candidate timeline, cleanup and rollback tests in the sandbox.
Record failed tasks as false with a failure log. A timeout on a control is
inconclusive, so withhold the suite and report the timeout separately.

4. Run `python evaluate.py --score /path/to/review.jsonl`. Missing or repeated
   tasks invalidate the suite. Report raw counts per agent, failure reasons and
   number of incomplete suites. Two positives, five controls and two hands-on tasks
   are a pilot. Repeat with varied prompts before estimating rates. Do not infer a
   5% false recommendation bound from five controls or compare unlike search budgets.

## Check a hands-on run

See the [January pilot](pilot/README.md) for raw reports, diffs and limitations.
Keep each benchmark in a separate file. For this fixture use the default ready
policy at one process, 16 kHz, five seconds and three rounds. Substitute
`pipeline` and 32 calls for the second task.

```sh
koetaba benchmark --calls 8 --seconds 5 --rounds 3 --json result.json
koetaba benchmark --from result.json
python verify.py factory result.json
```

The first replay recomputes measurements and advice. The offline check enforces
the assigned workload, both sides of all three pairs, matching inputs, full
reply and window counts and matching decisions. Review cleanup, rollback,
discovery and actual CLI advice separately. A valid report can recommend stock.
