# Questions and answers

## Will detection results change?

No. Scores match a separate session that hears the same call alone. In the
one-hour comparison with Pipecat's analyzer, every speech state was the
same. [How it works](how-it-works.md#why-scores-do-not-change) explains why.

## My telephone audio is 8 kHz. Can I use it?

Yes. Pipecat's telephony serializers convert it to 16 kHz, and the benchmarks
send 8 kHz mu-law audio through its Twilio serializer. Without a framework,
resample before you call `score()`. From version 0.1.1 a pool can also
[score 8 kHz audio directly](models.md#8-khz-audio).

## How many calls do I need before it pays off?

Savings start when windows from several calls arrive together. In
a [32-call replay](benchmarks.md#smaller-loads) server CPU time fell by about
a fifth. With a handful of calls, keep the analyzer you have.

## Can several processes share one pool?

No. A pool belongs to one event loop in one process. Create one pool per
worker process, after the fork or spawn.

## Can one process use two models?

Yes, with two pools. Both use the same ONNX Runtime library, because a
process can load only one.

## Does any audio leave my server?

No. Koetaba makes no network requests, writes no audio and logs none. It
also turns ONNX Runtime's telemetry off. See [telemetry](models.md#telemetry).

## Does it detect the end of a turn?

No. It answers whether someone is speaking in a 32 ms window. Use Pipecat's
turn detection or your own logic for the rest.

## Why is there no GPU option?

Koetaba targets call servers that run on CPUs. GPU inference has not been
built or measured.

## I see a duplicate class warning on macOS

Pipecat's turn detection loads a second copy of ONNX Runtime. The warning
comes from macOS. Both copies returned correct scores in our check.
