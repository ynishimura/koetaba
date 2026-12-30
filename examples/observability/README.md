# Measuring pool telemetry

Use [the metrics guide](../../docs/metrics.md) to wire up a Python pool,
Rust worker or Go SDK application. Import [grafana.json](grafana.json) and
select a Prometheus data source. The dashboard has ten panels and filters by
job, instance and pool. `mise run alerts` validates [the example rules](alerts.yml)
and [replays outages](alerts.test.yml) against them.

## What monitoring costs

Seven rounds on a GitHub runner with 4 CPUs (Linux x86-64, Python 3.13), with
64 calls in real time and one collection per second. Every value is a median.
Changes compare the trials of one round, with the lowest and highest in
brackets.

| Mode | CPU µs/window | vs off | vs earlier path | Event loop µs/window | vs earlier path | Idle CPU ms/s | Peak MiB | Response p99 ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| No telemetry | 95.5 | | | 23.8 | | 0.08 | 83 | 2.35 |
| Prometheus | 95.9 | +0.4% (−4.9 to +3.3) | | 23.8 | | 1.19 | 86 | 2.35 |
| OpenTelemetry | 98.6 | +2.5% (+0.3 to +4.0) | | 25.1 | | 0.51 | 86 | 2.36 |
| Both, earlier path | 122.0 | +24.9% (+16.5 to +28.6) | | 45.6 | | 1.66 | 88 | 2.44 |
| **Both, shared histograms** | 98.7 | +1.5% (−1.1 to +5.8) | −18.9% (−20.3 to −12.1) | 24.9 | −45.0% (−47.3 to −41.4) | 1.34 | 88 | 2.36 |
| … with slow exports | 97.0 | +0.6% (−0.5 to +4.1) | −19.8% (−21.2 to −14.7) | 24.8 | −45.1% (−48.7 to −41.2) | 1.40 | 88 | 2.35 |
| … with failing exports | 97.1 | +0.6% (−5.6 to +5.2) | −19.5% (−23.1 to −13.7) | 24.2 | −45.2% (−48.3 to −43.1) | 1.36 | 88 | 2.35 |

All modes except the first have the queue, inference and delivery histograms.
The earlier path is `register_opentelemetry`, which calls the SDK three times
per window on the event loop. [Shared histograms](../../docs/metrics.md#shared-histograms-for-prometheus-and-opentelemetry)
use `PoolMetricProducer`, which reads the buckets that Prometheus reads.

- With both backends, `PoolMetricProducer` used 12% to 20% less CPU time than
  the earlier path in every round.
- Next to no telemetry, its cost is close to the differences between rounds.
  These trials cannot show a cost of 1% or tell the last three rows apart.
- The exporters need 3 to 6 MiB, mostly for their packages. Attaching them took
  less than 2 ms of CPU time.
- Every window waited less than 20 ms for the model in all modes. The oldest
  sample in an export was 1.0 seconds old, which is the sampling interval.

Each trial fails unless all 19,968 windows succeed and every backend ends with
one observation per window in each histogram. All modes returned the same scores.
[The recording](overhead-linux.json) has every trial, the versions and the
checksums of the model and the runtime.

The numbers leave out OTLP encoding, HTTP and the backend. Collections were 15
times as frequent as in a usual Prometheus setup, so the share of scrapes is
smaller there. Runners are shared machines. Repeat the comparison with your own
hardware, interval and load before sizing a service.

## Shared worker of LiveKit Agents jobs

One [shared worker](../../docs/metrics.md#shared-worker) can serve many jobs,
and only the worker exports. These trials ran 8, 32 and 64 `AgentSession` jobs
in processes of their own against one worker, with both exporters and without.
Both sides had the three histograms and one collection per second. Each value
is the median of six pairs in alternating order, with the lowest and highest
change in brackets.

| Jobs | CPU, jobs and worker | Change with both exporters | Change in the worker alone | Memory | Event p99, without and with |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 8 | 10.0 s | +0.1% (−2.9 to +8.3) | +3.0% (−2.6 to +9.2) | +4.5 MiB | 8.92 and 8.92 ms |
| 32 | 14.3 s | +1.7% (−3.4 to +4.5) | +0.9% (−3.8 to +6.8) | +8.8 MiB | 4.25 and 4.25 ms |
| 64 | 23.1 s | −1.9% (−4.5 to +0.3) | −1.1% (−3.9 to +0.7) | +10.3 MiB | 3.40 and 3.41 ms |

The changes go in both directions, so the cost is smaller than the differences
between trials. Each trial fails unless both backends end with exactly the
windows that the worker scored, whatever the number of jobs, and unless all
speech decisions match. The jobs heard 21 s of speech each on eight CPUs of a
Linux arm64 VM. Encoding, HTTP and the backend are left out, as above.
The recordings for [8](../livekit-agents/results/linux-exporters-8.json),
[32](../livekit-agents/results/linux-exporters-32.json) and
[64 jobs](../livekit-agents/results/linux-exporters-64.json) have every trial.

To repeat them, prepare the environment of the
[LiveKit replay](../livekit-agents/LINUX.md#reproduce) as `$py` and `$work`, and
the one of this folder with `uv sync --project examples/observability --locked`.
The worker takes its OpenTelemetry packages from here, because LiveKit Agents
[needs an older SDK](../../docs/metrics.md#shared-worker).

```sh
"$py" examples/livekit-agents/linux_series.py "$work/exporters" --data "$work" \
  --calls 8 32 64 --rounds 6 --loops 5 --exporters examples/observability
```

## Reproduce the comparison

The workflow `Pipecat CPU comparison` runs it once a week and on request. To run it
yourself, build the wheel from the same revision and provide the trusted shared
library and model paths.

```sh
./scripts/package target/telemetry-dist
uv sync --project examples/observability --locked --python 3.13
python=examples/observability/.venv/bin/python
uv pip install --no-deps --no-index --python "$python" target/telemetry-dist/*.whl
"$python" -I examples/observability/check.py "$ORT_LIBRARY" "$SILERO_MODEL"
"$python" -I examples/observability/overhead.py "$ORT_LIBRARY" "$SILERO_MODEL" --json target/overhead.json
```

Every trial is a new process. Its load starts after 32 windows per call for
warm-up. Three idle seconds follow. The seven modes change places in every
round. `check.py` compares each bucket, count and sum of both exporters
over a known sequence with a cancelled caller, a model reset, concurrent
collections and a shutdown. It also stops an exporter halfway, and follows two
clients of one [shared worker](../../docs/metrics.md#shared-worker).
