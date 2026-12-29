package livekitvad

import (
	"bytes"
	"errors"
	"os"
	"sync"
	"testing"
	"time"

	"github.com/ynishimura/koetaba/bindings/go"
)

var silence = []byte{0xf8, 0xff, 0xfe} // One 20 ms Opus silence packet.

type fakeWorker struct {
	slots  []int
	scores []koetaba.Result
	closed int
}

func (w *fakeWorker) PushPCM(slot int, token uint64, pcm []byte) (int, int, error) {
	if len(pcm) != 640 || !bytes.Equal(pcm, make([]byte, 640)) {
		return 0, 0, errors.New("expected 320 silent samples")
	}
	w.slots = append(w.slots, slot)
	w.scores = append(w.scores, koetaba.Result{Token: token, Score: 0.9})
	return len(pcm), 1, nil
}
func (w *fakeWorker) Next() (*koetaba.Result, error) {
	r := w.scores[0]
	w.scores = w.scores[1:]
	return &r, nil
}
func (w *fakeWorker) ReplaceStream(int) error { return nil }
func (w *fakeWorker) Close() error            { w.closed++; return nil }

func open(t *testing.T, d *Detector, sid string) *Track {
	t.Helper()
	track, err := d.Open(sid, "audio/opus")
	if err != nil {
		t.Fatal(err)
	}
	return track
}

func TestInterleavedSubscriptions(t *testing.T) {
	w := &fakeWorker{}
	d := newDetector(w, 2)
	defer d.Close()
	if _, err := d.Open("other", "audio/PCMU"); !errors.Is(err, ErrCodec) {
		t.Fatalf("unsupported codec: %v", err)
	}
	a, b := open(t, d, "voice"), open(t, d, "quiet")
	if _, err := d.Open("third", "audio/OPUS"); !errors.Is(err, ErrLimit) {
		t.Fatalf("extra track: %v", err)
	}
	for _, seq := range []uint16{65535, 65535, 65534, 0} {
		if err := a.SubmitRTP(seq, silence); err != nil {
			t.Fatal(err)
		}
	}
	if err := b.SubmitRTP(1, nil); err != nil {
		t.Fatal(err)
	}
	if err := b.SubmitRTP(1, silence); err != nil {
		t.Fatal(err)
	}
	if len(w.slots) != 3 || w.slots[0] != w.slots[1] || w.slots[0] == w.slots[2] {
		t.Fatalf("wrong streams %v", w.slots)
	}
	w.scores[1].Score = 0.4
	w.scores[2].Score = 0.2
	events, err := d.Drain()
	if err != nil || len(events) != 2 || events[0].SID != "voice" || events[0].State != "speech" || events[1].SID != "quiet" || events[1].State != "quiet" {
		t.Fatalf("events=%v error=%v", events, err)
	}
	if err := a.SubmitRTP(1, silence); err != nil {
		t.Fatal(err)
	}
	w.scores[0].Score = 0.3
	events, err = d.Drain()
	if err != nil || len(events) != 1 || events[0].State != "quiet" {
		t.Fatalf("release threshold: %v %v", events, err)
	}
}

func TestLateResultAndRemovalCannotAffectReplacement(t *testing.T) {
	w := &fakeWorker{}
	d := newDetector(w, 1)
	old := open(t, d, "same")
	if err := old.SubmitRTP(12, silence); err != nil {
		t.Fatal(err)
	}
	if err := old.Close(); err != nil {
		t.Fatal(err)
	}
	fresh := open(t, d, "same")
	if err := old.Close(); err != nil {
		t.Fatal(err)
	}
	if err := old.SubmitRTP(13, silence); !errors.Is(err, koetaba.ErrClosed) {
		t.Fatalf("old handle: %v", err)
	}
	if err := fresh.SubmitRTP(1, []byte{0xff}); !errors.Is(err, ErrOpus) {
		t.Fatalf("malformed packet: %v", err)
	}
	if err := fresh.SubmitRTP(1, silence); err != nil {
		t.Fatal(err)
	}
	w.scores[1].Score = 0.2
	events, err := d.Drain()
	if err != nil || len(events) != 1 || events[0].State != "quiet" {
		t.Fatalf("stale result: %v %v", events, err)
	}
	for range 2 {
		if err := d.Close(); err != nil {
			t.Fatal(err)
		}
	}
	if w.closed != 1 {
		t.Fatal("worker closed more than once")
	}
	if err := fresh.SubmitRTP(2, silence); !errors.Is(err, koetaba.ErrClosed) {
		t.Fatalf("after close: %v", err)
	}
	if err := fresh.Close(); err != nil {
		t.Fatal(err)
	}
}

