# Add Koetaba to an existing LiveKit Go room

Forward Opus packets from your current RTP reader. The `livekitvad` package
has no LiveKit or Pion version dependency. Your application keeps its room,
subscription policy, callbacks, logging and reader goroutines. Each track
has a decoder, partial PCM window, inference history and speaking state.
One detector shares a single Koetaba worker across those tracks.

## Install

Use Go 1.24 or newer with cgo, a C compiler and the libopus headers and
library (`apt-get install libopus-dev` or `brew install opus`). The macOS
arm64 build checks Homebrew's default prefix. Set `CGO_CFLAGS` and
`CGO_LDFLAGS` for a different prefix. In your application's module, run:

```sh
go get github.com/ynishimura/koetaba/integrations/livekit-go@v0.1.0
```

This also adds the matching Go SDK. Download its
[prebuilt library](../../bindings/go/README.md#install), ONNX Runtime and a
compatible Silero model. At runtime use trusted absolute paths to all three.
To build without network access, use the [SDK archive](../../bindings/go/BUNDLE.md#embed-in-another-go-module).

## Feed your existing RTP packets

Create a detector with `livekitvad.NewWithLibrary(library, runtime, model, slots)`
once per room. Alternatively, `livekitvad.New(runtime, model, slots)` reads
the library path from `KOETABA_LIBRARY`. Close the detector when the room ends.

When an audio subscription starts, call
`track, err := detector.Open(publication.SID(), remote.Codec().MimeType)`.
Save the returned track with that subscription. Use one dispatcher to
forward packets and deliver changes across all subscriptions.

```go
package listener

import (
    "time"
    "github.com/ynishimura/koetaba/integrations/livekit-go"
)

func forward(detector *livekitvad.Detector, track *livekitvad.Track,
    sequence uint16, timestamp uint32, payload []byte, received time.Time,
    interrupt func(string), notify func(livekitvad.Transition)) error {
    reason, err := track.SubmitRTPAt(sequence, timestamp, payload, received)
    if err != nil {
        return err
    }
    if reason != "" {
        interrupt(reason)
    }
    changes, err := detector.Drain()
    for _, change := range changes {
        notify(change)
    }
    return err
}
```

Pass `packet.SequenceNumber`, `packet.Timestamp`, `packet.Payload` and
the local arrival time from your existing `ReadRTP` loop. Keep one reader per track.
The payload can be reused after submission. Supply packets in order.
The adapter skips empty, duplicate and late packets. It does not restore
lost audio. It decodes Opus directly to 16 kHz mono PCM16LE.

- `Drain` waits for complete windows across **all** tracks. Route each
  change by `SID`. The first window reports `quiet` or `speech`. Later
  windows report transitions at 0.65 or higher for speech and below 0.35
  for quiet. The example uses no duration filter.
- For a batch, call `SubmitRTPAt` on several tracks, then `Drain` before
  waiting for more packets or whenever `NeedsDrain()` is true. If the
  worker returns `koetaba.ErrFull`, drain and retry that packet. Calls
  are serialized. Keep one consumer for the ordered transitions.
- Handle `ErrLimit` and `ErrCodec` as admission failures for that track.
  On `ErrOpus`, retire the affected subscription. Other tracks can
  continue. Treat a worker error as a detector failure.
- Apply `track.SetMuted(publication.IsMuted())` on subscription and forward
  `OnTrackMuted` and `OnTrackUnmuted` with `true` and `false`. When the
  returned `changed` flag is true, notify listeners of that mute or unmute.
  Muting immediately ends speech and resets decoder, PCM and model state.
  Continue forwarding RTP while muted to track sequence numbers. The
  decoder ignores that audio. The first complete window after unmute
  reports a fresh state.
- On unsubscribe, stop forwarding and call `track.Close()` on the original
  handle. It discards incomplete input and suppresses unread scores. Use
  a new handle for a later subscription even when its SID is unchanged.
  On cancellation, stop the host readers and close the detector. The
  adapter never disconnects your room.

## Loss, pauses and reconnects

The adapter uses the [48 kHz Opus RTP clock](https://www.rfc-editor.org/rfc/rfc7587#section-4.1)
and the previous packet's decoded duration. Sequence and timestamp wrap are
supported. On an interruption the track resets its Opus decoder in place,
discards partial PCM and starts a new model history. Drain consumes old
results without reporting them. Other tracks keep their pending scores.
No missing samples or VAD scores are synthesized.

| Observation | How to handle it |
| --- | --- |
| Sequence and media time both skip | `"packet loss"` ends any current utterance before new audio. Route the interruption to this track. |
| Only the sequence skips | Continuous media time can indicate padding. Keep decoding. |
| Only media time skips by at least one extra packet duration | [DTX](https://www.rfc-editor.org/rfc/rfc7587#section-3.1.3) or a sender pause can do this. `"timestamp gap"` ends active speech. Quiet tracks resume without a redundant event. |
| No media arrives | Call `ended, err := track.Expire(now, 500*time.Millisecond)` on a periodic tick, even when the reader is blocked. If `ended`, signal the end of speech once without a score. |

LiveKit can send blank frames before the mute callback. A repeated timestamp
advances only the sequence guard. With consecutive sequence numbers, small
clock adjustments within one packet duration do not interrupt speech.

Use the same monotonic clock for arrival times and ticks. The subscriber
example ticks every 100 ms. Tune the idle interval for your jitter tolerance.
Valid [one- or two-byte Opus DTX packets](https://github.com/xiph/opus/blob/v1.5.2/include/opus.h#L136)
do not refresh the idle deadline. A timeout cannot distinguish network loss
from a silent sender. It never sets the publication's mute flag.

Every lost packet resets the track, and so does a packet that arrives
after its successor. In [a room with an impaired network](../../examples/livekit-go/LOOPBACK.md#impair-the-network)
1% loss reset the track about once every two seconds. Join pauses of
a few hundred milliseconds before ending a turn. When jitter exceeds the packet
interval, reorder packets in a jitter buffer before submitting them.

During reconnection, pause input, discard old reader messages and end any
active speech. Call `track.ResetAudio()` if signaling resumes with the same
RTP source. It preserves the sequence guard against old packets. Call
`track.Reset()` only after stopping an old source if a new source reuses
the handle. It also accepts a fresh sequence counter. After a full restart
of the room, call `SetSubscribed(true)` on the audio publications again. Go SDK
v2.20.1 announces them to the first new session only, and that session can
fail before it carries media.

The earlier `SubmitRTP(sequence, payload)` method remains available for
sequence-only input. It resets on a missing sequence but cannot distinguish
padding, detect sender pauses or drive expiry. Use one submission method
consistently per source.

## Measure the cost of a reset

From the repository root, run the track benchmark with libopus installed.

```sh
go -C integrations/livekit-go test -run '^$' -bench '^BenchmarkTrackResetAudio$' -benchmem -count=4
```

The benchmark fills the pending queue and calls `ResetAudio` repeatedly.
It uses a real Opus decoder and a fake inference worker. On a shared Apple
M2 Max, replacing the decoder and scanning the queue took 4.42 µs per reset
and allocated 8,196 bytes in two Go allocations. The in-place reset took
0.319 µs in that comparison and 0.614 µs and 0.975 µs in two later tests.
Each time is the median of four runs. All three in-place tests recorded
zero Go allocations per reset.

This measures local reset work only. Use the
[room check](../../examples/livekit-go/LOOPBACK.md) to test recovery with
a LiveKit server.
