package koetaba_test

import (
	"os"
	"sync"
	"testing"

	"github.com/ynishimura/koetaba/bindings/go"
)

// Separate track readers can share a worker if their token ranges do not overlap.
func TestConcurrentTrackReaders(t *testing.T) {
	runtime, model := os.Getenv("ORT_LIBRARY"), os.Getenv("SILERO_MODEL")
	if runtime == "" || model == "" {
		t.Skip("set ORT_LIBRARY and SILERO_MODEL to run native inference")
	}
	w, err := koetaba.NewWorker(runtime, model, 2)
	if err != nil {
		t.Fatal(err)
	}
	defer func() {
		if err := w.Close(); err != nil {
			t.Error(err)
		}
	}()
	var readers sync.WaitGroup
	for slot, prefix := range []int{320, 640} {
		readers.Add(1)
		go func() {
			defer readers.Done()
			pcm := make([]byte, 2*koetaba.WindowBytes)
			first := uint64(slot * 2)
			for _, packet := range [][]byte{pcm[:prefix], pcm[prefix:]} {
				n, count, err := w.PushPCM(slot, first, packet)
				if err != nil || n != len(packet) {
					t.Errorf("slot %d: consumed %d bytes: %v", slot, n, err)
					return
				}
				first += uint64(count)
			}
		}()
	}
	readers.Wait()
	next := [2]uint64{0, 2}
	for range 4 {
		r, err := w.Next()
		if err != nil {
			t.Fatal(err)
		}
		slot := r.Token / 2
		if r.Err != nil || slot >= 2 || r.Token != next[slot] {
			t.Fatalf("expected next token %v, got %+v", next, r)
		}
		next[slot]++
	}
	if _, err := w.Next(); err != koetaba.ErrNoPending {
		t.Fatalf("expected no more results, got %v", err)
	}
}