func TestDecodeOpusSilence(t *testing.T) {
	d, err := newDecoder()
	if err != nil {
		t.Fatal(err)
	}
	defer d.close()
	// One 20 ms Opus silence packet, decoded at 16 kHz mono.
	pcm, err := d.decode([]byte{0xf8, 0xff, 0xfe})
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(pcm, make([]byte, 640)) {
		t.Fatalf("expected 320 silent samples, got %d bytes", len(pcm))
	}
	if _, err = d.decode([]byte{0xff}); err == nil {
		t.Fatal("accepted malformed Opus")
	}
}

func TestQueueFullDoesNotAdvanceSequence(t *testing.T) {
	w := &fakeWorker{}
	d := newDetector(w, 1)
	defer d.Close()
	track := open(t, d, "packets")
	var seq uint16
	for !d.NeedsDrain() {
		if err := track.SubmitRTP(seq, silence); err != nil {
			t.Fatal(err)
		}
		seq++
	}
	if err := track.SubmitRTP(seq, silence); !errors.Is(err, koetaba.ErrFull) {
		t.Fatalf("queue full: %v", err)
	}
	if _, err := d.Drain(); err != nil {
		t.Fatal(err)
	}
	if err := track.SubmitRTP(seq, silence); err != nil {
		t.Fatal(err)
	}
	if len(w.slots) != int(seq)+1 {
		t.Fatal("retry lost or double-submitted")
	}
}

func TestRealSharedWorker(t *testing.T) {
	lib, runtime, model := os.Getenv("KOETABA_LIBRARY"), os.Getenv("ORT_LIBRARY"), os.Getenv("SILERO_MODEL")
	if lib == "" || runtime == "" || model == "" {
		t.Skip("set KOETABA_LIBRARY, ORT_LIBRARY and SILERO_MODEL for native inference")
	}
	d, err := NewWithLibrary(lib, runtime, model, 2)
	if err != nil {
		t.Fatal(err)
	}
	defer d.Close()
	var wg sync.WaitGroup
	for _, sid := range []string{"a", "b"} {
		track := open(t, d, sid)
		wg.Add(1)
		go func() {
			defer wg.Done()
			for seq := range uint16(2) {
				if err := track.SubmitRTP(seq, silence); err != nil {
					t.Error(err)
					return
				}
			}
		}()
	}
	wg.Wait()
	events, err := d.Drain()
	if err != nil || len(events) != 2 || events[0].SID == events[1].SID {
		t.Fatalf("expected two streams: %v %v", events, err)
	}
	for _, v := range events {
		if v.State != "quiet" || v.Score < 0 || v.Score >= 0.1 {
			t.Errorf("bad silence score: %+v", v)
		}
	}
	// Add 20 ms to the 8 ms left after the first window. Unmuting must
	// need another full 32 ms before it can report a fresh initial state.
	a := d.tracks["a"]
	if err := a.SubmitRTP(2, silence); err != nil {
		t.Fatal(err)
	}
	for _, muted := range []bool{true, false} {
		if changed, err := a.SetMuted(muted); err != nil || !changed {
			t.Fatalf("SetMuted(%v): %v %v", muted, changed, err)
		}
	}
	for idx, seq := range []uint16{3, 4} {
		if err := a.SubmitRTP(seq, silence); err != nil {
			t.Fatal(err)
		}
		if got, err := d.Drain(); err != nil || len(got) != idx {
			t.Fatalf("after unmute packet %d: %v %v", seq, got, err)
		}
	}
	// A missing packet must not let 8 ms of old PCM advance the new stream.
	for i, seq := range []uint16{5, 7, 8} {
		reason, err := a.SubmitRTPAt(seq, uint32(seq)*960, silence, time.Time{})
		if err != nil || (reason == "packet loss") != (i == 1) {
			t.Fatalf("gap at %d: %q %v", seq, reason, err)
		}
		got, err := d.Drain()
		if err != nil || (i != 2 && len(got) != 0) ||
			(i == 2 && (len(got) != 1 || got[0].State != "quiet" || got[0].Score != events[0].Score)) {
			t.Fatalf("fresh after gap at %d: %v %v", seq, got, err)
		}
	}
}

