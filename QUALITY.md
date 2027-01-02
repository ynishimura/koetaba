# Koetaba development loop

For everyday changes, run `./scripts/quality --functional`. It runs
local CI with Pipecat, lint, packaging and both dependency audits. It
returns nonzero on failure. It skips the two capacity recordings, leaves
`score` null and lists both skipped checks in JSON. These reports go to
`target/quality/functional/` separately from scored results.

Run `./scripts/quality` from the checkout. The command runs every check even
when one fails. It returns a nonzero exit status below 100. Use
`./scripts/quality --json` for machines. The same report, including the
failed checks, is kept in `target/quality/<unix-time>.json`. A passing
score describes these checks on this revision. Unknown bugs can remain.
All checks run side by side and ignore the results that `mise run` keeps.
The report includes wall time in `duration_s` for each check and the whole
run. Parallel check durations overlap. If source files, lockfiles or
scripts differ between the start and end of a check, the report keeps
individual results and sets the overall score to zero. Finish the edit
and re-run the check.

| Points | Evidence |
| ---: | --- |
| 35 | `mise run --force rust ::: unit ::: pipecat` passes, including Rust, real pipelines, cancellation, state and reset parity, varied speech and random calls |
| 5 | Ruff, ShellCheck, actionlint and zizmor pass |
| 10 | Locked source build, MIT metadata, offline wheel install, Rust and Go real-model tests, LiveKit frames, shared agent processes and Prometheus/OpenTelemetry metrics |
| 10 | RustSec reports no known vulnerabilities in either Cargo.lock |
| 10 | OSV reports no known vulnerabilities in the Pipecat, LiveKit RTC, Agents, metrics, Go and site dependencies |
| 15 | 128 calls with replacements for at least one continuous hour |
| 15 | 256 calls under the same conditions |

