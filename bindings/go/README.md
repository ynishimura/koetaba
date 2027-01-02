# Koetaba Go SDK

Import `github.com/ynishimura/koetaba/bindings/go` as package `koetaba`.
Each worker owns one Rust CPU inference thread and one ONNX Runtime
session. Each stream has separate audio history and recurrent state.

## Install

Use Go 1.24 or newer with cgo and a C compiler, on Linux (x86_64 or ARM64,
glibc 2.28 or newer) or macOS on Apple silicon. Rust is not needed. In your
application's module, add the package:

```sh
go get github.com/ynishimura/koetaba/bindings/go@v0.1.2
```

The package loads a native library when you create the first worker.
Download the [release archive](https://github.com/ynishimura/koetaba/releases/tag/bindings/go/v0.1.2)
of the same version for your platform:

```sh
release=https://github.com/ynishimura/koetaba/releases/download/bindings/go/v0.1.2
archive=koetaba-go-0.1.2-$(go env GOOS)-$(go env GOARCH).tar.gz
curl -fL -O "$release/$archive" -O "$release/$archive.sha256"
shasum -a 256 -c "$archive.sha256"
tar -xzf "$archive"
export KOETABA_LIBRARY="$(ls "$PWD"/koetaba-go/lib/*)"
```

From version 0.1.1, `gh attestation verify "$archive" --repo ynishimura/koetaba`
also shows which workflow and commit built the archive.

Then [get ONNX Runtime and the Silero model](../../docs/models.md#with-rust-go-or-your-own-runtime)
and run the [example below](#score-audio).

Deploy the library with your executable. `NewWorkerWithLibrary(library, runtime, model, streams)`
takes its absolute path instead of `KOETABA_LIBRARY`. The loader checks ABI
version 1 and its required symbols. A new native library requires a process
restart. Never accept paths from callers.

The archive also has the Go source and a demo for
[building without network access](BUNDLE.md). For LiveKit Opus packets, add the
[track adapter](../../integrations/livekit-go/README.md#install) to your
application's existing RTP reader.

## Monitoring

Use `NewMonitoredWorker(runtime, model, streams, "vad")` to opt into
per-window timing. Call `w.Prometheus()` for text exposition or `w.OTLPJSON()`
for a cumulative metrics request. Each returns `(string, error)`. Read metrics
before closing the worker. See the [metrics guide](../../docs/metrics.md)
for histogram semantics and the Grafana dashboard.

## Score audio

Provide trusted paths to the [ONNX Runtime library and Silero model](../../docs/models.md).
Use the same runtime for all workers in the process. This example creates
a worker for two calls, queues one window for each and reads both results.

```go
package main

import (
    "fmt"
    "log"
    "os"

    "github.com/ynishimura/koetaba/bindings/go"
)

func run() error {
    w, err := koetaba.NewWorker(os.Getenv("ORT_LIBRARY"), os.Getenv("SILERO_MODEL"), 2)
    if err != nil {
        return err
    }
    defer w.Close()
    silence := make([]byte, koetaba.WindowBytes)
    for slot := range 2 {
        if err := w.Submit(slot, uint64(slot), silence); err != nil {
            return err
        }
    }
    for range 2 {
        result, err := w.Next()
        if err != nil {
            return err
        }
        if result.Err != nil {
            return result.Err
        }
        fmt.Println(result.Token, result.Score)
    }
    return nil
}

func main() {
    if err := run(); err != nil {
        log.Fatal(err)
    }
}
```

## Stream lifecycle

- Create one worker per sharing group. Use one stream index per call,
  starting at zero. The number of slots is fixed by `NewWorker`.
- Submit 16 kHz mono PCM16LE in order. `Submit` expects 512 samples
  (1,024 bytes). For arbitrary chunks use [`PushPCM`](../../examples/go/README.md#feed-short-frames-from-an-rtc-track).
  Both methods copy accepted bytes, so the caller can reuse the buffer.
- Use one unique token per outstanding window across the worker. Read
  one `Next` result for each accepted window. Check `Result.Err` before
  using `Result.Score`. A failed model batch does not advance audio history.
- At hangup, stop the producer before `ReplaceStream`. This discards
  buffered bytes and resets the slot. Earlier submissions retain their
  tokens. Continue routing unread results by token across call changes.
- Worker methods serialize access. A blocking `Next` also holds up other
  operations. Submit a group of windows before reading them. Copies of a
  worker share ownership. `Close` joins the worker and discards unread results.

## Handle errors

| Error | Action |
| --- | --- |
| `ErrFull` | There are `MaxPending` (256) unread windows. Read a result before retrying the rejected input. |
| `ErrDuplicateToken` | Read the earlier result or use a different token. |
| `ErrNoPending` | `Next` has no submission to wait for. Submit more audio first. |
| `ErrClosed` | Create a new worker. Closing an already closed worker is safe. |
| `ErrInvalidStream` | Pick a slot within the configured range. |
| `ErrWindowSize` | Supply one complete window to `Submit` or use `PushPCM`. |
| `ErrPartialFrame` | Continue with `PushPCM` to finish earlier audio in this slot. |

A failed `Submit` enqueues nothing. A failed `PushPCM` can have accepted
earlier windows. Use its returned byte and window counts when retrying.
If the native worker stops before delivering a result, `Next` returns
a nil result and an error for all pending windows. The handle closes.
`Next` and `Close` have no time limit. They block if the model itself gets
stuck.

## Verify

From the repository's `bindings/go` directory, set `KOETABA_LIBRARY`,
`ORT_LIBRARY` and `SILERO_MODEL` to run the native tests.

```sh
go test -count=1 -v ./...
go test -race -count=1 ./...
go vet ./...
```

## Build an archive

[The Go workflow](../../.github/workflows/go.yml) builds the released archives.
To build one yourself, you need Rust and uv on the target machine. Run
`./scripts/package-go` from the repository root. The archive and checksum
land in `target/go-dist/`. The archive includes the SDK source, adapter,
PCM example, host library and licenses. It excludes model weights, ONNX
Runtime, libopus, credentials and recordings.

On Linux, run `./scripts/package-go --glibc-2-28` to target glibc 2.28. It
needs GNU `readelf` and checks the linked library's symbol versions before
writing the archive. The released archives are built on a glibc 2.28 image. On
a newer amd64 host, the option links with Zig (tested with 0.14.1). Without
it the host linker may require a newer glibc. Check the
requirements of ONNX Runtime and libopus separately.

### Check an archive on a second machine

Use the matching source revision, trusted archive and checksum, a C
compiler, Go, libopus development headers and the two asset paths
from the example. No Rust toolchain or network access is needed.

```sh
./scripts/check-go-sdk /path/to/koetaba-go-0.1.2-linux-amd64.tar.gz
```

This checks the host and checksum, builds both consumers with the module
proxy disabled and runs inference. It then copies just the Go tests into
the temporary SDK and runs them with the race detector. On macOS select
the matching Darwin archive instead.
