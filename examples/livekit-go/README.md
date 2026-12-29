# Listen to LiveKit tracks in Go

This example joins one room with the LiveKit Go SDK. It subscribes to
existing and newly published audio, decodes each Opus track to 16 kHz
mono PCM16LE with libopus, and sends the samples to one shared
[Koetaba Go worker](../../bindings/go/README.md). Each subscription gets
its own Opus decoder, partial PCM window, model history and speech state.

Already reading RTP in a Go application? Use the
[standalone adapter](../../integrations/livekit-go/README.md) to keep your
own room callbacks, track readers and LiveKit SDK version.

## Build and check locally

The LiveKit example uses Go 1.27.5 or newer for its WebRTC dependencies.
The standalone Koetaba Go binding still supports Go 1.24. You also need
cgo, a C compiler and the libopus development headers and
library. On Apple silicon, the cgo flags include
Homebrew's default prefix. On Linux the package is commonly called
`libopus-dev`. If libopus lives elsewhere, set `CGO_CFLAGS` and
`CGO_LDFLAGS` to its include and library paths.

Run from the repository root. The Go module uses the SDK in this checkout.
No Rust build is needed to compile this example. The commands use
mise to select the example's Go version without changing the workspace
default. If your active Go is already 1.27.5 or newer, omit
`mise x go@1.27.5 --`.

```sh
mkdir -p target
(
  cd examples/livekit-go
  export GOPRIVATE=github.com/ynishimura/koetaba
  mise x go@1.27.5 -- go test ./...
  mise x go@1.27.5 -- go build -o ../../target/livekit-go .
)
```

The tests cover subscription errors and SDK reconnect callbacks. With
the three local asset paths below, they also check that a resumed track
discards its old results and rejects redelivered packets. To exercise
WebRTC with a disposable server, see the [local room check](LOOPBACK.md).

## Join an authorized room

Set these variables in the process environment. Keep credentials out of
command arguments, logs and source control.

| Variable | Value |
| --- | --- |
| `LIVEKIT_URL` | WebSocket URL for your LiveKit server |
| `LIVEKIT_TOKEN` | Short-lived room token with join and subscribe permissions |
| `KOETABA_LIBRARY` | Absolute path to the [prebuilt Koetaba library](../../bindings/go/README.md) |
| `ORT_LIBRARY` | Absolute path to the ONNX Runtime shared library |
| `SILERO_MODEL` | Absolute path to the [compatible Silero model](../../docs/models.md) |

```sh
./target/livekit-go -slots 2
```

Standard output contains one JSON object per line. The program emits
`ready` after joining, `subscribed` on receipt of a track, its first
`quiet` or `speech` state, and subsequent transitions. A state event
includes the model probability and the track SID.

```json
{"event":"speech","track":"TR_example","score":0.92}
```

The illustrative thresholds enter speech at 0.65 and return to quiet
below 0.35. There is no duration filter. Track removal emits
`unsubscribed`, discards incomplete audio, and frees the slot for a
fresh subscription. Late packets and pending results from the old track
are discarded. The listener skips duplicate and out-of-order packets and
does not reconstruct lost audio.

The default limit is eight active tracks. A track over the limit or
using another codec gets a `skipped` event and is unsubscribed. It is
not automatically retried. A failed subscription also emits `skipped`
for that track. Other tracks continue. A late failure for an already
active SID is ignored.

## Recovering from interrupted audio

End any active speech on the affected track when you receive one of the
following events. These notifications carry no model probability.

| Event | What happens next |
| --- | --- |
| `muted` | An explicit mute clears pending audio. After `unmuted`, the next complete window starts a new state. |
| `idle` | During speech, no audio-bearing packet arrived for 500 ms (checked every 100 ms), or the RTP clock skipped at least one packet duration despite consecutive sequence numbers. This can happen during Opus DTX or a sender pause. Resume on fresh audio without waiting for an unmute. |
| `gap` | A gap in both RTP sequence and media time emits `reason` set to `packet loss` and resets the decoder and model. Sequence holes with continuous media time can be padding. The listener neither fills in missing speech nor waits for retransmission. |
| `unsubscribed` | Stop using this subscription. An invalid Opus packet retires only its own track. |

`reconnecting` applies to the whole room. Its `reason` is `signal` for
signaling recovery or `room` for a full restart. Close current speech
segments across all tracks. The listener discards partial audio and
pending scores, and drops packets while the SDK recovers. After
`reconnected`, retained subscriptions use fresh model state and still
reject previously received sequence numbers. After a full restart the
listener asks for every audio track again. The SDK announces them only once,
even when that session never carries media. A full restart may replace
subscriptions. Watch for the corresponding track events.

Press Ctrl-C or send SIGTERM to close the worker and leave successfully.
A terminal SDK disconnect, including server removal, or an inference error
stops the example with a nonzero exit status. The disconnect reason goes
to standard error. The listener does not rejoin after removal.
