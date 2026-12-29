package koetaba

import (
	"bytes"
	"errors"
	"math"
	"os"
	"path/filepath"
	"testing"
)

func TestConfiguration(t *testing.T) {
	if _, err := NewWorker("lib", "model", 0); err == nil {
		t.Fatal("accepted zero streams")
	}
	if _, err := NewWorker("lib", "model\x00suffix", 1); err == nil {
		t.Fatal("accepted a truncated model path")
	}
}

func TestMissingModel(t *testing.T) {
	runtime := os.Getenv("ORT_LIBRARY")
	if runtime == "" {
		t.Skip("set ORT_LIBRARY to test native loading errors")
	}
	if _, err := NewWorker(runtime, filepath.Join(t.TempDir(), "missing.onnx"), 1); err == nil {
		t.Fatal("accepted a missing model")
	}
}

func testWorker(t *testing.T, streams int) *Worker {
	t.Helper()
	runtime, model := os.Getenv("ORT_LIBRARY"), os.Getenv("SILERO_MODEL")
	if runtime == "" || model == "" {
		t.Skip("set ORT_LIBRARY and SILERO_MODEL to run native inference")
	}
	w, err := NewWorker(runtime, model, streams)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := w.Close(); err != nil {
			t.Error(err)
		}
	})
	return w
}

func readScore(t *testing.T, w *Worker, token uint64) float32 {
	t.Helper()
	r, err := w.Next()
	if err != nil {
		t.Fatal(err)
	}
	if r.Err != nil || r.Token != token || !(r.Score >= 0 && r.Score <= 1) {
		t.Fatalf("expected a score for token %d, got %+v", token, r)
	}
	return r.Score
}

func TestInterleavedStreams(t *testing.T) {
	silence := make([]byte, 1024)
	loud := bytes.Repeat([]byte{0xff, 0x7f}, 512)
	calls := [2][][]byte{{silence, loud, silence}, {loud, silence, silence}}
	mixed := testWorker(t, len(calls))
	var want [6]float32
	for call, windows := range calls {
		single := testWorker(t, 1)
		for i, pcm := range windows {
			token := uint64(2*i + call)
			if err := single.Submit(0, token, pcm); err != nil {
				t.Fatal(err)
			}
			want[token] = readScore(t, single, token)
		}
	}
	// A caller can reuse one buffer as soon as Submit returns.
	buf := make([]byte, 1024)
	for i := range want {
		copy(buf, calls[i%2][i/2])
		if err := mixed.Submit(i%2, uint64(i), buf); err != nil {
			t.Fatal(err)
		}
		clear(buf)
	}
	for i, ref := range want {
		score := readScore(t, mixed, uint64(i))
		if math.Abs(float64(score-ref)) > 1e-6 {
			t.Fatalf("token %d: got %g, want %g", i, score, ref)
		}
	}
}

func TestReplaceStream(t *testing.T) {
	w := testWorker(t, 2)
	silence := make([]byte, 1024)
	loud := bytes.Repeat([]byte{0xff, 0x7f}, 512)
	const swapAt = 4
	windows := []struct {
		slot  int
		token uint64
		pcm   []byte
	}{
		{0, 17, silence}, {1, 81, loud}, {0, 23, silence}, {1, 13, silence},
		{1, 92, silence}, {0, 57, loud}, {1, 12, loud}, {0, 34, silence},
	}
	// Leave both old tokens unread until the replacement has submitted work.
	for i, window := range windows {
		if i == swapAt {
			if err := w.ReplaceStream(1); err != nil {
				t.Fatal(err)
			}
		}
		if err := w.Submit(window.slot, window.token, window.pcm); err != nil {
			t.Fatal(err)
		}
	}

	// Compare each call to a separate session, keeping call 0 alive throughout.
	refs := [2]*Worker{testWorker(t, 1), testWorker(t, 1)}
	for i, window := range windows {
		if i == swapAt {
			refs[1] = testWorker(t, 1)
		}
		ref := refs[window.slot]
		if err := ref.Submit(0, window.token, window.pcm); err != nil {
			t.Fatal(err)
		}
		want := readScore(t, ref, window.token)
		got := readScore(t, w, window.token)
		if math.Abs(float64(got-want)) > 1e-6 {
			t.Fatalf("token %d: got %g, want %g", window.token, got, want)
		}
	}
}

