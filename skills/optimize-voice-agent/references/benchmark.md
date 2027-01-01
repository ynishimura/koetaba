# Read the evidence

Use the CLI report, including all failed rounds. Retain raw JSON locally.
Do not use a smoke test, missing metric or a single best trial as evidence.
Compare the same model, input, process count, CPU allocation and completed work.

For Pipecat require at least three rounds, matching replies, windows and decisions,
reply p99 within both 20 ms and the service budget, and at least 5% CPU time saved
in every round. Respect the CLI's keep decision even when averages improve.
Check peak memory independently and reject regressions beyond budget.
For LiveKit compare session events and process-tree PSS, then verify real rooms.
A replay cannot prove production capacity.

Return a row per load with measured values, the limiting round, and one of
keep, trial or inconclusive. Keep the existing implementation on inconclusive
evidence. Show the rollback command or factory change specific to the project.
