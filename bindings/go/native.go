// Package koetaba scores independent 16 kHz mono PCM16LE streams using a
// shared native Silero worker. The native library is loaded at runtime.
package koetaba

/*
#cgo linux LDFLAGS: -ldl
#include "loader.h"
*/
import "C"

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"unsafe"
)

const (
	// WindowBytes is one 32 ms window of 512 signed 16-bit samples.
	WindowBytes = 1024
	// MaxPending counts accepted windows including unread results.
	MaxPending = 256
)

var (
	// ErrNoPending means Next had no submissions to wait for.
	ErrNoPending = errors.New("no pending windows")
	// ErrFull means MaxPending windows are outstanding. Read a result before retrying.
	ErrFull = errors.New("read a score before submitting more windows")
	// ErrClosed means the worker can no longer accept calls.
	ErrClosed = errors.New("worker closed")
	// ErrDuplicateToken means this token already identifies an unread result.
	ErrDuplicateToken = errors.New("token already has an unread result")
	// ErrInvalidStream means the stream index is outside the configured slots.
	ErrInvalidStream = errors.New("invalid stream index")
	// ErrWindowSize means Submit received a window of the wrong size.
	ErrWindowSize = errors.New("expected 512 mono PCM16LE samples")
	// ErrPartialFrame means PushPCM has buffered audio in this slot.
	ErrPartialFrame = errors.New("finish the partial window with PushPCM before calling Submit")
)

// Worker owns one inference thread and a fixed set of independent stream slots.
// Construct it with NewWorker. Methods are serialized, including a blocking Next.
// Value copies share the same lifetime and pending results.
type Worker struct {
	*workerState
}

type workerState struct {
	// Scraping uses an independent Rust handle and never waits on Next.
	metricsMu sync.RWMutex
	monitor   *C.kt_monitor
	mu        sync.Mutex
	handle    *C.kt_worker
	pending   map[uint64]bool
	frames    []pcmFrame
}

// Result identifies an accepted window. Use Score only when Err is nil.
type Result struct {
	Token uint64
	Score float32
	Err   error
}

// ONNX Runtime has one environment per process. Publish the table once and
// keep it valid across Worker.Close, including when the last worker closes.
var native struct {
	sync.Mutex
	path string
	api  C.kt_api
}

func bindLibrary(name string) (C.kt_api, error) {
	var api C.kt_api
	path := C.CString(name)
	defer C.free(unsafe.Pointer(path))
	var message [512]C.char
	if C.kt_bind(&api, path, &message[0], C.size_t(len(message))) == 0 {
		return C.kt_api{}, fmt.Errorf("load Koetaba library %q: %s", name, C.GoString(&message[0]))
	}
	return api, nil
}

func loadLibrary(name string) error {
	if !filepath.IsAbs(name) {
		return errors.New("set KOETABA_LIBRARY or pass the absolute path of the Koetaba shared library to NewWorkerWithLibrary")
	}
	path, err := filepath.EvalSymlinks(name)
	if err != nil {
		return fmt.Errorf("resolve Koetaba library %q: %w", name, err)
	}
	native.Lock()
	defer native.Unlock()
	if native.path == path {
		return nil
	}
	if native.path != "" {
		return fmt.Errorf("Koetaba already loaded from %q, use a separate process to load %q", native.path, path)
	}
	api, err := bindLibrary(path)
	if err != nil {
		return err
	}
	native.api = api
	native.path = path
	return nil
}

func nativeError(message *C.char) error {
	if message == nil {
		return nil
	}
	defer C.kt_free_error(&native.api, message)
	return errors.New(C.GoString(message))
}

// NewWorker loads the trusted Koetaba library at the absolute path in
// KOETABA_LIBRARY and opens a trusted ONNX Runtime library and Silero model.
// Stream indices run from zero through streams-1. Call Close after use.
func NewWorker(runtime, model string, streams int) (*Worker, error) {
	return NewWorkerWithLibrary(os.Getenv("KOETABA_LIBRARY"), runtime, model, streams)
}

// NewWorkerWithLibrary works like NewWorker with an explicit absolute library
// path. Use the same Koetaba and ONNX Runtime libraries for the entire process.
func NewWorkerWithLibrary(library, runtime, model string, streams int) (*Worker, error) {
	return newWorker(library, runtime, model, streams, "")
}

// NewMonitoredWorker enables per-window timing and export for a static logical
// pool name. Set KOETABA_LIBRARY as for NewWorker. Never use a call ID.
func NewMonitoredWorker(runtime, model string, streams int, pool string) (*Worker, error) {
	if pool == "" || len(pool) > 64 || strings.IndexByte(pool, 0) != -1 {
		return nil, errors.New("invalid metrics pool name")
	}
	return newWorker(os.Getenv("KOETABA_LIBRARY"), runtime, model, streams, pool)
}

