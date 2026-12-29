// Package livekitvad accepts Opus packets from an application's own LiveKit
// subscriptions. It shares one Koetaba worker without reading from the room.
package livekitvad

import (
	"errors"
	"fmt"
	"os"
	"strings"
	"sync"
	"time"

	"github.com/ynishimura/koetaba/bindings/go"
)

var (
	ErrCodec = errors.New("expected Opus")
	ErrLimit = errors.New("track limit reached")
	ErrOpus  = errors.New("invalid Opus packet")
)

// Transition describes the initial state or a state change on one subscription.
type Transition struct {
	SID   string
	State string // "quiet" or "speech"
	Score float32
}

type worker interface {
	PushPCM(int, uint64, []byte) (int, int, error)
	Next() (*koetaba.Result, error)
	ReplaceStream(int) error
	Close() error
}

// Detector serializes operations on one worker. Use a single consumer for Drain.
type Detector struct {
	mu      sync.Mutex
	worker  worker
	free    []int
	tracks  map[string]*Track
	pending map[uint64]*Track
	next    uint64
}

// Track belongs to one subscription. Keep the original pointer until Close.
type Track struct {
	detector      *Detector
	sid           string
	slot          int
	decoder       *decoder
	firstToken    uint64
	last          uint16
	started       bool
	timed         bool
	lastTimestamp uint32
	packetTicks   uint32
	lastAudio     time.Time
	muted         bool
	state         string
}

// New loads KOETABA_LIBRARY and opens the runtime and model for up to slots tracks.
func New(runtime, model string, slots int) (*Detector, error) {
	return NewWithLibrary(os.Getenv("KOETABA_LIBRARY"), runtime, model, slots)
}

// NewWithLibrary accepts an explicit absolute path to the Koetaba library.
func NewWithLibrary(library, runtime, model string, slots int) (*Detector, error) {
	w, err := koetaba.NewWorkerWithLibrary(library, runtime, model, slots)
	if err != nil {
		return nil, err
	}
	return newDetector(w, slots), nil
}

func newDetector(w worker, slots int) *Detector {
	d := &Detector{
		worker:  w,
		free:    make([]int, slots),
		tracks:  make(map[string]*Track),
		pending: make(map[uint64]*Track),
	}
	for i := range d.free {
		d.free[i] = i
	}
	return d
}

// Open allocates fresh audio history for a publication SID and MIME type.
func (d *Detector) Open(sid, codec string) (*Track, error) {
	d.mu.Lock()
	defer d.mu.Unlock()
	switch {
	case d.worker == nil:
		return nil, koetaba.ErrClosed
	case !strings.EqualFold(codec, "audio/opus"):
		return nil, ErrCodec
	case sid == "" || d.tracks[sid] != nil:
		return nil, errors.New("expected a unique nonempty track SID")
	case len(d.free) == 0:
		return nil, ErrLimit
	}
	decoder, err := newDecoder()
	if err != nil {
		return nil, err
	}
	t := &Track{detector: d, sid: sid, slot: d.free[len(d.free)-1], decoder: decoder}
	d.free = d.free[:len(d.free)-1]
	d.tracks[sid] = t
	return t, nil
}

// An Opus packet holds up to 120 ms. With a partial window that can produce
// four complete 32 ms windows. Reserve the full space before decoding.
const maxWindows = 4

// NeedsDrain reports whether the next packet could exceed the queue limit.
func (d *Detector) NeedsDrain() bool {
	d.mu.Lock()
	defer d.mu.Unlock()
	return len(d.pending) > koetaba.MaxPending-maxWindows
}

// SetMuted forwards an explicit publication mute or unmute. A change to
// muted ends speech immediately and discards buffered audio and scores.
// The subscription keeps its slot and sequence across both transitions.
func (t *Track) SetMuted(muted bool) (bool, error) {
	d := t.detector
	d.mu.Lock()
	defer d.mu.Unlock()
	if d.tracks[t.sid] != t {
		return false, koetaba.ErrClosed
	}
	if t.muted == muted {
		return false, nil
	}
	if muted {
		if err := t.resetAudioLocked(); err != nil {
			return false, err
		}
	}
	t.muted = muted
	return true, nil
}

func (t *Track) resetAudioLocked() error {
	d := t.detector
	if err := d.worker.ReplaceStream(t.slot); err != nil {
		return err
	}
	// Tokens are issued sequentially under d.mu. Drain still owes the
	// worker a read for each older token, even after multiple resets.
	t.firstToken = d.next
	t.state, t.timed = "", false
	if err := t.decoder.reset(); err != nil {
		return fmt.Errorf("%w: reset: %v", ErrOpus, err)
	}
	return nil
}

// Reset starts a new RTP source after the old reader has stopped. It discards
// previous sequence and media state, retaining only subscription and mute.
func (t *Track) Reset() error {
	return t.reset(false)
}

// ResetAudio clears buffered PCM, model state and pending transitions after
// a signaling pause. Keep the sequence guard for the same RTP source.
func (t *Track) ResetAudio() error {
	return t.reset(true)
}

func (t *Track) reset(keepSequence bool) error {
	d := t.detector
	d.mu.Lock()
	defer d.mu.Unlock()
	if d.tracks[t.sid] != t {
		return koetaba.ErrClosed
	}
	if err := t.resetAudioLocked(); err != nil {
		return err
	}
	if !keepSequence {
		t.started = false
	}
	return nil
}