func TestUnreadTokenAcrossCalls(t *testing.T) {
	w := testWorker(t, 2)
	pcm := make([]byte, 1024)
	if err := w.Submit(0, 0, pcm); err != nil {
		t.Fatal(err)
	}
	if err := w.ReplaceStream(0); err != nil {
		t.Fatal(err)
	}
	// The next result contains only a token, even after a slot changes hands.
	for _, slot := range []int{0, 1} {
		if err := w.Submit(slot, 0, pcm); err != ErrDuplicateToken {
			t.Fatalf("slot %d: expected duplicate token error, got %v", slot, err)
		}
	}
	before := readScore(t, w, 0)
	if err := w.Submit(0, 0, pcm); err != nil {
		t.Fatal(err)
	}
	if after := readScore(t, w, 0); math.Abs(float64(after-before)) > 1e-6 {
		t.Fatalf("rejected submission advanced new call: %g vs %g", after, before)
	}
}

func TestLifecycle(t *testing.T) {
	w := testWorker(t, 1)
	for _, index := range []int{-1, 1} {
		if err := w.ReplaceStream(index); err != ErrInvalidStream {
			t.Fatalf("replaced out-of-range stream %d", index)
		}
	}
	if err := w.ReplaceStream(0); err != nil {
		t.Fatal(err)
	}
	for _, n := range []int{0, 1023, 1025} {
		if err := w.Submit(0, 0, make([]byte, n)); err != ErrWindowSize {
			t.Fatalf("accepted %d bytes", n)
		}
	}
	pcm := make([]byte, 1024)
	if err := w.Submit(1, 0, pcm); err != ErrInvalidStream {
		t.Fatal("accepted out-of-range stream")
	}
	if r, err := w.Next(); r != nil || err != ErrNoPending {
		t.Fatal("expected empty inbox error")
	}
	if err := w.Submit(0, 0, pcm); err != nil {
		t.Fatal(err)
	}
	if err := w.Close(); err != nil {
		t.Fatal(err)
	}
	if err := w.ReplaceStream(0); err != ErrClosed {
		t.Fatal("replaced a stream after Close")
	}
	if err := w.Submit(0, 0, pcm); err != ErrClosed {
		t.Fatal("accepted work after Close")
	}
	if r, err := w.Next(); r != nil || err != ErrClosed {
		t.Fatal("read after Close")
	}
}

func TestWorkerCopySharesLifetime(t *testing.T) {
	w := testWorker(t, 1)
	alias := *w
	if err := alias.Submit(0, 42, make([]byte, 1024)); err != nil {
		t.Fatal(err)
	}
	readScore(t, w, 42)
	if err := alias.Close(); err != nil {
		t.Fatal(err)
	}
	if err := w.Submit(0, 43, make([]byte, 1024)); err != ErrClosed {
		t.Fatal("worker stayed open after closing its copy")
	}
}

func TestReadFailures(t *testing.T) {
	w := testWorker(t, 1)
	w.mu.Lock()
	defer w.mu.Unlock()
	// Simulate the two native outcomes without crashing the inference thread.
	w.pending = map[uint64]bool{0: true, 1: true, 2: true}
	failure := errors.New("inference failed")
	r, err := w.finishReadLocked(true, 0, 0, failure)
	if err != nil || r == nil || r.Token != 0 || r.Err != failure || len(w.pending) != 2 || w.pending[0] {
		t.Fatalf("lost a real token: %+v, %v", r, err)
	}
	stopped := errors.New("worker stopped")
	r, err = w.finishReadLocked(false, 0, 0, stopped)
	if r != nil || !errors.Is(err, stopped) || len(w.pending) != 0 || w.handle != nil {
		t.Fatalf("expected all pending windows to fail: %+v, %v", r, err)
	}
}

func TestBackpressure(t *testing.T) {
	w := testWorker(t, 1)
	pcm := make([]byte, 1024)
	for i := 0; i < MaxPending; i++ {
		if err := w.Submit(0, uint64(i), pcm); err != nil {
			t.Fatal(err)
		}
	}
	if err := w.Submit(0, 0, pcm); err != ErrDuplicateToken {
		t.Fatalf("full queue masked duplicate token: %v", err)
	}
	if err := w.Submit(0, MaxPending, pcm); err != ErrFull {
		t.Fatalf("expected backpressure, got %v", err)
	}
	readScore(t, w, 0)
	if err := w.Submit(0, MaxPending, pcm); err != nil {
		t.Fatal(err)
	}
}