func newWorker(library, runtime, model string, streams int, pool string) (*Worker, error) {
	if streams < 1 || strings.IndexByte(library, 0) != -1 || strings.IndexByte(runtime, 0) != -1 || strings.IndexByte(model, 0) != -1 {
		return nil, errors.New("expected a positive stream count and paths without NUL")
	}
	if err := loadLibrary(library); err != nil {
		return nil, err
	}
	lib, weights := C.CString(runtime), C.CString(model)
	defer C.free(unsafe.Pointer(lib))
	defer C.free(unsafe.Pointer(weights))
	var handle *C.kt_worker
	var monitor *C.kt_monitor
	var err error
	if pool != "" {
		if C.kt_has_metrics(&native.api) == 0 {
			return nil, errors.New("this Koetaba library does not support monitoring")
		}
		label := C.CString(pool)
		defer C.free(unsafe.Pointer(label))
		err = nativeError(C.kt_open_observed(&native.api, &handle, lib, weights, C.size_t(streams), &monitor, label))
	} else {
		err = nativeError(C.kt_open(&native.api, &handle, lib, weights, C.size_t(streams)))
	}
	if err != nil {
		return nil, err
	}
	return &Worker{&workerState{
		handle: handle, monitor: monitor, pending: make(map[uint64]bool), frames: make([]pcmFrame, streams),
	}}, nil
}

// ReplaceStream discards the slot's buffered audio and model history.
// Stop the old producer first. Its pending windows keep their original tokens.
func (w *Worker) ReplaceStream(stream int) error {
	w.mu.Lock()
	defer w.mu.Unlock()
	if err := w.checkStreamLocked(stream); err != nil {
		return err
	}
	if err := nativeError(C.kt_replace_stream(&native.api, w.handle, C.size_t(stream))); err != nil {
		return err
	}
	w.frames[stream] = pcmFrame{}
	return nil
}

func (w *Worker) checkStreamLocked(stream int) error {
	if w.handle == nil {
		return ErrClosed
	}
	if stream < 0 || stream >= len(w.frames) {
		return ErrInvalidStream
	}
	return nil
}

// Submit copies exactly WindowBytes of audio. Keep each token unique across
// all streams until Next returns its result. A rejected window has no result.
func (w *Worker) Submit(stream int, token uint64, pcm []byte) error {
	w.mu.Lock()
	defer w.mu.Unlock()
	if err := w.checkStreamLocked(stream); err != nil {
		return err
	}
	if len(pcm) != WindowBytes {
		return ErrWindowSize
	}
	if w.frames[stream].used != 0 {
		return ErrPartialFrame
	}
	return w.submitLocked(stream, token, pcm)
}

func (w *Worker) submitLocked(stream int, token uint64, pcm []byte) error {
	if w.pending[token] {
		return ErrDuplicateToken
	}
	if len(w.pending) == MaxPending {
		if w.monitor != nil {
			C.kt_reject(&native.api, w.monitor)
		}
		return ErrFull
	}
	// Rust copies these bytes during kt_submit. No Go pointer escapes the call.
	data := (*C.uint8_t)(unsafe.Pointer(&pcm[0]))
	if err := nativeError(C.kt_submit(&native.api, w.handle, C.size_t(stream), C.uint64_t(token), data, C.size_t(len(pcm)))); err != nil {
		return err
	}
	w.pending[token] = true
	return nil
}

// Next waits for the oldest accepted window or returns ErrNoPending immediately
// when the worker has no pending windows. Inference errors appear in Result.Err.
// A worker failure closes the handle and fails all outstanding windows.
func (w *Worker) Next() (*Result, error) {
	w.mu.Lock()
	defer w.mu.Unlock()
	if w.handle == nil {
		return nil, ErrClosed
	}
	if len(w.pending) == 0 {
		return nil, ErrNoPending
	}
	var received C.uint8_t
	var token C.uint64_t
	var score C.float
	err := nativeError(C.kt_next(&native.api, w.handle, &received, &token, &score))
	return w.finishReadLocked(received != 0, uint64(token), float32(score), err)
}

func (w *Worker) finishReadLocked(received bool, token uint64, score float32, err error) (*Result, error) {
	if !received {
		failed := fmt.Errorf("%d pending windows failed: %w", len(w.pending), err)
		return nil, errors.Join(failed, w.closeLocked())
	}
	delete(w.pending, token)
	return &Result{token, score, err}, nil
}

// Close waits for the worker to exit and discards unread results and tails.
// Calling Close again is safe.
func (w *Worker) Close() error {
	w.mu.Lock()
	defer w.mu.Unlock()
	return w.closeLocked()
}

func (w *Worker) closeLocked() error {
	if w.handle == nil {
		return nil
	}
	err := nativeError(C.kt_close(&native.api, w.handle))
	w.metricsMu.Lock()
	if w.monitor != nil {
		C.kt_free_monitor(&native.api, w.monitor)
		w.monitor = nil
	}
	w.metricsMu.Unlock()
	w.handle = nil
	w.pending = nil
	w.frames = nil
	return err
}

// Prometheus returns text exposition for a live monitored worker.
func (w *Worker) Prometheus() (string, error) { return w.exportMetrics(0) }

// OTLPJSON returns a cumulative OTLP/HTTP metrics JSON payload.
// The application owns the HTTP client, endpoint and authentication.
func (w *Worker) OTLPJSON() (string, error) { return w.exportMetrics(1) }

func (w *Worker) exportMetrics(otlp C.uint8_t) (string, error) {
	w.metricsMu.RLock()
	defer w.metricsMu.RUnlock()
	if w.monitor == nil {
		return "", errors.New("metrics require a live monitored worker")
	}
	var text *C.char
	if err := nativeError(C.kt_export(&native.api, w.monitor, otlp, &text)); err != nil {
		return "", err
	}
	defer C.kt_free_error(&native.api, text)
	return C.GoString(text), nil
}
