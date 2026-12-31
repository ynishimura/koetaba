# Koetaba Go SDK

This archive includes the native Koetaba library for one OS and CPU,
the Go bindings and an optional Opus adapter. Use Go 1.24 or newer
with cgo and a C compiler. No Rust installation or build step is needed.
Use a trusted archive matching your target. On Linux use a compatible
glibc system.

## Run the included example

From the extracted `koetaba-go` directory, set absolute paths to a trusted
ONNX Runtime library (tested with 1.32.0) and a compatible Silero model
(tested with v6.2.3). Both are supplied separately. Choose one version
of each native library for the life of the process.

```sh
export KOETABA_DIR="$PWD"
case "$(uname -s)" in
    Darwin) export KOETABA_LIBRARY="$PWD/lib/libkoetaba_go.dylib" ;;
    Linux)  export KOETABA_LIBRARY="$PWD/lib/libkoetaba_go.so" ;;
esac
cd examples/go
GOWORK=off GOPROXY=off go run . "$ORT_LIBRARY" "$SILERO_MODEL"
```

The demo prints three scores across two independent streams.

## Embed in another Go module

With network access, run
`go get github.com/ynishimura/koetaba/bindings/go` at the version in the
archive's name. You then need only `lib/` from this archive.

Without it, keep the extracted directory available at build time. From the application
module directory, run these commands with `KOETABA_DIR` set as above.

```sh
go mod edit -require=github.com/ynishimura/koetaba/bindings/go@v0.1.1
go mod edit -replace="github.com/ynishimura/koetaba/bindings/go=$KOETABA_DIR/bindings/go"
```

Import `github.com/ynishimura/koetaba/bindings/go` as `koetaba`. See
`examples/go/main.go` for a full application. Pass an absolute library
path to `koetaba.NewWorkerWithLibrary(library, runtime, model, slots)` or
set `KOETABA_LIBRARY` before using `koetaba.NewWorker(runtime, model, slots)`.
Deploy the library in `lib/` with the executable. The Go binary does not
contain the inference engine.

For Opus packets, also install libopus and its headers, then run:

```sh
go mod edit -require=github.com/ynishimura/koetaba/integrations/livekit-go@v0.1.1
go mod edit -replace="github.com/ynishimura/koetaba/integrations/livekit-go=$KOETABA_DIR/integrations/livekit-go"
```

See `integrations/livekit-go/README.md` in this bundle for forwarding
packets from an existing RTP reader. Read the API with
`go doc github.com/ynishimura/koetaba/integrations/livekit-go` before wiring
it into your subscriber.
