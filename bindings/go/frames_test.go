package koetaba

import (
	"bytes"
	"math"
	"testing"
)

func TestInterleavedPacketsAndReconnect(t *testing.T) {
	w := testWorker(t, 2)
	refs := [2]*Worker{testWorker(t, 1), testWorker(t, 1)}
	var pending [2][]byte
	var want []float32
	for packet := range 9 {
		if packet == 4 {
			// Slot 0 has 256 trailing bytes. Keep slot 1's 512 bytes and all unread scores.
			if err := w.ReplaceStream(0); err != nil {
				t.Fatal(err)
			}
			pending[0] = nil
			refs[0] = testWorker(t, 1)
		}
		for slot, size := range []int{320, 640} {
			frame := bytes.Repeat([]byte{byte(1 + slot + packet*11)}, size)
			pending[slot] = append(pending[slot], frame...)
			n, count, err := w.PushPCM(slot, uint64(len(want)), frame)
			clear(frame)
			if err != nil || n != size || count != len(pending[slot])/1024 {
				t.Fatalf("packet %d slot %d consumed %d bytes, %d windows: %v", packet, slot, n, count, err)
			}
			for len(pending[slot]) >= 1024 {
				token := uint64(len(want))
				if err := refs[slot].Submit(0, token, pending[slot][:1024]); err != nil {
					t.Fatal(err)
				}
				want = append(want, readScore(t, refs[slot], token))
				pending[slot] = pending[slot][1024:]
			}
		}
	}
	for token, ref := range want {
		got := readScore(t, w, uint64(token))
		if math.Abs(float64(got-ref)) > 1e-6 {
			t.Fatalf("token %d: got %g, want %g", token, got, ref)
		}
	}
}

func TestRetryPacketAfterRejection(t *testing.T) {
	w := testWorker(t, 2)
	for i := range MaxPending - 1 {
		if err := w.Submit(1, uint64(i), make([]byte, 1024)); err != nil {
			t.Fatal(err)
		}
	}
	clip := append(bytes.Repeat([]byte{0x7f}, 320), make([]byte, 1728)...)
	const first = MaxPending - 1
	if n, count, err := w.PushPCM(0, first, clip[:320]); n != 320 || count != 0 || err != nil {
		t.Fatalf("prefix: %d, %d, %v", n, count, err)
	}
	packet := clip[320:]
	if n, count, err := w.PushPCM(0, 0, packet); err != ErrDuplicateToken || n != 0 || count != 0 {
		t.Fatalf("duplicate token: %d, %d, %v", n, count, err)
	}
	n, count, err := w.PushPCM(0, first, packet)
	if err != ErrFull || n != 704 || count != 1 {
		t.Fatalf("full queue: %d, %d, %v", n, count, err)
	}
	readScore(t, w, 0)
	n, count, err = w.PushPCM(0, first+uint64(count), packet[n:])
	if err != nil || n != 1024 || count != 1 {
		t.Fatalf("retry: %d, %d, %v", n, count, err)
	}
	for i := 1; i < first; i++ {
		readScore(t, w, uint64(i))
	}
	ref := testWorker(t, 1)
	for i := range 2 {
		token := uint64(first + i)
		if err := ref.Submit(0, token, clip[1024*i:1024*(i+1)]); err != nil {
			t.Fatal(err)
		}
		if got, want := readScore(t, w, token), readScore(t, ref, token); math.Abs(float64(got-want)) > 1e-6 {
			t.Fatalf("token %d: got %g, want %g", token, got, want)
		}
	}
}

func TestPacketsRejectInvalidSlotsAndShutdown(t *testing.T) {
	w := testWorker(t, 1)
	pcm := make([]byte, 320)
	for _, index := range []int{-1, 1} {
		if n, count, err := w.PushPCM(index, 0, pcm); err != ErrInvalidStream || n != 0 || count != 0 {
			t.Fatalf("slot %d accepted a partial packet", index)
		}
	}
	if err := w.Close(); err != nil {
		t.Fatal(err)
	}
	if n, count, err := w.PushPCM(0, 0, pcm); err != ErrClosed || n != 0 || count != 0 {
		t.Fatal("accepted a partial packet after Close")
	}
}

func TestSubmitCannotOvertakePartialPacket(t *testing.T) {
	w := testWorker(t, 2)
	frame := bytes.Repeat([]byte{0xff, 0x7f}, 512)
	if n, count, err := w.PushPCM(0, 0, frame[:320]); n != 320 || count != 0 || err != nil {
		t.Fatalf("prefix: %d, %d, %v", n, count, err)
	}
	if err := w.Submit(0, 0, make([]byte, 1024)); err != ErrPartialFrame {
		t.Fatal("submitted a new window before the partial packet")
	}
	if err := w.Submit(1, 1, frame); err != nil {
		t.Fatal(err)
	}
	if n, count, err := w.PushPCM(0, 0, frame[320:]); n != 704 || count != 1 || err != nil {
		t.Fatalf("suffix: %d, %d, %v", n, count, err)
	}
	want := readScore(t, w, 1)
	if got := readScore(t, w, 0); math.Abs(float64(got-want)) > 1e-6 {
		t.Fatalf("rejection altered the first packet: %g vs %g", got, want)
	}
}
