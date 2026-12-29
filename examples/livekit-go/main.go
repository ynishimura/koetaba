// Subscribe to LiveKit audio tracks and emit speech transitions as JSON lines.
package main

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"os"
	"os/signal"
	"sync"
	"syscall"
	"time"

	"github.com/go-logr/logr"
	"github.com/livekit/protocol/logger"
	lksdk "github.com/livekit/server-sdk-go/v2"
	"github.com/pion/webrtc/v4"
	"github.com/ynishimura/koetaba/integrations/livekit-go"
)

type event struct {
	Event  string   `json:"event"`
	Track  string   `json:"track,omitempty"`
	Score  *float32 `json:"score,omitempty"`
	Reason string   `json:"reason,omitempty"`
}

type call struct {
	sid   string
	track *livekitvad.Track
	pub   *lksdk.RemoteTrackPublication
}

// Track pointers identify subscriptions even when a SID is reused.
type message struct {
	track      *webrtc.TrackRemote
	pub        *lksdk.RemoteTrackPublication
	sequence   uint16
	timestamp  uint32
	at         time.Time
	connection event
	payload    []byte
	muted      *bool
	failedSID  string
	err        error
}

// Reconnect callbacks and RTP arrive from separate goroutines. Discard
// packets that were already waiting to enqueue when signaling resumed.
type mediaGate struct {
	paused    bool
	restarted bool // A new session replaces the one that was lost.
	resumed   time.Time
}

func (g *mediaGate) update(m message, active map[*webrtc.TrackRemote]*call) error {
	if m.connection.Event == "reconnected" {
		g.paused = false
		g.resumed = m.at
		return nil
	}
	g.paused = true
	g.restarted = g.restarted || m.connection.Reason == "room"
	for _, c := range active {
		// The SDK may resume with the same RTP source and sequence.
		// A full restart delivers separate unsubscribe/subscribe callbacks.
		if err := c.track.ResetAudio(); err != nil {
			return err
		}
	}
	return nil
}

func (g mediaGate) accepts(at time.Time) bool {
	return !g.paused && !at.Before(g.resumed)
}

// The SDK announces tracks once signaling joins a new session. If no media
// connects, it joins another session without announcing them again, and that
// one would have no subscriptions. Asking twice for a track is harmless.
func resubscribe(room *lksdk.Room) error {
	for _, p := range room.GetRemoteParticipants() {
		for _, pub := range p.TrackPublications() {
			remote, ok := pub.(*lksdk.RemoteTrackPublication)
			if !ok || pub.Kind() != lksdk.TrackKindAudio {
				continue
			}
			if err := remote.SetSubscribed(true); err != nil {
				return err
			}
		}
	}
	return nil
}

func send(ctx context.Context, ch chan<- message, m message) {
	select {
	case ch <- m:
	case <-ctx.Done():
	}
}

func readTrack(ctx context.Context, ch chan<- message, t *webrtc.TrackRemote) {
	defer send(ctx, ch, message{track: t})
	for ctx.Err() == nil {
		p, _, err := t.ReadRTP()
		if err != nil {
			return
		}
		if len(p.Payload) == 0 {
			continue
		}
		send(ctx, ch, message{
			track: t, sequence: p.SequenceNumber, timestamp: p.Timestamp,
			at: time.Now(), payload: p.Payload,
		})
	}
}

