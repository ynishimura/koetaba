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
   `bindings/python/pyproject.toml`. Keep the Python binding crate private.
   Run `cargo check` here and in `bindings/go` to update both lockfiles.
2. Move the changelog entries under `## <version>`. Name every requirement
   that the version does not meet.
3. Run `./scripts/quality` on that commit. Changing a manifest or the source
   invalidates earlier one-hour trials, so repeat the Linux trials here.
4. Merge. Pull requests skip macOS, so check it on a Mac with
   `mise run --force ci` and run the CI workflow by hand on `main`. Then push the
   tag `v<version>`. [The release workflow](.github/workflows/release.yml)
   builds and tests every wheel. After approval, it runs
   `python3 benchmarks/pipecat/check_dist.py dist --release` before any
   registry upload. This requires one source archive and all five platform
   wheels at the same version. Update the expected platforms in that check
   when changing the build matrix. After the upload,
   [`install.yml`](.github/workflows/install.yml) checks the documented command
   from PyPI on each platform, and the documentation site is deployed. You can
   also run that check by hand. The `image` job waits for a second approval, then
   pushes the two [container images](docker/README.md) that the build tested and
   adds their digest and package lists to the GitHub release. GitHub creates the
   package as private. After the first release, make it public in its settings,
   pull it without a login and run `docker/check.py` on the digest. A `v*` tag cannot be moved or deleted. To fix a
   failed release, use the next version.
5. Once the crate, the wheel and the Go SDK are out, set `baseline` in
   [`scripts/check-compat`](scripts/check-compat) to that version.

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

The SDK's tag runs the same checks again. After approval, it adds the archives to a
GitHub Release of their own. Until then the readme's download link fails.
Follow the readme in a new module once the release is out.

## Supporting a new Pipecat release

The adapter overrides Pipecat internals. Install the new release next to a
local wheel and run `benchmarks/pipecat/compatibility.py` and `migration.py`.
Raise the upper bound in `bindings/python/pyproject.toml` and the version in
`ci.yml` only when both pass.
