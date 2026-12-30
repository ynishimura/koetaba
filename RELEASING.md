# Releasing Koetaba

Published versions of the crate and the wheel cannot be replaced. Finish
the checks before pushing a tag.

## Before the first package release

A public checkout is independent of a registry release. Pushing a version
tag starts the publishing workflow.

1. Confirm ownership or availability of `koetaba` on both PyPI and crates.io.
2. Check the [roadmap](PRODUCT_QUALITY_ROADMAP.md) and [quality requirements](QUALITY.md).
   Record current results and any missing platform coverage. Verify that the
   pull request checks pass on all advertised platforms.
3. Verify branch and tag protections, secret scanning, private reports,
   release approval and Pages deployment policies against `scripts/github`.
4. Register a pending trusted publisher on PyPI for `release.yml` and the
   `release` environment. Follow the steps below for every release.
5. After the first successful tag, run `cargo publish --locked -p koetaba`
   manually. Register `release.yml` on crates.io and set `CRATES_IO_TRUSTED`
   to `true` for later tags.
6. Check the rendered PyPI and crates.io pages, API docs and Pages deployment.
   Install the crate in a fresh project.

PyPI freezes the [Python readme](bindings/python/README.md) with each version,
and crates.io the [main readme](README.md). The tagged commit must already name
the published packages. Those commands fail until the first upload, so merge
them right before tagging.

## Every release

Dependabot does not read `mise.toml`. Compare `mise outdated --bump`, change the
versions, run `mise lock` and then `mise run --force ci`. Leave `go` at the oldest
series that the example supports.