func TestMediaContinuity(t *testing.T) {
	w := &fakeWorker{}
	d := newDetector(w, 2)
	defer d.Close()
	a, b := open(t, d, "a"), open(t, d, "b")
	if err := b.SubmitRTP(1, silence); err != nil {
		t.Fatal(err)
	}
	for _, step := range []struct {
		seq    uint16
		ts     uint32
		reason string
	}{
		{65535, 1<<32 - 960, ""},
		{0, 0, ""},                           // Both clocks wrap.
		{0, 0, ""}, {65535, 1<<32 - 960, ""}, // Duplicate and late.
		{2, 1920, "packet loss"},
		{1, 960, ""},               // Late after the loss.
		{3, 1920 + 9600, ""},       // Sender pause with no reported speech yet.
		{5, 1920 + 9600 + 960, ""}, // Missing padding sequence, uninterrupted audio.
	} {
		got, err := a.SubmitRTPAt(step.seq, step.ts, silence, time.Time{})
		if err != nil || got != step.reason {
			t.Fatalf("step %+v: %q %v", step, got, err)
		}
	}
	if len(w.scores) != 6 {
		t.Fatalf("processed duplicate or late packets: %d", len(w.scores))
	}
	w.scores[4].Score = 0.4
	w.scores[5].Score = 0.4
	changes, err := d.Drain()
	if err != nil || len(changes) != 2 || changes[0].SID != "b" || changes[1].SID != "a" || changes[1].State != "quiet" {
		t.Fatalf("stale scores after gap: %v %v", changes, err)
	}
}

func TestMutePaddingDoesNotPreemptMute(t *testing.T) {
	w := &fakeWorker{}
	d := newDetector(w, 1)
	defer d.Close()
	a := open(t, d, "voice")
	// LiveKit 1.14.1 can send blank frames before the mute callback.
	// Replay observed timestamp deltas with a wrap on the second blank.
	ts := uint32(1<<32 - 960)
	for i, delta := range []uint32{0, 0, 1597, 963, 962, 961} {
		ts += delta
		if reason, err := a.SubmitRTPAt(uint16(i), ts, silence, time.Time{}); err != nil || reason != "" {
			t.Fatalf("packet %d, delta %d: %q %v", i, delta, reason, err)
		}
		changes, err := d.Drain()
		if err != nil || (i == 0 && len(changes) != 1) || (i > 0 && len(changes) != 0) {
			t.Fatalf("packet %d: %v %v", i, changes, err)
		}
	}
	if len(w.slots) != 5 {
		t.Fatalf("replayed repeated media timestamp: %d frames", len(w.slots))
	}
	if changed, err := a.SetMuted(true); err != nil || !changed {
		t.Fatalf("mute: %v %v", changed, err)
	}
}

