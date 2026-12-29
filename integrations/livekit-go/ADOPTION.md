# Evaluating Koetaba in LiveKit applications

Koetaba maintains these integrations independently. Both are experimental.
Neither requires a change to LiveKit Server. The [roadmap](../../PRODUCT_QUALITY_ROADMAP.md)
describes the work still needed for production use.

## Choose where audio enters

| Existing application | Integration | What stays in the application |
| --- | --- | --- |
| Go service using [LiveKit's Go SDK](https://github.com/livekit/server-sdk-go) | [Opus adapter](README.md) | Room, credentials, subscriptions, one RTP reader per track and mute callbacks |
| Python agent using [AgentSession VAD](https://docs.livekit.io/agents/logic/turns/vad/) | [Agents plugin wheel](../../examples/livekit-agents/README.md) | Session creation, error handling, thresholds and turn policy |
| Separate agent jobs on one host | [Shared worker](../../docs/shared-worker.md) | Worker supervision, admission policy and private socket directory |

Use the adapter in an application process that is authorized to decode
the audio. Keep the media forwarding server out of the inference path.
The Go adapter's module depends on Koetaba and system libopus. A host can
retain its installed LiveKit and Pion versions.

## Checks and remaining work

| Area | Repeatable check | Remaining evidence |
| --- | --- | --- |
| Resource limits | [Shared worker checks](../../benchmarks/pipecat/shared_worker.py) and Go backpressure tests | Sustained slow clients, fairness across tenants and independent security review |
| Distribution | [SDK archive and loader](../../bindings/go/README.md), offline Go builds, race tests, glibc 2.28 inference, ABI mismatch rejection and Rust score comparison in `./scripts/quality --functional` | Signed provenance and an independent installer |
| LiveKit Go | [Disposable room check](../../examples/livekit-go/LOOPBACK.md) with mute, rejoin, track limits, forced removal, signaling interruption, DTX, [loss, jitter and reordering on the network, and media outages of 2 to 45 s](../../examples/livekit-go/LOOPBACK.md#impair-the-network) next to an unaffected track | Links with real latency, comparison under load |
| LiveKit Agents | [Two-wheel checks](../../examples/livekit-agents/README.md) on Agents 1.9.6 and 1.9.7, 16/48 kHz synthetic audio against stock Silero and a local AgentServer process using IPC | Deployment with independent supervision, real conversation evaluation with consent and more server versions |

The Go SDK and adapter have run on macOS arm64 and on Linux arm64 and
x86_64 with glibc. The Linux amd64 archive ran offline in a Linux VM
on an Intel CPU without Rust. Room checks use macOS arm64, LiveKit Server 1.14.1,
Go SDK v2.20.1 and Python Agents 1.9.7. Process dispatch was also
checked with Agents 1.9.6. The plugin targets Python 3.13.
The SDK's private ABI is version 1. The Go layer copies submitted audio,
keeps errors and results tied to their token, and closes each worker
explicitly. A native library stays loaded for the life of the process.
Use SDK source and library from the same build.

## Trial and rollback

1. Select the detector for **new** calls through application configuration.
   Use one explicit session error callback per Python agent.
2. Check successful windows, missed or duplicate state changes, rejected
   tracks, failures and shutdown. Avoid retaining audio or logging tokens.
3. On a worker failure, route new calls to the previous VAD. Retire failed
   streams. A mid-call replacement starts with fresh model state and must
   be treated as a reset. Never replay a request with an unknown outcome.

Before proposing framework changes, review the
[LiveKit Agents contribution guidance](https://github.com/livekit/agents/blob/main/CONTRIBUTING.md).
It asks contributors to discuss the scope of new framework features in
an issue. Any public discussion, package upload or pull request is a
separate decision for the repository owner.
