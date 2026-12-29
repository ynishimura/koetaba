package main

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"flag"
	"net/url"
	"os"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/go-logr/logr"
	"github.com/livekit/protocol/logger"
	lksdk "github.com/livekit/server-sdk-go/v2"
	"github.com/pion/webrtc/v4"
	"github.com/ynishimura/koetaba/integrations/livekit-go"
)

func TestServerDisconnectIsAnError(t *testing.T) {
	ctx := t.Context()
	ch := make(chan message, 1)
	cb := roomCallbacks(ctx, ch)
	cb.OnDisconnected()
	cb.OnDisconnectedWithReason(lksdk.ParticipantRemoved)
	if ctx.Err() != nil {
		t.Fatal("server disconnect treated as local shutdown")
	}
	select {
	case m := <-ch:
		if m.err == nil || !strings.Contains(m.err.Error(), string(lksdk.ParticipantRemoved)) {
			t.Fatalf("missing disconnect reason: %v", m.err)
		}
	default:
		t.Fatal("no error for server disconnect")
	}
}

func TestMediaInterruptions(t *testing.T) {
	if got := gapEvent("dtx", "timestamp gap"); got != (event{Event: "idle", Track: "dtx"}) {
		t.Fatalf("DTX was reported as loss: %+v", got)
	}
	if got := gapEvent("loss", "packet loss"); got != (event{Event: "gap", Track: "loss", Reason: "packet loss"}) {
		t.Fatalf("missing packet loss event: %+v", got)
	}
}

func TestRecoveryCallbacks(t *testing.T) {
	ch := make(chan message, 1)
	cb := roomCallbacks(t.Context(), ch)
	var gate mediaGate
	initial := time.Now().Add(-time.Second)
	if !gate.accepts(initial) {
		t.Fatal("blocked a packet before the first disruption")
	}
	for _, step := range []struct {
		notify func()
		want   event
	}{
		{cb.OnSignalReconnecting, event{Event: "reconnecting", Reason: "signal"}},
		{cb.OnReconnecting, event{Event: "reconnecting", Reason: "room"}},
		{cb.OnReconnected, event{Event: "reconnected"}},
	} {
		step.notify()
		select {
		case m := <-ch:
			if m.err != nil || m.connection != step.want {
				t.Fatalf("wrong room event: %v %v", m.connection, m.err)
			}
			if err := gate.update(m, nil); err != nil {
				t.Fatal(err)
			}
			if gate.accepts(initial) || gate.accepts(m.at.Add(time.Second)) != (m.connection.Event == "reconnected") {
				t.Fatalf("incorrect packet admission after %v", m.connection)
			}
		default:
			t.Fatal("lost reconnect notification")
		}
	}
}

func TestResumeDiscardsPendingAudioAndRejectsLatePackets(t *testing.T) {
	runtime, model := os.Getenv("ORT_LIBRARY"), os.Getenv("SILERO_MODEL")
	if runtime == "" || model == "" || os.Getenv("KOETABA_LIBRARY") == "" {
		t.Skip("requires the native library and assets")
	}
	d, err := livekitvad.New(runtime, model, 1)
	if err != nil {
		t.Fatal(err)
	}
	defer d.Close()
	track, err := d.Open("voice", "audio/opus")
	if err != nil {
		t.Fatal(err)
	}
	sendSilence := func(seq uint16) {
		t.Helper()
		// One 20 ms Opus silence packet.
		if gap, err := track.SubmitRTPAt(seq, uint32(seq)*960, []byte{0xf8, 0xff, 0xfe}, time.Now()); err != nil || gap != "" {
			t.Fatalf("unexpected gap %q or error %v", gap, err)
		}
	}
	sendSilence(10)
	sendSilence(11)
	var gate mediaGate
	active := map[*webrtc.TrackRemote]*call{new(webrtc.TrackRemote): {track: track}}
	ch := make(chan message, 2)
	cb := roomCallbacks(t.Context(), ch)
	cb.OnSignalReconnecting()
	cb.OnReconnected()
	if len(ch) != 2 {
		t.Fatal("expected signal reconnect and resume callbacks")
	}
	close(ch)
	for m := range ch {
		if err := gate.update(m, active); err != nil {
			t.Fatal(err)
		}
	}
	sendSilence(11) // Redelivery from before the signal outage.
	sendSilence(12)
	if changes, err := d.Drain(); err != nil || len(changes) != 0 {
		t.Fatalf("pre-resume audio survived: %v %v", changes, err)
	}
	sendSilence(13)
	if changes, err := d.Drain(); err != nil || len(changes) != 1 || changes[0].State != "quiet" {
		t.Fatalf("missing fresh state: %v %v", changes, err)
	}
}

