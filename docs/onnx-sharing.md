# Share an ONNX Runtime session across voice agent processes

A pool created inside each job cannot batch across jobs. On a single Linux or macOS host a local worker can own the model. Clients pay socket and scheduling overhead. A process boundary also introduces a shared failure mode.

## Run a comparison

See the [setup and decision guide](adoption.md). Use the disposable environment described there.

```sh
dir=$(mktemp -d) || exit 1
koetaba serve "$dir/vad.sock"
```

In another terminal connect a [client](shared-worker.md) using the printed path. Use a separate stream per call. Compare end-to-end replies including IPC against per-job inference. Test disconnects, overload and worker restart on disposable streams.

## When to stop

Keep in-process inference for a single loop. If isolation or latency suffers, stop routing new calls to the worker, drain clients and stop it with Ctrl-C.

[Migration and rollback checklist](adoption.md#migrate-and-revert)