func TestStartupDTXDoesNotReportLoss(t *testing.T) {
	w := &fakeWorker{}
	d := newDetector(w, 1)
	defer d.Close()
	a := open(t, d, "voice")
	start := time.Time{}
	// DTX can transmit sparse comfort noise, with consecutive sequence
	// numbers and discontinuous media time but no packet loss.
	for i := range 4 {
		reason, err := a.SubmitRTPAt(uint16(i), uint32(i*19200), silence, start.Add(time.Duration(i)*400*time.Millisecond))
		if err != nil || reason != "" {
			t.Fatalf("startup gap at packet %d: %q %v", i, reason, err)
		}
		if i < 3 {
			w.scores[0].Score = 0.1
		}
		events, err := d.Drain()
		if err != nil || (i == 0 && (len(events) != 1 || events[0].State != "quiet")) ||
			(i > 0 && i < 3 && len(events) != 0) ||
			(i == 3 && (len(events) != 1 || events[0].State != "speech")) {
			t.Fatalf("startup state at packet %d: %v %v", i, events, err)
		}
	}
	// A sparse comfort frame while speaking ends speech once. It does
	// not imply network loss or require a later idle timer to fire.
	reason, err := a.SubmitRTPAt(4, 4*19200, silence, start.Add(1600*time.Millisecond))
	if err != nil || reason != "timestamp gap" {
		t.Fatalf("expected sender pause: %q %v", reason, err)
	}
	w.scores[0].Score = 0.4
	if changes, err := d.Drain(); err != nil || len(changes) != 1 || changes[0].State != "quiet" {
		t.Fatalf("fresh state after sender pause: %v %v", changes, err)
	}
	if ended, err := a.Expire(start.Add(3*time.Second), time.Second); err != nil || ended {
		t.Fatalf("speech ended twice: %t %v", ended, err)
	}
}

func TestSparseDTXAndRecovery(t *testing.T) {
	w := &fakeWorker{}
	d := newDetector(w, 1)
	defer d.Close()
	a := open(t, d, "voice")
	start := time.Time{}
	if _, err := a.SubmitRTPAt(10, 0, silence, start); err != nil {
		t.Fatal(err)
	}
	if changes, err := d.Drain(); err != nil || len(changes) != 1 || changes[0].State != "speech" {
		t.Fatalf("initial speech: %v %v", changes, err)
	}
	for i, step := range []struct {
		sequence uint16
		payload  []byte
	}{
		{11, []byte{0xf8}},
		{12, []byte{0xf8, 0xff}},
		{13, nil},
		{10, silence},
	} {
		// Empty, DTX and retransmitted payloads do not count as new media.
		at := start.Add(time.Duration(i+1) * 100 * time.Millisecond)
		if reason, err := a.SubmitRTPAt(step.sequence, uint32(i+1)*4800, step.payload, at); err != nil || reason != "" {
			t.Fatalf("inactive packet %d: %q %v", i, reason, err)
		}
	}
	for _, ms := range []int{499, 500, 501} {
		ended, err := a.Expire(start.Add(time.Duration(ms)*time.Millisecond), 500*time.Millisecond)
		if err != nil || ended != (ms == 500) {
			t.Fatalf("expiry at %d: %t %v", ms, ended, err)
		}
	}
	if len(w.slots) != 1 {
		t.Fatal("DTX was scored as speech")
	}
	if reason, err := a.SubmitRTPAt(14, 48000, silence, start.Add(time.Second)); err != nil || reason != "" {
		t.Fatalf("resume: %q %v", reason, err)
	}
	w.scores[0].Score = 0.45
	if got, err := d.Drain(); err != nil || len(got) != 1 || got[0].State != "quiet" {
		t.Fatalf("expected fresh state: %v %v", got, err)
	}
}

