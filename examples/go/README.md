# Embed Koetaba in Go with cgo

This separate module imports the [Go SDK](../../bindings/go/README.md)
through a [local replacement](go.mod). It submits three synthetic windows across two independent
streams in one ONNX Runtime CPU session. No Python interpreter or server
is involved.

## Run

Use Go 1.24 or newer with cgo enabled and a C compiler.
Supply trusted absolute paths to the native ONNX Runtime library and a
[compatible Silero model](../../docs/models.md). Choose one runtime
per process. The model and runtime stay outside the binary.

From the checkout or [unpacked SDK](../../bindings/go/README.md), with
`KOETABA_LIBRARY`, `ORT_LIBRARY` and `SILERO_MODEL` exported:

```sh
cd examples/go
go build -o target/koetaba-go .
./target/koetaba-go "$ORT_LIBRARY" "$SILERO_MODEL"
```

Building the executable does not require Rust. Keep the shared library
available at runtime and restart the application after replacing it.

Example output on macOS arm64 with Go 1.24.13, ONNX Runtime 1.32.0 and
the Silero model supplied with Pipecat 1.19.0:

```text
stream=0 token=0 score=0.00166982
stream=1 token=1 score=0.06157029
stream=0 token=2 score=0.00688395
```

The tests compare interleaved scores to independent single-stream runs
within `1e-6` absolute error, including a call change with unread results.
They also cover buffer reuse, invalid inputs, a missing model, backpressure,
and shutdown.

## Feed short frames from an RTC track

For a LiveKit application, keep room and track handling in your Go process.
If your receiver supplies Opus in RTP packets, depacketize and decode it
first. Downmix to mono and resample to 16 kHz as needed. The
[`PushPCM` helper](../../bindings/go/frames.go) starts with decoded PCM16LE. It has no
LiveKit connection, codec or resampler.

Assign one worker slot to each active audio track. A 10 ms frame is 320
bytes and a 20 ms frame is 640 bytes. Pass frames in order through one
dispatcher that owns the next token for the whole worker. Here `next` is
a `uint64` and `pcm` is the current track's packet.

```go
first := next
consumed, windows, err := w.PushPCM(slot, first, pcm)
next += uint64(windows)
pcm = pcm[consumed:]
```

Record the track and call for tokens in `[first, next)`, even on error.
Read one result with `w.Next()` for each accepted window. A short frame
can produce zero results. On success the entire packet is consumed and
each slot retains its own tail until it has 1,024 bytes. You can reuse
the packet buffer. Use `PushPCM` consistently for the slot while it has
a partial frame.

On `koetaba.ErrFull`, read a result, then retry just the remaining `pcm` with the
updated `next` before accepting newer frames for that track. Resolve a
duplicate token before retrying. On hangup, stop the producer and call
`w.ReplaceStream(slot)` to discard that track's tail and reset its model
history. Keep routing unread results by token. See the
[two-track and retry tests](../../bindings/go/frames_test.go) for complete examples.