func roomCallbacks(ctx context.Context, ch chan<- message) *lksdk.RoomCallback {
	cb := lksdk.NewRoomCallback()
	notify := func(name, reason string) {
		send(ctx, ch, message{connection: event{Event: name, Reason: reason}, at: time.Now()})
	}
	cb.OnSignalReconnecting = func() { notify("reconnecting", "signal") }
	cb.OnReconnecting = func() { notify("reconnecting", "room") }
	cb.OnReconnected = func() { notify("reconnected", "") }
	cb.OnDisconnectedWithReason = func(reason lksdk.DisconnectionReason) {
		send(ctx, ch, message{err: fmt.Errorf("LiveKit disconnected: %s", reason)})
	}
	cb.OnTrackPublished = func(pub *lksdk.RemoteTrackPublication, _ *lksdk.RemoteParticipant) {
		if pub.Kind() == lksdk.TrackKindAudio {
			if err := pub.SetSubscribed(true); err != nil {
				send(ctx, ch, message{failedSID: pub.SID()})
			}
		}
	}
	cb.OnTrackSubscriptionFailed = func(sid string, _ *lksdk.RemoteParticipant) {
		send(ctx, ch, message{failedSID: sid})
	}
	mute := func(pub lksdk.TrackPublication, muted bool) {
		if t, ok := pub.Track().(*webrtc.TrackRemote); ok {
			send(ctx, ch, message{track: t, muted: &muted})
		}
	}
	cb.OnTrackMuted = func(pub lksdk.TrackPublication, _ lksdk.Participant) { mute(pub, true) }
	cb.OnTrackUnmuted = func(pub lksdk.TrackPublication, _ lksdk.Participant) { mute(pub, false) }
	cb.OnTrackSubscribed = func(t *webrtc.TrackRemote, p *lksdk.RemoteTrackPublication, _ *lksdk.RemoteParticipant) {
		if t.Kind() == webrtc.RTPCodecTypeAudio {
			send(ctx, ch, message{track: t, pub: p})
		}
	}
	cb.OnTrackUnsubscribed = func(t *webrtc.TrackRemote, _ *lksdk.RemoteTrackPublication, _ *lksdk.RemoteParticipant) {
		send(ctx, ch, message{track: t})
	}
	return cb
}

func reportSubscriptionFailure(out *json.Encoder, active map[*webrtc.TrackRemote]*call, sid string) error {
	// A delayed failure for an earlier attempt must not contradict a live subscription.
	for _, c := range active {
		if c.sid == sid {
			return nil
		}
	}
	return out.Encode(event{Event: "skipped", Track: sid, Reason: "subscription failed"})
}

func unsubscribe(pub *lksdk.RemoteTrackPublication, reason string) string {
	if err := pub.SetSubscribed(false); err != nil {
		return reason + " (unsubscribe request failed)"
	}
	return reason
}

func (c *call) setMuted(out *json.Encoder, muted bool) error {
	changed, err := c.track.SetMuted(muted)
	if err != nil || !changed {
		return err
	}
	state := "unmuted"
	if muted {
		state = "muted"
	}
	return out.Encode(event{Event: state, Track: c.sid})
}

func expireIdle(out *json.Encoder, active map[*webrtc.TrackRemote]*call, now time.Time) error {
	for _, c := range active {
		ended, err := c.track.Expire(now, 500*time.Millisecond)
		if err != nil {
			return err
		}
		if ended {
			if err := out.Encode(event{Event: "idle", Track: c.sid}); err != nil {
				return err
			}
		}
	}
	return nil
}

func gapEvent(sid, reason string) event {
	// Opus DTX can advance the media clock without losing a sequence
	// number. The adapter only surfaces this case if speech was active.
	if reason == "timestamp gap" {
		return event{Event: "idle", Track: sid}
	}
	return event{Event: "gap", Track: sid, Reason: reason}
}