func TestExpiryDiscardsOnlyStaleMedia(t *testing.T) {
	w := &fakeWorker{}
	d := newDetector(w, 2)
	defer d.Close()
	a, b := open(t, d, "idle"), open(t, d, "live")
	start := time.Time{}
	if _, err := a.SubmitRTPAt(4, 0, silence, start); err != nil {
		t.Fatal(err)
	}
	w.scores[0].Score = 0.12
	if changes, err := d.Drain(); err != nil || len(changes) != 1 || changes[0].State != "quiet" {
		t.Fatalf("initial quiet: %v %v", changes, err)
	}
	for _, track := range []*Track{a, b} {
		if _, err := track.SubmitRTPAt(5, 960, silence, start.Add(20*time.Millisecond)); err != nil {
			t.Fatal(err)
		}
	}
	if ended, err := a.Expire(start.Add(time.Second), time.Second/2); err != nil || ended {
		t.Fatalf("quiet track ended speech: %t %v", ended, err)
	}
	if reason, err := a.SubmitRTPAt(8, 48000, silence, start.Add(time.Second)); err != nil || reason != "" {
		t.Fatalf("resumed after expiry: %q %v", reason, err)
	}
	w.scores[2].Score = 0.12
	if changes, err := d.Drain(); err != nil || len(changes) != 1 || changes[0].SID != "live" {
		t.Fatalf("expired or duplicate event: %v %v", changes, err)
	}
	if _, err := a.SubmitRTPAt(9, 48960, []byte{0xff}, start.Add(time.Second)); !errors.Is(err, ErrOpus) {
		t.Fatalf("malformed packet treated as DTX: %v", err)
	}
}

func TestResetStartsNewRTPSource(t *testing.T) {
	w := &fakeWorker{}
	d := newDetector(w, 1)
	defer d.Close()
	a := open(t, d, "old")
	if _, err := a.SubmitRTPAt(8000, 5000, silence, time.Time{}); err != nil {
		t.Fatal(err)
	}
	if err := a.Reset(); err != nil {
		t.Fatal(err)
	}
	if reason, err := a.SubmitRTPAt(1, 0, silence, time.Time{}); err != nil || reason != "" || len(w.scores) != 2 {
		t.Fatalf("new source: %q %v", reason, err)
	}
	w.scores[1].Score = 0.1
	if changes, err := d.Drain(); err != nil || len(changes) != 1 || changes[0].State != "quiet" {
		t.Fatalf("old source leaked: %v %v", changes, err)
	}
}

func TestResetAudioRetainsSequenceAcrossSignalingReconnect(t *testing.T) {
	w := &fakeWorker{}
	d := newDetector(w, 1)
	defer d.Close()
	a := open(t, d, "retained")
	if _, err := a.SubmitRTPAt(30, 0, silence, time.Time{}); err != nil {
		t.Fatal(err)
	}
	if err := a.ResetAudio(); err != nil {
		t.Fatal(err)
	}
	for _, seq := range []uint16{29, 30} {
		if _, err := a.SubmitRTPAt(seq, 0, []byte{0xff}, time.Time{}); err != nil {
			t.Fatalf("decoded pre-reconnect packet: %v", err)
		}
	}
	if reason, err := a.SubmitRTPAt(50, 24000, silence, time.Time{}); err != nil || reason != "" || len(w.scores) != 2 {
		t.Fatalf("first valid packet: %q %v", reason, err)
	}
	w.scores[1].Score = 0.1
	if changes, err := d.Drain(); err != nil || len(changes) != 1 || changes[0].State != "quiet" {
		t.Fatalf("old source leaked: %v %v", changes, err)
	}
}

