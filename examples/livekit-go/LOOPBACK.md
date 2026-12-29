# Try Go and Python with a local LiveKit server

From the repository root, point the check at a trusted local
`livekit-server` executable. The check starts and stops its own servers.
It uses temporary room credentials and a loopback signaling address.
No LiveKit Cloud account, microphone, call recording or LLM is needed.

```sh
mise x go@1.27.5 -- ./scripts/check-livekit /absolute/path/to/livekit-server
```

To check only the Go subscriber with an [unpacked SDK](../../bindings/go/README.md),
use the following command. It builds a copy of the subscriber outside the
checkout against the two extracted modules. It skips the Python agent
and all Rust builds. The synthetic publisher uses uv and the RTC SDK.

```sh
mise x go@1.27.5 -- ./scripts/check-livekit --go-sdk "$KOETABA_DIR" /absolute/path/to/livekit-server
```

The Mac check used LiveKit Server 1.14.1, the [Go build requirements](README.md#build-and-check-locally),
uv, Python 3.13, ffmpeg and the Kyoko system voice. On Linux the script
uses espeak-ng. The first build needs network access for dependencies.
Use a fresh checkout or stop any processes using the development Python
extension before rebuilding it.

1. [The Go check](check_local.py) publishes 48 kHz synthetic speech and
   silence on separate WebRTC tracks. One track is present at join time
   and one arrives later. The subscriber must skip a third track at its
   configured limit and report speech only on the voice track. Muting
   during speech must end that state. Unmuting must start fresh on the
   same SID. Both slots must be released on departure.
2. The publisher rejoins with two new tracks. Both must start quiet and
   complete another round. The first subscriber exits cleanly on SIGINT.
   A new subscriber must report a server-initiated removal as an error.
3. [The recovery check](check_recovery.py) cuts the subscriber's signaling
   socket during speech. It requires a reconnect on the same track, fresh
   quiet audio and another utterance. A second track enables Opus DTX.
   The publisher stops feeding audio without muting. Either the encoder's
   silence or the idle timer must end speech before it resumes.
4. A test-only subscriber omits three consecutive RTP packets after
   WebRTC delivery. It must report a gap and resume on fresh audio. The
   same test binary also stops delivering packets during speech. One
   `idle` event must end the utterance. After restoring delivery, the same
   track must detect a new utterance. The normal subscriber has no
   packet dropping option.
5. [The Python check](../livekit-agents/check_room.py) connects a real
   `AgentSession` to a fresh local room and checks for speaking followed
   by listening with Koetaba's model. It disables recording and output.
6. [The dispatch check](../livekit-agents/check_worker.py) registers a
   local `AgentServer` with two idle slots and a fixed load for the test.
   It dispatches two rooms to distinct processes, both using one VAD worker
   over a Unix socket. While one room receives speech the other must stay
   quiet, then detect its own speech. The check drains the server before
   checking pool counters. A third job starts after the socket closes.
   It must report the worker failure and close without indicating speech.
   With the socket still down, the dispatcher explicitly requests the
   SDK's bundled VAD for a new room and checks for speech.
   A new `koetaba serve` process then opens the same socket path. Two fresh
   jobs must detect speech. Healthy runs use the SDK's normal process
   start method. The outage and rollback use `spawn`.

The expected removal prints a disconnect reason. The Go SDK mode stops
after step 4. These are functional checks on one host. The signaling
interrupt leaves the media transport up. Omitting packets at the reader
does not exercise network retransmission. The checks do not measure
latency, throughput, WAN recovery or accuracy on human conversations.
