# Listen to remote LiveKit audio tracks

The example uses the LiveKit RTC SDK 1.4.0 and Koetaba's raw PCM API.
[frames.py](frames.py) turns each track's 16 kHz mono frames into 32 ms
Silero windows. [room.py](room.py) runs one consumer per subscription
and shares one `VadPool` across the room.

## Try it without a room

From the repository root on Linux or macOS, build the Python extension.
The benchmark environment provides the ONNX Runtime library and Silero
model. The separate RTC environment does not import Pipecat.

```sh
./scripts/build-python
export PYTHONPATH="$PWD/bindings/python/python"
site="$PWD/benchmarks/pipecat/.venv/lib/python3.13/site-packages"
export SILERO_MODEL="$site/pipecat/audio/vad/data/silero_vad.onnx"
uv run --locked --isolated --project examples/livekit python examples/livekit/check.py \
  "$site"/onnxruntime/capi/libonnxruntime.* "$SILERO_MODEL"
```

[check.py](check.py) checks 10, 20 and 60 ms RTC frames against direct
model scores. [check_room.py](check_room.py) drives the SDK's room events
with simulated participants and real SDK audio frames. It checks track
isolation, partial buffers, rejoining, room shutdown and cancellation.
Neither check needs a token or a server.

## Join a room

Set `ORT_LIBRARY` to the full path of the library matched above. Keep
`SILERO_MODEL` and `PYTHONPATH` set. Provide `LIVEKIT_URL` and a
room-scoped `LIVEKIT_TOKEN` with permission to join and subscribe through
your environment. Only use rooms where you have permission to process audio.

```sh
uv run --locked --isolated --project examples/livekit python examples/livekit/room.py
```

The listener requests existing and newly published audio tracks, including
screen-share audio. It skips video. The first full window and each state
change print the participant SID, track SID, state and probability. Replace
`print` with a synchronous, nonblocking callback to consume those events.
This example enters `speech` at 0.65 and returns to `quiet` below 0.35.
These illustrative thresholds have no duration or volume filter.

Unsubscribing, unpublishing or leaving cancels the affected consumers.
Resubscribing starts a fresh history, even with the same IDs. A partial
window is discarded. Press Ctrl-C to cancel the listener and close its
streams before the pool shuts down. A consumer error stops the example.
This is an RTC example, with no recording or LiveKit Agents plugin.

## Optional loopback check

[check_local.py](check_local.py) requires a disposable LiveKit server at
`ws://127.0.0.1:7880`. Provide two test tokens for different identities in
the same empty room. `LIVEKIT_TOKEN` subscribes and
`LIVEKIT_PUBLISHER_TOKEN` publishes generated silence. Use the same
model and runtime paths as above.

```sh
uv run --locked --isolated --project examples/livekit python examples/livekit/check_local.py
```

The check times out after 20 seconds. It verifies the first silence
score, both SIDs and the publisher's departure. It ignores `LIVEKIT_URL`.

To check speech onset and offset over WebRTC as well, generate a short
test phrase with espeak-ng and ffmpeg. Use a fresh output path. This option
publishes the supplied clip to the test room, so use synthetic audio only.

```sh
mkdir -p target
espeak-ng -v en-us --stdout 'Thank you for calling. We are testing voice activity detection.' | \
  ffmpeg -nostdin -loglevel error -n -i pipe:0 -ar 48000 -ac 1 -f s16le target/livekit-speech.raw
uv run --locked --isolated --project examples/livekit python examples/livekit/check_local.py \
  --speech-pcm target/livekit-speech.raw
```

After the initial quiet frame, the publisher sends 48 kHz mono PCM16LE
and a second of trailing silence. The test requires a transition to speech
and a return to quiet on the same track. A silence-only clip must fail.