func TestReconnectReusesDecoderWithFreshHistory(t *testing.T) {
	d := newDetector(&fakeWorker{}, 1)
	defer d.Close()
	a := open(t, d, "retained")
	// A synthetic CELT packet leaves nonzero prediction history.
	packet := []byte{0xf8, 0x12, 0x34, 0x56, 0x78}
	first, err := a.decoder.decode(packet)
	if err != nil {
		t.Fatal(err)
	}
	want := bytes.Clone(first)
	if next, err := a.decoder.decode(packet); err != nil || bytes.Equal(next, want) {
		t.Fatalf("test packet did not exercise decoder history: %v", err)
	}
	dec, handle := a.decoder, a.decoder.handle
	for _, reset := range []func() error{a.ResetAudio, a.Reset} {
		if err := reset(); err != nil {
			t.Fatal(err)
		}
		if a.decoder != dec || a.decoder.handle != handle {
			t.Fatal("reconnect allocated a new Opus decoder")
		}
		if got, err := a.decoder.decode(packet); err != nil || !bytes.Equal(got, want) {
			t.Fatalf("prediction carried over from the old source: %v", err)
		}
	}
}

func TestRepeatedResetIgnoresOnlyOldScores(t *testing.T) {
	w := &fakeWorker{}
	d := newDetector(w, 2)
	defer d.Close()
	a, b := open(t, d, "rejoining"), open(t, d, "other")
	for i, track := range []*Track{a, b, a, a} {
		if i >= 2 {
			if err := a.ResetAudio(); err != nil {
				t.Fatal(err)
			}
		}
		if err := track.SubmitRTP(uint16(i), silence); err != nil {
			t.Fatal(err)
		}
	}
	w.scores[0].Err = errors.New("retired result")
	w.scores[3].Score = 0.1
	events, err := d.Drain()
	if err != nil || len(events) != 2 || events[0].SID != b.sid || events[1].SID != a.sid || events[1].State != "quiet" {
		t.Fatalf("crossed a reset boundary: %v %v", events, err)
	}
}

func BenchmarkTrackResetAudio(b *testing.B) {
	w := &fakeWorker{}
	d := newDetector(w, 1)
	defer d.Close()
	a, err := d.Open("voice", "audio/opus")
	if err != nil {
		b.Fatal(err)
	}
	for seq := uint16(0); !d.NeedsDrain(); seq++ {
		if err := a.SubmitRTP(seq, silence); err != nil {
			b.Fatal(err)
		}
	}
	b.ReportAllocs()
	for b.Loop() {
		if err := a.ResetAudio(); err != nil {
			b.Fatal(err)
		}
	}
}

func TestMuteEndsSpeechAndRetiresQueuedScores(t *testing.T) {
	w := &fakeWorker{}
	d := newDetector(w, 2)
	defer d.Close()
	a, b := open(t, d, "voice"), open(t, d, "other")
	if err := a.SubmitRTP(9, silence); err != nil {
		t.Fatal(err)
	}
	changes, err := d.Drain()
	if err != nil || len(changes) != 1 || changes[0].State != "speech" {
		t.Fatalf("speech: %v %v", changes, err)
	}
	if err := a.SubmitRTP(10, silence); err != nil {
		t.Fatal(err)
	}
	if err := b.SubmitRTP(10, silence); err != nil {
		t.Fatal(err)
	}
	changed, err := a.SetMuted(true)
	if err != nil || !changed {
		t.Fatalf("mute: %v %v", changed, err)
	}
	if changed, err := a.SetMuted(true); err != nil || changed {
		t.Fatalf("repeat mute: %v %v", changed, err)
	}
	if err := a.SubmitRTP(12, []byte{0xff}); err != nil {
		t.Fatalf("decoded while muted: %v", err)
	}
	changed, err = a.SetMuted(false)
	if err != nil || !changed {
		t.Fatalf("unmute: %v %v", changed, err)
	}
	if err := a.SubmitRTP(11, []byte{0xff}); err != nil {
		t.Fatalf("decoded late RTP: %v", err)
	}
	if err := a.SubmitRTP(13, silence); err != nil {
		t.Fatal(err)
	}
	w.scores[2].Score = 0.45
	changes, err = d.Drain()
	if err != nil || len(changes) != 2 || changes[0].SID != "other" || changes[1].SID != "voice" || changes[1].State != "quiet" {
		t.Fatalf("after unmute: %v %v", changes, err)
	}
}
