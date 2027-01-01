# How it works

Silero scores 32 ms of audio at a time and carries a small state from one
window to the next. The usual setup gives every call its own ONNX Runtime
session. Each session allocates its own memory and runs one window per
inference.

Koetaba keeps the state per call and shares everything else.

![Pipecat's analyzer runs one session per call. Koetaba runs one session for all calls and keeps a separate state for each.](assets/overview.svg)

## A window's path

1. Your event loop or thread submits a window. It enters a queue that holds
   256 windows. The 257th is rejected at once with `QueueFull`, so a slow
   model shows up as an error and not as growing delay.
2. One Rust thread per pool takes waiting windows and forms a batch of up
   to eight calls.
3. Silero scores the batch in one inference. The input carries each call's
   last 64 samples and its two recurrent layers.
4. The worker writes the new state back to each call, but only if the
   inference succeeded. A failed window can be retried.
5. The worker reports the scores. On Unix it signals a file descriptor once
   per burst, without acquiring the GIL. The event loop then wakes every
   waiting call. Windows, and loops without reader support, use a Python
   callback. `use_reader=False` selects the callback explicitly.

In Rust the completion callback runs on the worker thread, so return from it
promptly. Use unique tokens for outstanding windows.

## Why scores do not change

A call's second window depends on the state its first window leaves behind.
The two can never share a batch.

![A1, B1, A2 and C1 wait in the queue. The first batch holds A1 and B1. The second holds A2 and C1.](assets/batch-order.svg)

The [live demo](../examples/demo/README.md) draws this for generated calls on
your computer.

When the next window belongs to a call that is already in the batch, the
batch closes there. Arrival order is kept across all calls.

The test suite compares every shared stream with a separate ONNX Runtime
session that saw the same audio alone. In the [tested versions](models.md#tested-versions)
the scores were identical.

## When a batch waits

By default a batch holds only windows that are already waiting, so a lone
call is scored immediately. `max_wait_us` lets the oldest window wait for
others. That trades a little delay for fewer inferences. With
`latency_budget_ms` the pool itself decides from the recent load whether and
[how long to wait](tuning.md#let-the-pool-choose). See
[choose settings](tuning.md) for measured values.

## Without ONNX Runtime

The experimental [native backend](models.md#native-backend) needs about 13 µs for a
window. Handing it to another thread and waking the event loop again costs more
than that. So a pool without a wait scores each window at once on the thread of the
event loop, and steps 1 to 5 do not apply. Nothing queues up, and an event loop that
falls behind shows up in its own timers.

With `max_wait_us` or `latency_budget_ms`, and with `Stream::submit` in Rust, this
backend uses the queue and the worker thread as well. A score is the same either way.

## Inside Pipecat

`pool.analyzer()` replaces the model call and the volume meter. Pipecat keeps
its thresholds and speech state machine, and Koetaba follows its reset after a
quiet period. Pipecat measures the loudness of the latest 400 ms and filters all
of it again for every window, which takes about 60 µs on an Apple M2 Max.
Koetaba filters only the new 32 ms and adds up the same volume in 1.3 µs. This
relies on analyzer internals, so the `pipecat` extra accepts only releases whose
scores, states and resets matched the stock analyzer. Chunks with several
windows run on Pipecat's executor.

Pipecat's default turn detection loads the Python ONNX Runtime module in
the same process. On macOS that prints a duplicate Objective-C class
warning. Both runtimes returned correct scores in our check.