// Expire discards stale media once after an interval without audio. It returns
// true only when ending reported speech. Use the same clock as SubmitRTPAt.
func (t *Track) Expire(now time.Time, idle time.Duration) (bool, error) {
	d := t.detector
	d.mu.Lock()
	defer d.mu.Unlock()
	if d.tracks[t.sid] != t {
		return false, koetaba.ErrClosed
	}
	if idle <= 0 {
		return false, errors.New("idle duration must be positive")
	}
	if !t.timed || now.Sub(t.lastAudio) < idle {
		return false, nil
	}
	return t.pauseLocked()
}

func (t *Track) pauseLocked() (bool, error) {
	state := t.state
	if err := t.resetAudioLocked(); err != nil {
		return false, err
	}
	if state == "quiet" {
		t.state = state // No speech ended. Suppress a duplicate quiet event.
	}
	return state == "speech", nil
}

// SubmitRTP decodes one RTP payload synchronously and borrows it only for
// this call. Empty, duplicate and late packets are ignored. On koetaba.ErrFull,
// drain the detector and retry the same packet. Preserve order within a track.
func (t *Track) SubmitRTP(sequence uint16, payload []byte) error {
	_, err := t.submit(sequence, 0, payload, time.Time{}, false)
	return err
}

// SubmitRTPAt additionally tracks the Opus RTP clock (48 kHz) and packet
// arrival. A nonempty reason signals a media reset before this packet.
// End earlier speech on a reset, then consume new state through Drain.
func (t *Track) SubmitRTPAt(sequence uint16, timestamp uint32, payload []byte, arrival time.Time) (reason string, err error) {
	return t.submit(sequence, timestamp, payload, arrival, true)
}

func (t *Track) submit(sequence uint16, timestamp uint32, payload []byte, arrival time.Time, timed bool) (string, error) {
	d := t.detector
	d.mu.Lock()
	defer d.mu.Unlock()
	if d.tracks[t.sid] != t {
		return "", koetaba.ErrClosed
	}
	if len(payload) == 0 || (t.started && int16(sequence-t.last) <= 0) {
		return "", nil
	}
	// LiveKit may repeat the last timestamp as mute padding begins. Advance
	// the sequence guard without decoding twice or extending the idle timer.
	tracking := timed && t.timed
	elapsed := timestamp - t.lastTimestamp
	if t.muted || (timed && isDTX(payload)) || (tracking && elapsed == 0) {
		t.started, t.last = true, sequence
		return "", nil
	}
	if len(d.pending) > koetaba.MaxPending-maxWindows {
		return "", koetaba.ErrFull
	}
	var reason string
	// Missing sequence numbers can be padding when the media time is
	// continuous. Use the previous decoded duration, even across wrap.
	mediaGap := tracking && elapsed != t.packetTicks
	if (mediaGap || (!timed && t.started)) && sequence != t.last+1 {
		if err := t.resetAudioLocked(); err != nil {
			return "", err
		}
		reason = "packet loss"
	} else if tracking && elapsed >= 2*t.packetTicks {
		// With contiguous sequences, allow sub-packet clock adjustments
		// during mute padding. A whole missing packet can indicate DTX.
		ended, err := t.pauseLocked()
		if err != nil {
			return "", err
		}
		if ended {
			reason = "timestamp gap"
		}
	}
	pcm, err := t.decoder.decode(payload)
	if err != nil {
		return "", fmt.Errorf("%w: %v", ErrOpus, err)
	}
	t.started, t.last = true, sequence
	t.timed, t.lastAudio = timed, arrival
	t.lastTimestamp = timestamp
	t.packetTicks = uint32(len(pcm)/2) * 3 // 16 kHz PCM to 48 kHz RTP.
	_, count, err := d.worker.PushPCM(t.slot, d.next, pcm)
	for range count {
		d.pending[d.next] = t
		d.next++
	}
	return reason, err
}

// Drain waits for submitted windows across all tracks and returns only
// transitions. Call it after a packet or batch, including during quiet periods.
func (d *Detector) Drain() ([]Transition, error) {
	d.mu.Lock()
	defer d.mu.Unlock()
	if d.worker == nil {
		return nil, koetaba.ErrClosed
	}
	var events []Transition
	for len(d.pending) > 0 {
		r, err := d.worker.Next()
		if err != nil {
			return events, err
		}
		t := d.pending[r.Token]
		delete(d.pending, r.Token)
		if t == nil || d.tracks[t.sid] != t || r.Token < t.firstToken {
			continue
		}
		if r.Err != nil {
			return events, r.Err
		}
		threshold := float32(0.65)
		if t.state == "speech" {
			threshold = 0.35
		}
		state := "quiet"
		if r.Score >= threshold {
			state = "speech"
		}
		if t.state != state {
			t.state = state
			events = append(events, Transition{SID: t.sid, State: state, Score: r.Score})
		}
	}
	return events, nil
}

// Close retires this subscription. Its late packets and pending scores cannot
// affect a replacement, even when the SID is reused.
func (t *Track) Close() error {
	d := t.detector
	d.mu.Lock()
	defer d.mu.Unlock()
	if d.tracks[t.sid] != t {
		return nil
	}
	delete(d.tracks, t.sid)
	t.decoder.close()
	if err := d.worker.ReplaceStream(t.slot); err != nil {
		return err
	}
	d.free = append(d.free, t.slot)
	return nil
}

// Close discards unread results and closes the detector and all its tracks.
// The application still owns the LiveKit room and RTP readers.
func (d *Detector) Close() error {
	d.mu.Lock()
	defer d.mu.Unlock()
	if d.worker == nil {
		return nil
	}
	for _, t := range d.tracks {
		t.decoder.close()
	}
	err := d.worker.Close()
	d.worker = nil
	d.pending = nil
	d.tracks = nil
	return err
}