[mise](https://mise.jdx.dev) supplies the versions of cargo-audit,
OSV-Scanner and the linters pinned in [mise.toml](mise.toml). The audits
require network access to advisory data. The Rust audit
keeps its own cache in `target/quality/rustsec` so a slow registry lookup
does not block local Cargo builds. OSV receives
dependency names and versions. An unavailable database, a missing tool
or a missing recording earns no points for the affected check.

`./scripts/package` copies only [reviewed package inputs](scripts/package-inputs)
into a temporary tree. Add new library files to that list when needed.
It builds the wheel from the source archive and remaps local Rust paths.
A package-scoped Cargo clean forces both local crates to rebuild even when
the extracted timestamps match an earlier archive.
The [archive checker](benchmarks/pipecat/check_dist.py) requires exactly
the expected files in both archives. It checks sources against the checkout,
accounts for maturin's manifest rewrites, checks package versions, licenses
and platform tags, and scans the wheel for build home paths. To inspect
an existing wheel and source archive together, run
`uv run --no-project --python 3.13 python benchmarks/pipecat/check_dist.py target/dist`
from the same revision. Keep this directory free of other files.
Both source packages include the test code. To run it in an
unpacked archive, set `ORT_LIBRARY` and `SILERO_MODEL` and use
`cargo test --locked -p koetaba --test stream_parity -- --ignored`.
The package check installs
that wheel in an isolated environment offline. No Python audio dependencies
are installed for the raw stream test. It passes the same local model and
shared library to the Rust example and both Python completion modes and
compares probabilities to within 1e-6.
The wheel's Python implementations and type stubs must match the source
tree. A separate empty environment installs the wheel with its own
`pipecat` extra, constrained by the benchmark lockfile. This may need
network access for dependencies on first use. With the source import
path removed, the check compares Silero scores and state transitions,
replays the [migration example](examples/pipecat/README.md) and tests
cancellation, hangup and replacement against the installed wheel.

The same wheel is then loaded alongside the locked LiveKit RTC SDK in
a separate environment. The example uses synthetic frames without room
credentials. Its environment may require an initial dependency download.
The Agents check installs the base and plugin wheels in a clean, locked
environment with editable installation disabled. It tests VAD events,
worker shutdown and two agent processes sharing one model over a local
Unix socket on macOS or Linux.

The metrics check installs the wheel's `prometheus` and `opentelemetry`
extras in an isolated environment constrained by `examples/observability/uv.lock`.
It supplies the SDK separately, scores synthetic silence, checks both real
exporters from outside the owning event loop, and verifies shutdown state.
It also runs the sampler's unit tests with both SDKs present. The metrics
check does not establish latency or instrumentation overhead under load.
See the [paired microbenchmark](examples/observability/README.md) for the
cost of collecting and recording metrics. Run `./scripts/check-native` for
the Go exporter and native model tests. Run `./scripts/check-go-sdk` with
a built archive for the race suites.

The [Go SDK](bindings/go/README.md) is a separate Cargo workspace. The gate
checks both Cargo lockfiles, builds an SDK archive, verifies its checksum
and compiles its consumer with Go 1.24.13 and the module proxy disabled.
It compares the three scores with the Rust example within 0.000001.
The race detector is a separate developer check. Use
`go test -race -count=1 ./...` in `bindings/go` and `integrations/livekit-go`
with `KOETABA_LIBRARY`, `ORT_LIBRARY` and `SILERO_MODEL` exported.
For a prebuilt archive use [the consumer check](bindings/go/README.md#check-an-archive-on-a-second-machine)
with just the runtime and model paths. This runs both race suites on the
extracted SDK, independently of the build toolchain.

The [local room check](examples/livekit-go/LOOPBACK.md) is separate.
It needs a LiveKit server executable, Go 1.27.5 for the subscriber and
libopus. It tests WebRTC track handling in Go and Python. The OSV check
scans the public dependencies in the subscriber's Go module even when
the local server is unavailable.
The [LiveKit integration checklist](integrations/livekit-go/ADOPTION.md)
records support boundaries and outstanding verification.

## Platform checks

The table describes the scope of the functional checks. Rows marked
“Actions” run on GitHub-hosted machines for every pull request and
release. The others ran on local machines. The ABI tag alone does not
establish interpreter or adapter compatibility.

| Target | Base wheel, standard CPython | Pipecat 1.19.0 and LiveKit RTC |
| --- | --- | --- |
| macOS arm64 | 3.11, 3.12, 3.13, 3.14, 3.15 | 3.13, RTC 1.4.0 |
| Linux aarch64 in a local VM | 3.13, 3.14, 3.15 | 3.13, RTC 1.2.1 |
| Linux x86_64 under Rosetta in a local VM | 3.13, 3.14, 3.15 | 3.13, RTC 1.2.1 |
| Linux x86_64 in a VM on an Intel CPU | 3.13 | Base wheel only |
| Linux x86_64 on Actions | 3.11, 3.13, 3.14 | 3.11, 3.13, 3.14, Pipecat only |
| Linux ARM64 on Actions | 3.13 | 3.13, Pipecat only |
| Windows x86_64 on Actions | 3.13 | 3.13, Pipecat only |
| Windows ARM64 on Actions | 3.13 | 3.13, Pipecat only |

Each Actions check installs a wheel built on the same system in a new
environment. It compares scores and speech states with stock Pipecat, then
runs the migration and documentation examples. The Python 3.11 check
uses Pipecat 1.13.0. The Rust unit tests also run on Windows x86_64 and
Linux ARM64. After each release, [another workflow](.github/workflows/install.yml)
installs the published package on these systems and on macOS ARM64. On Windows
ARM64 it installs Koetaba without Pipecat. The published crate is checked on
Linux x86_64, and the Go SDK on Linux and macOS.

The Intel Linux check used Debian trixie, the manylinux 2.28 wheel and
the Linux amd64 Go SDK. Both Python delivery paths matched the same three
Go scores within 0.000001. The same artifacts also ran inference on
AlmaLinux 8 with glibc 2.28 under Rosetta. Build the Go application and
its cgo dependencies for the target glibc as well.

On macOS arm64 the installed wheel also passed the migration, model parity
and documentation examples with CPython 3.11 and Pipecat 1.13.0, 3.12 and
1.16.0, and 3.14 and 1.19.0. These checks use generated speech.

Use an empty output directory. Install the requested interpreters first.
The checker runs offline after the build. It installs the same platform
wheel in each isolated Python environment, checks the CLI and compares
two independent streams to the Rust example. The runtime and model come
from the pinned 3.13 environment. The target environments need neither
Pipecat nor the Python ONNX Runtime package.

```sh
./scripts/package target/matrix
benchmarks/pipecat/.venv/bin/python benchmarks/pipecat/check_wheel.py \
  target/matrix/*.whl 3.13 3.14 3.15
```

On a non-Windows host with the Rust MSVC target installed, use the checks
below. They do not link or load a Python extension on Windows.

```sh
PYO3_CROSS_PYTHON_VERSION=3.13 cargo clippy --locked --workspace --all-targets \
  --target x86_64-pc-windows-msvc -- -D warnings
cargo build --locked --release --target x86_64-pc-windows-msvc -p koetaba
```

To check a wheel on your own Windows machine, build it there and use the
locked benchmark environment. Run `benchmarks\pipecat\.venv\Scripts\python.exe
benchmarks\pipecat\check_wheel.py PATH_TO_WHEEL 3.13` from the checkout.
The checker looks under `Lib\site-packages` for the model and
`onnxruntime.dll`. The Windows worker uses callback delivery.

## Compatibility with the last release

`mise run compat` compares this checkout with the published version that
`baseline` in [scripts/check-compat](scripts/check-compat) names. Pull requests
run it on Linux. It needs the network and the release tags, and it fails
when it cannot get that version.

| Part | What it checks |
| --- | --- |
| Rust | [cargo-semver-checks](https://github.com/obi1kenobi/cargo-semver-checks) against crates.io. Then the released examples, readme and stream tests build and run in another crate. |
| Python | Public names, signatures, defaults and base classes against the wheel on PyPI. Then the released Pipecat migration, documentation examples and random hangups, cancellations and overload run with the new wheel. |
| Upgrade | [New calls move](docs/guide.md#upgrade-and-roll-back) from the released wheel to the new one, back and forward again while other calls are talking, with a local pool and with a shared worker. |
| Command line | Exit status and output of `python -m koetaba` with valid, missing and unknown options |
| Go, experimental | The released example, SDK tests and LiveKit adapter with the new SDK. The Go workflow runs `scripts/check-compat go`. |

The checks also break a copy on purpose and fail unless they notice it.
Additions pass. They cannot see a change of behavior that no released example
or test covers.

## Reproduce the Linux evidence

### From a local Docker host

Use a separate Linux VM with ten vCPUs. On the macOS test host we use
Colima without host mounts or changes to the default Docker context.
Create a synthetic speech fixture and choose a new local output directory.

```sh
colima start koetaba-load --cpu 10 --memory 10 --disk 22 --vm-type vz --mount none --activate=false
export DOCKER_HOST="unix://$HOME/.config/colima/koetaba-load/docker.sock"
./benchmarks/pipecat/prepare.sh
export WORKERS=4 SERVER_LOOP=uvloop CLIENT_LOOP=uvloop SERVER_AFFINITY=shared
export VAD_DISPATCH=direct TURN_TRACKING=off MAX_WAIT_US=3000
export VAD_ENGINE=koetaba DURATION=3600
unset CALLS
out=benchmarks/pipecat/.audio/trial-01
./scripts/linux-soak "$out"
./scripts/quality --runs "$out"
```

The environment above matches the [four-worker results](benchmarks/pipecat/CAPACITY.md#four-workers-at-128-and-256-calls).
The runner reads the committed tree at HEAD and records its SHA. It copies
no home directory or credentials. It fetches dependencies, disconnects the
container from the Docker bridge, copies just the two prepared raw audio
files and runs local CI and replay. Inspect `ci.log`, `soak.log` and the
JSONL files in the output directory. The runner removes its containers on
exit. Stop the dedicated VM when finished. A unique container name prevents
two copies of the runner from starting together on the same engine.

A machine with fewer vCPUs cannot produce this evidence. Measure its own
limit with the [dedicated machine procedure](benchmarks/pipecat/DEDICATED.md).

Use `CALLS=32 WORKERS=4 ./scripts/linux-soak` for a lower-load control.
Omit `CALLS` for both scoring targets or specify one count for a focused
rerun. Use `DURATION=10` for a short smoke test. A smoke run cannot pass the
one-hour score checks. Keep the machine free of other heavy jobs during
measurements.

For a controlled comparison, set `SERVER_LOOP=uvloop` or
`VAD_DISPATCH=direct` on either soak runner. Defaults are `asyncio` and
`queued`. Direct dispatch uses Pipecat's
`VADProcessor(enable_direct_mode=True)` with the same pipeline, serializer
and after-analysis completion signal. Confirm matching window counts and
state hashes for the same fixture, duration and turnover. The start record
identifies both settings. Compare late frames and CPU before choosing one.

Set `CLIENT_LOOP=uvloop` to change the traffic generators independently
of the servers. The default is `asyncio`. Both clients recheck the planned
send time after sleeping. Keep the same client loop for both engines.
`MAX_WAIT_US` sets Koetaba's batch wait in the replay (default 1000).
The stock control ignores it. A longer wait can reduce CPU but also
adds delay before inference. Check the reply distribution at each load.

Use `TURN_TRACKING=off` for VAD-only services that do not consume turn
metrics or traces. This sets `PipelineWorker(enable_turn_tracking=False)`
for both engines. Audio, VAD and the response path are unchanged.
The default is `on`. Match this setting across comparisons.

`SERVER_AFFINITY=pinned` gives each server a disjoint subset of the
server vCPUs. With eight workers this is one vCPU per worker, including
its inference thread. The default `shared` lets the kernel schedule every
worker on any server vCPU. Both modes reserve the last two for clients.
The parent checks every mask before warmup and records `server_masks`.

Use `VAD_ENGINE=stock` for the Pipecat control. Each call gets its own
Silero analyzer and ONNX session, constructed off the event loop.
`VAD_ENGINE=native` measures the [native backend](docs/models.md#native-backend).
Set `MAX_WAIT_US=0` with it, because a pool with a wait scores in batches on
its worker thread. Use separate output directories for each engine. Only
`koetaba` (the default) is eligible for quality points. The replay samples the sum of all server
processes' RSS once per second, excluding the traffic generators. This
counts shared pages in each process and can miss sub-second peaks.
Compare `peak_sampled_rss_bytes` only after matching the source, fixture,
worker layout, call load, duration, turnover, completed work and state hash.
For a capacity comparison, bracket the pass/fail boundary for each
engine on the same CPUs. See [the boundary check](benchmarks/pipecat/SOAK_REPORT.md#compare-call-limits).
A short control cannot establish hourly capacity.

Check progress from another terminal using the same `DOCKER_HOST`.
This reads the completed intervals without running any tests, installing
packages or changing the quality score. The current minute appears only
after its responses have arrived. Completion alone does not imply a pass.

```sh
./scripts/quality --progress
./scripts/quality --progress --json
./scripts/quality --progress --runs benchmarks/pipecat/results/soak
```

### Inside an existing Linux VM

Use an isolated Linux VM with 10 vCPUs, a release build and the local
[fixture](benchmarks/pipecat/README.md). Run `./scripts/soak` in the checkout. It rebuilds the Python
extension before replaying calls. Budget at least two hours. The default
destination is `benchmarks/pipecat/.audio/soak`. Choose a fresh directory
for each run. An explicit directory argument to `scripts/soak` is relative
to `benchmarks/pipecat` unless absolute.

```sh
./scripts/soak .audio/trial-01
./scripts/quality --runs benchmarks/pipecat/.audio/trial-01
```

The last two vCPUs drive traffic. Eight workers share the remaining vCPUs.
Set `WORKERS` to test another worker count that divides both call counts.
Each slot changes connections every 60 seconds with a staggered start.
A replacement creates a new socket, pipeline, analyzer and independent
Silero state. Its deadline stays on the original timeline. For four
workers and two senders, rotate the round-robin assignment after every
60 slots. Slots 0, 60, 120 and 180 now reconnect on different workers
even though the reconnect second is identical. Record sender
lag, scheduled-to-reply p99, p99.9, late frames, first-frame latency after
a replacement, server CPU, and the sum of worker resident sizes. RSS can
count shared pages more than once. A five-second backlog at a checkpoint
aborts the trial. Preserve the incomplete log when this happens.

Only use recordings matching the current implementation fingerprint. Each
target needs correct connection, frame and window counts, disjoint CPU
sets, all minute records and scheduled-to-reply p99 at or below 20 ms
both overall and in every minute. The p99 across the first replies of
all replacements in the run must also be present and at most 20 ms.
Time starts at the original frame deadline, including any accumulated
delay from closing, connecting or waiting for the new pipeline to start.
The first 20 ms packet by itself does not fill a 32 ms Silero window.
A 20 ms p99 still allows late frames.

For a run with replacements, `join_p99_sample` follows one session at the
first-reply p99 rank. The previous reply, socket close, connection, ready,
send and reply are client timestamps in microseconds relative to the new
frame's original deadline. Negative values indicate time left before it.
The separate server setup duration includes constructing the analyzer
and starting the pipeline. It can overlap the client handshake. Do not
add this duration to the offsets or sum separate phase percentiles.
Check p99.9 and the worst second before deciding what to deploy.

In the JSON report, each completed load check includes the overall p99,
the first-frame p99 after replacement, and the worst minute (one-based).
`sender_over_budget` and `after_send_over_budget` count minutes when
the corresponding p99 exceeded 20 ms. The counts can overlap. The second
measurement includes transport and client scheduling as well as server
work. Do not add these percentiles or attribute them to inference alone.
An overload records the number of outstanding replies at the checkpoint
and preserves diagnostics for earlier intervals. It has no full-run p99.

## Iterate

1. Start with the failed entries in the latest report. Reproduce one
   actionable failure and add a regression test before fixing it.
2. Apply a focused change. Re-run the affected check and local CI.
   Compare state sequences and completed work before accepting faster runs.
3. Re-run capacity trials after a runtime or measurement change. Review
   the raw JSONL before updating `benchmarks/pipecat/results/soak`.
4. Re-run quality. Keep open advisories visible until a verified fix exists.
   Never lower thresholds, hide failing records or suppress an advisory
   just to raise the score. Stop the loop at 100 on the same revision.

Keep credentials, captured media and model binaries out of Git. GitHub
Actions repeats the functional checks on pull requests. The one-hour trials
run only on a dedicated local VM.
