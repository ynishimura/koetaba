# Koetaba

Keep Actions disabled on private copies. The public repository runs PR checks,
release workflows and short paired comparisons. Run one-hour capacity and endurance
trials on a dedicated host. See `RELEASING.md` and `benchmarks/pipecat/COMPARISON.md`.
Run `mise run check` locally before pushing. `mise.toml` defines the tasks and `scripts/ci`
holds their commands, which must also run offline and without mise for `scripts/linux-soak`.

For product-readiness work, use [PRODUCT_QUALITY_ROADMAP.md](PRODUCT_QUALITY_ROADMAP.md)
for priorities and the evidence needed for each milestone. The engineering
checks in `QUALITY.md` remain separate. Report only results you can verify.

| Change | Entry point | How to verify |
| --- | --- | --- |
| Ready batch selection | `fill_batch` in `src/worker.rs`, `src/adaptive.rs` | `cargo test --locked`. Its tests run the scheduler on a simulated clock |
| Native queue and ONNX state | `src/worker.rs`, `src/silero.rs` | `cargo test --locked`, then `mise run ci` |
| Native backend | `src/native.rs`, `src/onnx.rs` | `cargo test --locked` compares it with a double-precision reference, `mise run ci` with ONNX Runtime and stock Pipecat |
| Completion delivery | `bindings/python/src/inbox.rs`, `bindings/python/python/koetaba` | `mise run ci`, compare callback and reader under load |
| Python adapter | `bindings/python` | `mise run ci` |
| Go SDK and its archives | `bindings/go`, `scripts/package-go` | `scripts/package-go`, then `scripts/check-go-sdk`. `.github/workflows/go.yml` repeats both on Linux and macOS |
| Paired performance comparison | `benchmarks/pipecat/compare.py`, `releases.py` and `comparison.py` | See `benchmarks/pipecat/COMPARISON.md`. `gh workflow run performance.yml` compares with the last release and LiveKit detectors on hosted machines |
| Release checks and clean installs | `benchmarks/pipecat/check_dist.py`, `check_go_dist.py` and `published.py`, `scripts/check-published` | `mise run check`, then `scripts/check-published` for a published version. See `RELEASING.md` |
| GitHub settings | `scripts/github`, `.github/rulesets` | Change them in the script, not on the website, then run it again. Private repositories get only part of them |
| Checks and tools | `mise.toml`, `scripts/ci` | List every input in `sources`. A task without them always runs. Run `mise lock` after changing a version, then `mise run --force ci` |
| Published docs | `README.md`, `README.ja.md`, `docs`, `bindings/python/README.md` | `mise run ci` runs their Python examples and `mise run site` checks their links. Update both readmes together |
| Charts and diagrams | `benchmarks/pipecat/figures.py` | Run it, then `mise run check`. Never edit the SVG files it writes |
| Multi-process replay | `benchmarks/pipecat/split.py` and `latency.py` | `mise run ci`, then compare `wait1` and `split2` |
| Dedicated machine | `scripts/dedicated`, `benchmarks/pipecat/campaign.py` | `mise run check`. Fix the rules in `benchmarks/pipecat/DEDICATED.md` before measuring. Never use them as score evidence |
| CPU attribution and output | `benchmarks/pipecat/report.py` | `mise run check` |
| Pipecat workers, transport, or timing | `benchmarks/pipecat/measure.py` and `traffic.py` | `mise run ci`, then replay the affected scenario |

- Start with a failing case. Keep scheduling and reporting independent of clocks, sockets, and model execution.
- Preserve order within a stream. Compare each stream against an independent reference when changing inference or scheduling.
- Keep raw trial counters. Use the same summary for terminal and JSON output. Check latency and completed work alongside CPU.
- Keep call recordings, model weights, and credentials out of version control.

For a Linux capacity change, run the turnover tests in `test_capacity.py`.
From the host, `scripts/linux-soak` replays committed HEAD on an isolated
local Docker engine. Check `QUALITY.md` for the required fixture and VM.
Use `scripts/soak` inside the dedicated Linux VM with the prepared benchmark
environment. Keep the client affinity disjoint from all inference workers.
Reject partial runs and compare results with the measured source fingerprint.
