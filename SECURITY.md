# Security and data handling

## Report a vulnerability

Use [private vulnerability reporting](https://github.com/ynishimura/koetaba/security/advisories/new).
Do not open a public issue. Include the Koetaba version, OS and architecture,
runtime and model versions, and the smallest reproducer using generated
PCM. Do not attach real call audio, customer identifiers or credentials.

Fixes go into the latest release only. One person maintains Koetaba, so
replies are best effort. We credit reporters in the advisory unless they
ask us not to.

## Data handling

- Koetaba keeps audio in memory only, as pending windows and a short history
  per stream. It writes no audio to disk or logs.
- Koetaba makes no network requests. It turns off ONNX Runtime telemetry,
  which official builds enable by default. The runtime can send one event
  before that. [Stop it with an environment variable](docs/models.md#telemetry).

## Trust boundaries

- Configure the ONNX Runtime library and Silero model from trusted local
  paths. The native library runs in the application process. Do not let
  callers choose either path. Use one runtime per process. The
  [native backend](docs/models.md#native-backend) loads no library, but
  still needs a trusted model.
- Allocate a fresh stream or analyzer per call. Never pass state across
  tenants or reuse a stream after hangup. Keep queue limits in mind when
  accepting new calls. The host controls admission and request timeouts.
- The base Python wheel takes explicit model and runtime paths. The
  optional Pipecat adapter adds Python dependencies. The integration
  benchmark uses its own locked environment.
- The replay harness is for local synthetic traffic. Its WebSockets bind
  to loopback. Do not expose the harness as an application server.

## Checks before sharing a build

Run [local quality checks](QUALITY.md) and inspect the complete report.
RustSec checks the workspace and Go example Cargo lockfiles. OSV checks both the Pipecat benchmark and the
LiveKit example lockfiles, including transitive dependencies. Missing
advisory data fails the affected check.
The Pipecat benchmark pins [Pillow's upstream fix](https://github.com/python-pillow/Pillow/commit/f1d7ae17507a9131ee5f7599dd045a6ef4d40e08)
for [GHSA-rr9w-vmjp-9cg9](https://github.com/advisories/GHSA-rr9w-vmjp-9cg9).
The lockfile verifies the source archive hash. Replace this development
snapshot with a verified fixed release when available. Applications
installing the optional Pipecat extra resolve their own dependencies and
must check their own Pillow version.
These scans do not cover a separately supplied runtime or model file.
Keep unresolved findings visible and verify a patched version before
updating locks. Never publish benchmark fixtures with a package.
