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
7. [The network check](../livekit-agents/check_network.py) impairs the media
   of one of two agents that share a VAD worker, then kills that worker six
   times, three of them with a fallback. It takes about eight minutes. See
   [below](#agents-that-share-a-worker).

The expected removal prints a disconnect reason. The Go SDK mode stops
after step 4 and the network impairment below. These are functional
checks on one host. The signaling interrupt leaves the media transport
up. Omitting packets at the reader does not exercise the network. The
checks do not measure latency, throughput or accuracy on human
conversations.

## Impair the network

[The media check](check_media.py) runs after step 4 and takes about five
minutes. Two callers speak in different patterns. One subscriber reaches
the server through a UDP relay that loses, delays and reorders packets
of the first caller, or drops all media while signaling stays up. A
second subscriber hears both callers through a relay that changes nothing.

Each step must meet these conditions.

- The unaffected caller has the same utterances on both paths, within
  200 ms at each end. Pauses under 300 ms are joined. The check exchanges
  the two tracks in the recorded events and requires the comparison to fail.
- After an outage starts during speech, the utterance ends within 2 s.
  No state changes until media returns.
- After media returns, both callers match the clean path again.
- A caller who leaves during speech and publishes a new track starts quiet.
  The old track reports nothing more.

Three runs on an Apple M2 Max with LiveKit Server 1.14.1 gave the following
ranges. Each impairment lasted 15 s, or 750 packets.

| Impairment | Packets lost | Resets | Speech reported, relative to the clean path |
| --- | ---: | ---: | ---: |
| 1% loss | 7 | 7 | 96 to 97% |
| 3% loss | 24 | 23 | 99 to 100% |
| 10% loss | 76 | 70 | 88 to 92% |
| Up to 10 ms jitter | 0 | 0 | 100% |
| Up to 20 ms jitter | 0 | 0 to 3 | 100% |
| Up to 40 ms jitter | 0 | 99 to 100 | 81 to 82% |

The relay saw no packet sent a second time, so every loss reached the
adapter. Jitter beyond the 20 ms packet interval reorders packets. The
adapter drops a late packet and resets for the gap it left. Each reset ends
the current utterance, so join short pauses before acting on the end of speech.

| Media outage | Speech ended after | First state after media returned | What the room did |
| ---: | ---: | ---: | --- |
| 2 s | 0.56 to 0.58 s | 0.04 s | Kept its connection |
| 20 s | 0.56 to 0.60 s | 1.17 to 2.09 s | Joined a new session |
| 45 s | 0.54 to 0.60 s | 1.33 to 1.63 s | Joined a new session |

In 28 other outages of 16 to 60 s, up to seven at a time, speech ended
within 0.60 s and the first state came within 8.7 s of media. The SDK waits
longer between later attempts. It gives up after ten, and the subscriber
then exits with an error.

On a busy machine the synthetic publisher sometimes connects but never
sends media. The check then stops with a timeout. Run it again.

To run the subscriber under Go's race detector, set `GOFLAGS=-race`.

### Agents that share a worker

Step 7 repeats the impairments for Python. Two callers speak in separate
rooms. Each has an `AgentSession` in a process of its own, and both agents use
one `koetaba serve` process. Two more agents hear the same callers with a local
detector, for comparison. Only the first agent's media is impaired. The check
sends it through a relay by hiding the host's addresses from the server, which
would otherwise answer it directly. One more agent, with LiveKit's Silero plugin,
hears the first caller through a second relay, which loses and delays the same
packets at the same time.

- The second agent has the same utterances as its reference throughout, and
  never those of the first caller.
- After an outage starts during speech, the utterance ends within 2 s. No
  speech starts until media returns. After that, the first agent matches its
  reference again.
- When the worker is killed during speech, both agents get one `StreamClosed`
  in `on_error` and end their calls. A new worker on the same socket then serves
  new agents, which match their references. The references hear nothing of it.
- With [`fallback=True`](../livekit-agents/README.md#when-the-worker-fails) the
  same loss ends no call. Both agents must hear the same utterances as their
  references before and after it, and move to their own detector at that moment.

Three runs on an Apple M2 Max on 30 December 2026 gave these ranges for the
first agent:

| Impairment | Result |
| --- | --- |
| 71 of 750 packets lost | It heard speech for 100 to 101% of the time that its reference did |
| Up to 40 ms of jitter | 99 to 101% of the reference's time |
| 2 s without media | Speech ended after 0.9 s. New speech was heard 0.15 s after media returned. LiveKit reported no reconnect. |
| 20 s without media | Ended after 0.9 s, heard again after 0.30 to 0.35 s. The room reconnected. |
| 45 s without media | Ended after 0.85 to 0.9 s, heard again after 1.62 to 1.64 s. The room reconnected. |
| Worker killed, six times in two of the runs | Both agents got their error after 1.02 to 1.07 s |

LiveKit's plugin was added as a control on 31 December 2026. In two runs on the same
Mac and one on a hosted Linux x86_64 machine, the network and not the shared worker
set these numbers. With lost or late packets both agents heard 98 to 101% of the
reference's speech, at most 1 point apart. In the outages they ended speech within
0.06 s of each other, and heard new speech within 0.05 s of each other. This is one
generated voice, and no measurement of accuracy.
