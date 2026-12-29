# How many calls stayed below 20 ms in a minute?

## After fixing analyzer lifetime

Revision `64608f6` fixes the benchmark's retention of ended calls.
Use the [new series](results/dispatch/64608f6) for memory comparisons.
The [matched hour](CAPACITY.md#matched-hour-after-fixing-analyzer-lifetime)
provides a longer test. Earlier measurements below include the effect
of waiting for cyclic garbage collection.

| Calls | Workers | Stock p99, ms | Koetaba p99, ms | Peak sampled RSS reduction | Server CPU reduction |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 128 | 8 | 5.551 | 15.438 | 70.355% | 38.624% |
| 256 | 8 | 3,727.055 | 21.694 | 80.467% | 42.896% |
| 128 | 4 | 198.112 | 50.182 | 80.208% | 48.163% |
| 256 | 4 | overload | 8.612 | unavailable | unavailable |

All rows used eight server vCPUs, two client vCPUs, uvloop throughout,
direct VAD and turn tracking off. Koetaba waited up to 3 ms per batch.
Both engines had identical state hashes for each complete pair. The
256-call stock run on four workers hit the five-second backlog limit.
Changing the process count can affect latency as well as memory.

## Earlier dispatch tests

In a 60-second Linux replay, eight stock Pipecat workers stayed within
the reply p99 budget at 128 calls. Eight Koetaba workers stayed within it
at 256 calls. The two engines received the same guest CPU allocation.
These are two load points, each measured once. The exact capacity limit
of either engine is unknown. The [one-hour follow-up](CAPACITY.md#direct-dispatch-under-sustained-turnover)
missed the budget at 128 calls and stopped at minute 50 at 256 calls.

## Matched controls

| Calls | Workers | Engine | Server CPU, s | Peak sampled RSS, MiB | Reply p99, ms | p99.9, ms | Replies over 20 ms |
| ---: | ---: | --- | ---: | ---: | ---: | ---: | ---: |
| 32 | 1 | [Stock](results/dispatch/72976e9-32-1-stock.jsonl) | 66.24 | 817.1 | 998.297 | 1146.074 | 20,136 |
| 32 | 1 | [Koetaba](results/dispatch/72976e9-32-1-koetaba.jsonl) | 39.56 | 124.1 | 7.220 | 12.181 | 9 |
| 128 | 8 | [Stock](results/dispatch/72976e9-128-8-stock.jsonl) | 266.27 | 3,971.8 | 18.911 | 74.653 | 3,671 |
| 128 | 8 | [Koetaba](results/dispatch/72976e9-128-8-koetaba.jsonl) | 183.81 | 974.0 | 7.388 | 44.977 | 1,566 |
| 256 | 8 | [Stock](results/dispatch/72976e9-256-8-stock.jsonl) | 436.07 | 6,470.9 | 1,156.355 | 1,375.078 | 753,019 |
| 256 | 8 | [Koetaba](results/dispatch/72976e9-256-8-koetaba.jsonl) | 313.11 | 997.5 | 7.907 | 32.184 | 1,598 |

For each pair, the frame, connection, replacement and inference window
counts matched. So did the full VAD state digest in connection order.
Both 256-call trials returned all 768,000 replies, processed 479,808
windows and replaced 251 calls. The 256-call stock server accumulated
a backlog, which affects CPU and memory comparisons. The 128-call pair
both met the p99 budget. At that load, Koetaba used 31.0% less server
CPU time and 75.5% less peak sampled RSS.

RSS is the largest once-per-second sum over all server processes. It
includes Python, pipelines and shared pages counted in multiple workers.
It excludes clients and may miss shorter peaks. CPU seconds cover all
server threads. Latency includes client scheduling and measures the time
from each planned send until its serialized response. The replay omits
speech recognition, LLMs, Smart Turn and speech synthesis.

## Conditions and repeatability

Revision `72976e9` used Linux ARM64 in a 10-vCPU Colima VM on a shared
M2 Max. Workers shared CPUs 0–7. The two clients used CPUs 8 and 9.
Both engines used uvloop on the servers, asyncio on the clients and
Pipecat's direct VAD dispatch. Both retained the WebSocket transport,
Twilio codec, pipeline, VAD decision and response for every input.
Stock used a fresh Silero session per connection. Koetaba shared one
session per worker, with a batch limit of eight and a 1 ms wait budget.
The run order was stock then Koetaba at 32, the reverse at 128, and
stock then Koetaba at 256. Each trial started fresh processes.

The [raw directory](results/dispatch) includes two earlier series.
Revision `9e1b979` tested four combinations of dispatch and server loop
at 128 calls. One overloaded and the best completed p99 was 149.29 ms.
At `ef895f9`, both 256-call runs missed the budget by seconds. Even the
client send p99 reached 1,377.229 ms with shared affinity. Host load
varied between runs. The much faster later trial cannot be attributed
to a code change alone.

## Repeatability under load

The 7.907 ms result did not repeat in either later 60-second series
on the shared host. We kept the server and client CPU masks, 20 ms
schedule, turnover and VAD work. Both used uvloop servers and direct
dispatch. The [first series](results/dispatch/8b4b9cf) varied the
client loop and batch wait. At 256 calls with uvloop clients, Koetaba
reply p99 was 344.993 ms at 1 ms wait, 210.658 and 461.742 ms at 3 ms,
and 206.570 ms at 5 ms. The stock control stopped at the backlog limit.

The [second series](results/dispatch/b7f96c9) used uvloop clients and
also varied turn tracking. The VAD-only pipeline has no consumer of the
turn statistics. The table uses `TURN_TRACKING=off` and a 3 ms wait
for Koetaba. The stock engine has no batch wait.

| Calls | Engine | Server CPU, s | Peak sampled RSS, MiB | Reply p99, ms | Replies over 20 ms |
| ---: | --- | ---: | ---: | ---: | ---: |
| 128 | Stock | 402.04 | 3,976.8 | 407.523 | 110,235 |
| 128 | Koetaba | 158.80 | 971.4 | 8.985 | 1,034 |
| 256 | Stock | incomplete | incomplete | unavailable | unavailable |
| 256 | Koetaba | 407.03 | 997.4 | 136.107 | 96,483 |
| 256 | Koetaba repeat | 404.06 | 996.1 | 111.796 | 112,940 |

At 128 calls both trials returned 384,000 replies with identical VAD
state hashes and 239,904 inference windows. Peak sampled RSS fell by
75.6% and server CPU time by 60.5%. The stock control missed its latency
budget. At 256 calls the stock control returned 478,620 of 768,000
replies before the abort. The two complete Koetaba runs agreed on all
479,808 windows and the state hash. Neither passed. With turn tracking
enabled at 256 calls and 3 ms wait, Koetaba p99 was 336.083 ms.
The host was shared throughout, so these differences cannot isolate
the effect of a single setting.

To check the 128-call comparison from the repository root, run

```sh
dir=benchmarks/pipecat/results/dispatch/b7f96c9
uv run --no-project --python 3.13 python benchmarks/pipecat/soak_report.py --pair \
  "$dir/128-8-stock-3000-uvloop-off.jsonl" \
  "$dir/128-8-koetaba-3000-uvloop-off.jsonl"
```

## Replay

Follow the [VM and fixture setup](../../QUALITY.md#from-a-local-docker-host).
Use a new output path for each run. For the 32-call control use one
worker. To test service capacity, extend each load to 3,600 seconds
and inspect every minute.

```sh
export SERVER_LOOP=uvloop VAD_DISPATCH=direct SERVER_AFFINITY=shared
export CALLS=128 WORKERS=8 DURATION=60
VAD_ENGINE=stock ./scripts/linux-soak benchmarks/pipecat/.audio/control-128
VAD_ENGINE=koetaba ./scripts/linux-soak benchmarks/pipecat/.audio/shared-128
uv run --no-project --python 3.13 python benchmarks/pipecat/soak_report.py \
    benchmarks/pipecat/results/dispatch
```

The input fixture SHA-256 was
`696305fd4e47f0200db1c97f6bf1808c75fc309d673174ca2d81b0128eace853`.
The outbound fixture SHA-256 was
`c6594c6e17a29d719b31c23954a275591b67987fa0478269951df9f4dcfd0195`.
Regenerate the synthetic fixtures locally and use the same bytes for
both engines.
