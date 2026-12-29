# Contributing to Koetaba

Bug reports, questions, documentation fixes and code are welcome, in English
or Japanese. Open an issue before starting a large change or a new API, so
nobody spends time on something that will not be merged.

Contributions are accepted under the [MIT License](LICENSE), the license of
the project. Follow the [code of conduct](CODE_OF_CONDUCT.md).

## First change

With stable Rust, start with the core tests. No model or call audio is needed.

```sh
cargo test --locked
```

For a bug, add a small failing case, fix it and rerun that test. Before
pushing, run `mise run check`. [mise](https://mise.jdx.dev) installs the pinned
tools, runs the checks side by side and skips those whose inputs did not
change. Without mise, `./scripts/ci` runs the same Rust and report checks in
order. It needs rustfmt, Clippy and uv.

| Command | What it does |
| --- | --- |
| `mise run check` | Runs the quick checks, which need no speech or model. |
| `mise run ci` | Adds the real Pipecat pipelines and the documentation site. Pull requests run this too, but not on macOS. |
| `mise run clippy` | Runs one check. `mise tasks` lists them all. |
| `mise run --force ci` | Runs everything again, even without changes. |
| `mise run random_calls` | Hangs up, cancels and overloads at random, and compares every score with stock Pipecat. A failure names its seed. |
| `mise run coverage` | Reports the lines that the tests run. Needs `rustup component add llvm-tools`. |
| `mise run setup` | Adds a Git hook that runs `check` before each push. |

Include the commands and results in the [pull request template](.github/PULL_REQUEST_TEMPLATE.md).

## Checks for your change

| Area | What to run |
| --- | --- |
| Rust scheduling or PCM framing | `cargo test --locked` |
| Native queue, ONNX state or Python adapter | `mise run ci` includes the base checks and compares real model outputs. After a change to batching or buffering, also try 200 random plans from seed 1000 with `./scripts/ci random_calls 1000 200`. See [fixture setup](benchmarks/pipecat/README.md#reproduce). |
| Go SDK or native stream parity | `mise x -- ./scripts/check-native` uses the pinned Go and cgo. Export trusted `ORT_LIBRARY` and `SILERO_MODEL` paths first. See the [Go SDK](bindings/go/README.md). |
| LiveKit Go or Python room integration | [Run a disposable local room](examples/livekit-go/LOOPBACK.md) with synthetic speech. |
| Reports or Linux turnover logic | `mise run unit` includes the report and capacity tests. |
| Documentation or figures | `mise run site` builds the site and stops on a broken link. `mise run figures` redraws the charts from the recordings. |
| Shell scripts or workflows | `mise run lint` runs ShellCheck, actionlint and zizmor. |
| Python packaging or dependencies | `./scripts/quality --functional` checks the installed wheel and audits dependencies without reading Linux capacity recordings. See [the prerequisites](QUALITY.md). |

Preserve order within each stream. For inference or scheduling changes,
compare each stream against an independent reference.

Run load tests only for relevant changes. Compare callback and reader for
completion delivery, or `wait1` and `split2` for multi-process replay. For
transport or timing changes, replay the affected scenario. Keep raw counters
and compare completed work and latency alongside CPU. See [paired trials](benchmarks/pipecat/COMPARISON.md)
and the [Linux capacity guide](QUALITY.md) for setup and validation.

## Support

One person maintains Koetaba in their own time. Replies are best effort,
and only the latest release gets fixes. Ask questions in
[Discussions](https://github.com/ynishimura/koetaba/discussions) with your
Koetaba version and a small example. Before 1.0 a minor release can
change the API. The [changelog](CHANGELOG.md) says how to migrate.

## Reporting problems

Use the [bug report form](https://github.com/ynishimura/koetaba/issues/new?template=bug_report.yml) with
generated PCM. Keep recordings, model weights, credentials and customer
identifiers out of commits, logs and attachments. Report suspected
security problems privately as described in [SECURITY.md](SECURITY.md).
