package koetaba

import (
	"encoding/json"
	"errors"
	"os"
	"strings"
	"testing"
)

func TestMonitoredWorker(t *testing.T) {
	runtime, model := os.Getenv("ORT_LIBRARY"), os.Getenv("SILERO_MODEL")
	if runtime == "" || model == "" {
		t.Skip("set ORT_LIBRARY and SILERO_MODEL to run native inference")
	}
	if _, err := NewMonitoredWorker(runtime, model, 1, "bad\nlabel"); err == nil {
		t.Fatal("accepted invalid label")
	}
	w, err := NewMonitoredWorker(runtime, model, 2, "vad")
	if err != nil {
		t.Fatal(err)
	}
	defer w.Close()
	pcm := make([]byte, WindowBytes)
	for i := 0; i < MaxPending; i++ {
		if err := w.Submit(i%2, uint64(i), pcm); err != nil {
			t.Fatal(err)
		}
	}
	if !errors.Is(w.Submit(0, 999, pcm), ErrFull) {
		t.Fatal("missing backpressure")
	}
	if err := w.ReplaceStream(1); err != nil {
		t.Fatal(err)
	}
	// Scrape independently from Next and exercise close against an active reader.
	done := make(chan struct{})
	go func() {
		defer close(done)
		for {
			if _, err := w.Prometheus(); err != nil {
				return
			}
		}
	}()
	for i := 0; i < MaxPending; i++ {
		readScore(t, w, uint64(i))
	}
	p, err := w.Prometheus()
	if err != nil {
		t.Fatal(err)
	}
	for field, want := range map[string]string{
		"accepted_windows_total": "256", "queue_full_windows_total": "1",
		"active_streams": "2", "resets_total": "1", "inflight_windows": "0",
		"queue_seconds_count": "256", "inference_seconds_count": "256", "delivery_seconds_count": "256",
	} {
		if !strings.Contains(p, field+"{pool=\"vad\"} "+want+"\n") {
			t.Fatalf("unexpected %s in %s", field, p)
		}
	}
	payload, err := w.OTLPJSON()
	if err != nil || !json.Valid([]byte(payload)) || !strings.Contains(payload, "koetaba.pool.delivery") || strings.Contains(payload, "token") {
		t.Fatalf("invalid OTLP: %v %s", err, payload)
	}
	if err := w.Close(); err != nil {
		t.Fatal(err)
	}
	<-done
	if _, err := w.OTLPJSON(); err == nil {
		t.Fatal("monitor survived close")
	}
	if _, err := testWorker(t, 1).Prometheus(); err == nil {
		t.Fatal("metrics enabled by default")
	}
}