func run(slots int, read func(context.Context, chan<- message, *webrtc.TrackRemote)) error {
	for _, name := range []string{"LIVEKIT_URL", "LIVEKIT_TOKEN", "KOETABA_LIBRARY", "ORT_LIBRARY", "SILERO_MODEL"} {
		if os.Getenv(name) == "" {
			return fmt.Errorf("set %s", name)
		}
	}
	detector, err := livekitvad.New(os.Getenv("ORT_LIBRARY"), os.Getenv("SILERO_MODEL"), slots)
	if err != nil {
		return err
	}
	defer detector.Close()
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer cancel()
	ch := make(chan message, 64)
	cb := roomCallbacks(ctx, ch)
	room, err := lksdk.ConnectToRoomWithToken(os.Getenv("LIVEKIT_URL"), os.Getenv("LIVEKIT_TOKEN"), cb, lksdk.WithAutoSubscribe(false))
	if err != nil {
		return err
	}
	var readers sync.WaitGroup
	active := make(map[*webrtc.TrackRemote]*call)
	defer func() {
		cancel()
		for t := range active {
			t.SetReadDeadline(time.Now())
		}
		room.Disconnect()
		readers.Wait()
	}()
	out := json.NewEncoder(os.Stdout)
	if err := out.Encode(event{Event: "ready"}); err != nil {
		return err
	}
	retire := func(t *webrtc.TrackRemote, reason string) error {
		c := active[t]
		delete(active, t)
		t.SetReadDeadline(time.Now())
		if err := c.track.Close(); err != nil {
			return err
		}
		return out.Encode(event{Event: "unsubscribed", Track: c.sid, Reason: reason})
	}
	var gate mediaGate
	tick := time.NewTicker(100 * time.Millisecond)
	defer tick.Stop()
	for {
		var m message
		select {
		case <-ctx.Done():
			return nil
		case now := <-tick.C:
			if gate.accepts(now) {
				if err := expireIdle(out, active, now); err != nil {
					return err
				}
			}
			continue
		case m = <-ch:
		}
		if m.err != nil {
			return m.err
		}
		t := m.track
		c := active[t]
		switch {
		case m.connection.Event != "":
			if err := gate.update(m, active); err != nil {
				return err
			}
			if err := out.Encode(m.connection); err != nil {
				return err
			}
			if gate.restarted && !gate.paused {
				gate.restarted = false
				if err := resubscribe(room); err != nil {
					return err
				}
			}
		case m.failedSID != "":
			if err := reportSubscriptionFailure(out, active, m.failedSID); err != nil {
				return err
			}
		case m.pub != nil:
			if c != nil || m.pub.TrackRemote() != t {
				break
			}
			sid := m.pub.SID()
			// A replacement can arrive before the old subscription's read loop exits.
			for previous, old := range active {
				if old.sid == sid {
					if err := retire(previous, ""); err != nil {
						return err
					}
					break
				}
			}
			track, err := detector.Open(sid, t.Codec().MimeType)
			if errors.Is(err, livekitvad.ErrCodec) || errors.Is(err, livekitvad.ErrLimit) {
				reason := unsubscribe(m.pub, err.Error())
				if err := out.Encode(event{Event: "skipped", Track: sid, Reason: reason}); err != nil {
					return err
				}
				break
			}
			if err != nil {
				return err
			}
			c = &call{sid: sid, track: track, pub: m.pub}
			active[t] = c
			if err := out.Encode(event{Event: "subscribed", Track: c.sid}); err != nil {
				return err
			}
			if err := c.setMuted(out, m.pub.IsMuted()); err != nil {
				return err
			}
			readers.Add(1)
			go func() { defer readers.Done(); read(ctx, ch, t) }()
		case c == nil:
			// Late packets or a second notification of a completed unsubscribe.
		case m.muted != nil:
			if err := c.setMuted(out, *m.muted); err != nil {
				return err
			}
		case m.payload == nil:
			if err := retire(t, ""); err != nil {
				return err
			}
		case gate.accepts(m.at):
			gap, err := c.track.SubmitRTPAt(m.sequence, m.timestamp, m.payload, m.at)
			if errors.Is(err, livekitvad.ErrOpus) {
				reason := unsubscribe(c.pub, livekitvad.ErrOpus.Error())
				if err := retire(t, reason); err != nil {
					return err
				}
			} else if err != nil {
				return err
			} else if gap != "" {
				if err := out.Encode(gapEvent(c.sid, gap)); err != nil {
					return err
				}
			}
		}
		if len(ch) > 0 && !detector.NeedsDrain() {
			continue
		}
		changes, err := detector.Drain()
		if err != nil {
			return err
		}
		for _, change := range changes {
			if err := out.Encode(event{Event: change.State, Track: change.SID, Score: &change.Score}); err != nil {
				return err
			}
		}
	}
}

func main() {
	// Avoid logging room and participant details on normal connections.
	lksdk.SetLogger(logger.LogRLogger(logr.Discard()))
	slots := flag.Int("slots", 8, "maximum simultaneous audio tracks")
	flag.Parse()
	if err := run(*slots, readTrack); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
