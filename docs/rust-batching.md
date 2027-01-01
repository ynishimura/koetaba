# Batch Silero voice activity detection in Rust

Share a Worker and open a Stream for each call. Submit windows in order and correlate completions by token. Blocking in the callback delays every stream. Move slow downstream work to a bounded queue.

## Run a comparison

From the repository root set ORT_LIBRARY and SILERO_MODEL to [local assets](models.md) first. The [replay](../examples/core_replay.rs) sends synchronized bursts. Compare callback p99 and submission lag at batch limits 1 and 8. Repeat in reverse order. This measures the Rust path only.

```sh
cargo run --locked --release --example core_replay -- 128 100 1
cargo run --locked --release --example core_replay -- 128 100 8
```

## When to stop

Restore the previous worker configuration on dropped work or higher latency than your budget. Validate scores on independent streams before rollout.

[Migration and rollback checklist](adoption.md#migrate-and-revert)