1. Set the same version in `Cargo.toml`, `bindings/python/Cargo.toml` and
   `bindings/python/pyproject.toml`, and in the Go files that
   [the last section](#the-go-sdk) lists. Keep the Python binding crate private.
   Run `cargo check` here and in `bindings/go` to update both lockfiles.
   `python3 benchmarks/pipecat/check_dist.py` prints the version, or names the
   file that differs. Every pull request runs it too.
2. Move the changelog entries under `## <version>`. Name every requirement
   that the version does not meet.
3. Run `./scripts/quality` on that commit. Changing a manifest or the source
   invalidates earlier one-hour trials, so repeat the Linux trials here.
   [Collect the evidence](#collect-the-evidence) in one directory.
   [Compare with the last release](benchmarks/pipecat/COMPARISON.md#against-the-last-release)
   on hosted machines first, to find a slower version before those hours.
4. Merge. Pull requests skip macOS, so check it on a Mac with
   `mise run --force ci` and run the CI workflow by hand on `main`. Then push the
   tag `v<version>`. [The release workflow](.github/workflows/release.yml)
   builds and tests every wheel. After approval, it runs
   `python3 benchmarks/pipecat/check_dist.py dist --release` before any
   registry upload. This requires one source archive and all five platform
   wheels at the same version. Update the expected platforms in that check
   when changing the build matrix. After the upload,
   [`install.yml`](.github/workflows/install.yml) [installs the published
   package](#check-a-published-version) on each platform, and the documentation
   site is deployed. The `image` job waits for a second approval, then pushes the
   two [container images](docker/README.md) that the build tested. The GitHub
   release comes last, with the packages, the image digest and its package lists,
   because nobody can add a file to it later. GitHub creates the
   container package as private. After the first release, make it public in its
   settings, pull it without a login and run `docker/check.py` on the digest.
   See [below](#when-a-release-stops-halfway) if a job fails.
5. Once the crate, the wheel and the Go SDK are out, set `baseline` in
   [`scripts/check-compat`](scripts/check-compat) to that version.

## Collect the evidence

[`readiness.py`](benchmarks/pipecat/readiness.py) reads a directory of evidence
for the current commit and says what passed, failed, is stale or is missing. It
changes nothing, here or in a registry.

```sh
python3 benchmarks/pipecat/readiness.py EVIDENCE          # or --json
```

| File | How to make it |
| --- | --- |
| `quality.json` | `./scripts/quality --functional --json > EVIDENCE/quality.json` |
| `github.json` | Run the CI and Go workflows by hand on `main`, then `gh api "repos/ynishimura/koetaba/commits/$(git rev-parse HEAD)/check-runs?per_page=100"` |
| `128.jsonl`, `256.jsonl`, `stock-128.jsonl` | The [one-hour Linux trials](QUALITY.md#reproduce-the-linux-evidence) |
| `recovery.json` | `python benchmarks/pipecat/recovery.py --drill EVIDENCE/recovery.json` with the new wheel installed |
| `livekit-jobs.json` | The [replay of LiveKit jobs](examples/livekit-agents/LINUX.md#reproduce) with `--rounds 6 --loops 29 --warm 188`, then `linux_series.py OUT --summarize` |
| `livekit-rooms.json` | One hour each with the bundled detector and a shared worker, [in real rooms](examples/livekit-agents/ROOMS.md#run-it) |
| `livekit-media.json` | `scripts/check-livekit /path/to/livekit-server EVIDENCE/livekit-media.json` |
| `install.json` | After the release, `gh run view RUN_ID --json jobs` for the [Install workflow](#check-a-published-version) |

A verdict covers the evidence and not the speed. A control that missed its
deadlines still counts, and its numbers appear next to it. So does a LiveKit
replay in which the shared worker loses. Work that is not committed makes the
candidate not ready.

## What stops a release

These checks run on the files that the build tested, before the first upload.
A cancelled or skipped platform counts as a failure, macOS included.

| Files | Platforms | Rejected |
| --- | --- | --- |
| Source archive and five wheels, by [`check_dist.py`](benchmarks/pipecat/check_dist.py) | Linux x86_64 and ARM64, macOS ARM64, Windows x86_64 and ARM64 | A missing platform, a library for another CPU, another version, a member that is missing, stale or not listed, a wrong checksum, a missing license, a path from the build machine |
| Three Go archives, by [`check_go_dist.py`](benchmarks/pipecat/check_go_dist.py) and `scripts/check-go-sdk` | Linux x86_64 and ARM64, macOS ARM64 | The same, and a library without the functions or the ABI version that the Go loader needs |
| Crate, by `cargo publish --dry-run` and `scripts/check-compat` | | Contents that do not build alone, or that break the public API |

PyPI, the Go archives and the container image also carry a provenance
attestation that names the workflow and the commit.

## Check a published version

```sh
scripts/check-published python 0.1.0
scripts/check-published rust 0.1.0
scripts/check-published go 0.1.0
```

Each command installs that version from its registry in a new folder, follows
the documented steps and scores generated audio. It compares ONNX Runtime and the
model with known digests first. The [Install workflow](.github/workflows/install.yml)
runs the same script on every platform and can take an older version. It has
read permission only, so repeating it cannot upload a file or move a tag:

```sh
gh workflow run install.yml -f version=0.1.0 -f packages="python rust go"
```

Its summary lists a platform for which GitHub had no machine as "no runner",
apart from an installation that failed. Neither counts as a pass. Repeat only
the unfinished jobs with `gh run rerun RUN_ID --failed`.

## When a release stops halfway

A `v*` tag cannot be moved or deleted, and a published file cannot be
replaced. First look at which job failed.

| Stopped | What to do |
| --- | --- |
| `build`, no machine or a download failed | Run the failed jobs again. Nothing is published yet. |
| `build`, a check failed | Fix it and release the next version. |
| `publish`, before or between the uploads | Run the failed jobs again. [`published.py`](benchmarks/pipecat/published.py) compares each registry with the files of this run and uploads only what is missing. If a published file differs, the job stops. Release the next version then. |
| `install` | Read its summary. Run a platform without a machine again. If the package itself does not work, yank the version on PyPI and crates.io and release the next one. |
| `image` or `github` | Run the failed jobs again. The packages stay as they are. Delete an unfinished draft of the GitHub release first. |

Use "Re-run failed jobs", never "Re-run all jobs". The second builds the
wheels again. They differ from the published ones, and the release stops.

## The LiveKit Agents plugin

The optional Python plugin has an independent version. Its
[workflow](.github/workflows/livekit-agents.yml) uses the protected
`v-livekit-agents-*` tag prefix and the existing `release` environment.
The core workflow excludes these tags. A plugin release only uploads
`koetaba-livekit-agents` to PyPI.

1. Before the first upload, add a [pending PyPI publisher](https://pypi.org/manage/account/publishing/)
   for project `koetaba-livekit-agents`, owner `ynishimura`, repository
   `koetaba`, workflow `livekit-agents.yml` and environment `release`.
2. Set the version in `examples/livekit-agents/pyproject.toml`, run
   `uv lock --project examples/livekit-agents` and update the changelog.
   Review `PYPI.md` and the supported pairs in the [guide](examples/livekit-agents/README.md).
3. Require the LiveKit Agents package job and normal checks on the same
   revision. Manual runs validate only. The package job builds from the
   source archive, checks both distributions and runs both Agents versions
   against the published base. Review the SHA-256 digests in the job summary.
4. Tag the tested merge commit on main, for example `v-livekit-agents-0.1.1`.
   Compare the tag build with the reviewed files before approving the
   environment. The publishing job verifies both digests with no checkout.
5. Confirm the final clean PyPI install job passes. It compares both
   registry hashes, installs the exact version with the Silero extra
   outside the checkout and runs the local silence check. If only this
   check fails, rerun the install job. Never move the tag or re-upload
   an existing version.

## The Go SDK

Update the version in every `go.mod` that requires Koetaba, the
[Go readme](bindings/go/README.md#install), its [archive readme](bindings/go/BUNDLE.md),
the [LiveKit adapter's readme](integrations/livekit-go/README.md#install) and the
changelog. After the crate of that version is out, tag the merged commit
`bindings/go/v<version>`, then `integrations/livekit-go/v<version>`. **The tags
themselves publish the Go modules.** Anyone can `go get` them at once, and the
public module proxy keeps them for good. Run
[`go.yml`](.github/workflows/go.yml) by hand on `main` first, or run
`scripts/check-go-sdk` on a Mac, because pull requests skip macOS.

The SDK's tag runs the same checks again. After approval, it adds the archives and
their provenance to a GitHub Release of their own. Until then the readme's
download link fails. Then `scripts/check-published go` follows the readme in a
new module on each platform.

## Supporting a new Pipecat release

The adapter overrides Pipecat internals. Install the new release next to a
local wheel and run `benchmarks/pipecat/compatibility.py` and `migration.py`.
Raise the upper bound in `bindings/python/pyproject.toml` and the version in
`ci.yml` only when both pass.