var interruptRTP = flag.Bool("interrupt-rtp", false, "pause and resume RTP via test stdin")

// Only the disposable-room check runs this process. Drop packets after
// ReadRTP, where a WebRTC retransmission can no longer conceal the gap.
func TestLocalRecovery(t *testing.T) {
	if flag.Lookup("test.run").Value.String() != "^TestLocalRecovery$" {
		t.Skip("requires the disposable loopback room")
	}
	u, err := url.Parse(os.Getenv("LIVEKIT_URL"))
	if err != nil || u.Scheme != "ws" || u.Hostname() != "127.0.0.1" {
		t.Fatal("requires a loopback LiveKit server")
	}
	var paused atomic.Bool
	if *interruptRTP {
		go func() {
			input := bufio.NewScanner(os.Stdin)
			for input.Scan() {
				paused.Store(input.Text() == "pause")
			}
		}()
	}
	lksdk.SetLogger(logger.LogRLogger(logr.Discard()))
	if err := run(2, func(ctx context.Context, ch chan<- message, track *webrtc.TrackRemote) {
		packets := make(chan message)
		go func() {
			defer close(packets)
			readTrack(ctx, packets, track)
		}()
		n := 0
		dropped := false
		for packet := range packets {
			if packet.payload != nil {
				n++
				if paused.Load() || (!*interruptRTP && n >= 11 && n <= 13) {
					dropped = true
					continue
				}
			}
			send(ctx, ch, packet)
		}
		if !dropped {
			t.Error("no RTP packets were dropped")
		}
	}); err != nil {
		t.Fatal(err)
	}
}

func TestSubscriptionFailureIsLocalToTrack(t *testing.T) {
	ctx := t.Context()
	ch := make(chan message, 1)
	cb := roomCallbacks(ctx, ch)
	cb.OnTrackSubscriptionFailed("TR_late", nil)
	var m message
	select {
	case m = <-ch:
	default:
		t.Fatal("missing subscription failure")
	}
	if m.err != nil || ctx.Err() != nil || m.failedSID != "TR_late" {
		t.Fatalf("expected a failure for TR_late only: %+v", m)
	}
	var buf bytes.Buffer
	out := json.NewEncoder(&buf)
	active := map[*webrtc.TrackRemote]*call{new(webrtc.TrackRemote): {sid: "TR_live"}}
	if err := reportSubscriptionFailure(out, active, m.failedSID); err != nil {
		t.Fatal(err)
	}
	var got event
	if err := json.Unmarshal(buf.Bytes(), &got); err != nil {
		t.Fatal(err)
	}
	if got != (event{Event: "skipped", Track: "TR_late", Reason: "subscription failed"}) {
		t.Fatalf("wrong skipped event: %+v", got)
	}
	// The same notification arriving after a successful retry is stale.
	buf.Reset()
	active[new(webrtc.TrackRemote)] = &call{sid: m.failedSID}
	if err := reportSubscriptionFailure(out, active, m.failedSID); err != nil || buf.Len() != 0 || len(active) != 2 {
		t.Fatalf("late failure affected active subscriptions: %v, %s", err, buf.String())
	}
}
