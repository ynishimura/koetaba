# Measure a dedicated machine

The scored trial in [QUALITY.md](../../QUALITY.md) needs ten vCPUs. This
procedure finds the call limit of a smaller machine that is always available.
Its results never earn quality points and never replace the 128 and 256 call
trials. The rules were fixed before the first measurement. A rehearsal with
ten-second replays came earlier and led to the separate rule for the stock
analyzer below.

## The machine

| | |
| --- | --- |
| Host | iMac18,3 with an Intel Core i7-7700K, 4 cores and 8 threads, 24 GiB, macOS 13.7 |
| Guest | Its own Colima VM named `koetaba`, x86_64 without emulation, 6 vCPUs, 8 GiB, no host mounts |
| Servers | vCPUs 0–3, one process each, shared by the kernel scheduler |
| Traffic | vCPUs 4 and 5, one process each |

The guest gets six of the eight threads so that macOS and its existing
services keep two. The vCPUs are not bound to physical cores and two of them
can share one. macOS stays in use, so `host.log` records its CPU use every
second and `processes.log` the busiest processes and the CPU speed limit every
ten. Read them before trusting a slow result.

Everything else matches the scored trial: the same audio fixture, uvloop on
both ends, direct VAD dispatch, turn tracking off, a 3 ms batch wait and a
connection change every 60 seconds. Below four calls there is one server
process per call, and a single call uses one traffic process.

## Pass rules

A replay passes only if all of these hold. The first two come from the scored
trial unchanged. The third is stricter.

1. The recording is complete with equal work and separate CPU sets.
2. Reply p99 is at most 20 ms overall, in every minute, and for the first
   reply after each connection change.
3. Reply p99.9 is at most 40 ms.

The stock analyzer loads a model for every new call. On this machine that
alone took about 22 ms in the rehearsal, so it failed rule 2 with a single
call and its limit would have been zero. Its search therefore ignores the
first reply after a connection change. Koetaba's search does not. This
favors the stock analyzer. Every replay in the summary has both verdicts,
`pass` for all rules and `steady` without the first reply.

Nothing is dropped. A failed or incomplete replay counts against the limit
and stays in the summary. A replay whose `busiest_client_pct` is near 100
found the limit of the traffic process, not of the server.

## Phases

| Phase | What runs | Result |
| --- | --- | --- |
| `limits` | Both engines take turns at 1, 2, 4, 8, 16, 32, 64, 96, 128, 160, 192 and 256 calls for two minutes, until one count fails twice. Five-minute replays then narrow the limit to eight calls. | The highest count that passes three times, and three more replays at the next failing count |
| `qualify` | Koetaba runs three one-hour replays at 75% of its limit. After a failure it starts again with eight calls fewer. The stock analyzer then runs one hour at the same count. | A count that holds for three separate hours |
| `endure` | Koetaba runs one replay for 24 hours at the qualified count, up to 64 calls | Pass rules above, and no growth |

The 25% headroom is a deployment margin. The 64-call cap comes from the
replay, which keeps every reply time in memory. A day at 64 calls needs about
6 GB of the guest's 8.

For growth, compare the median of the last full hour with the second hour,
sampled once a minute. Open files and threads may grow by 2%. Private memory
may grow by 10%, because the replay itself keeps a record of every finished
call, about 25 MB a day at 64 calls.

Both engines must produce identical VAD states wherever both completed the
same replay. Otherwise the phase fails.

## A day with version 0.1.1

These conditions were written on 31 December 2026, before the run.

An earlier day on this machine used the optional
[matrix model](../../docs/models.md#optional-matrix-model) with 64 calls and an
older revision. It failed. In 5 of 1,440 minutes the reply p99 was over 20 ms,
up to 1,145 ms, and private memory grew by 11.8% with a limit of 10%. In those
minutes all four servers and both traffic processes were late by similar
amounts. That points to a pause of the whole guest, but nothing had recorded one.

The new run uses the source of version 0.1.1 and Pipecat's own Silero model,
which is the default. It skips `limits` and `qualify` and holds the cap of 64
calls for 24 hours. It therefore says nothing about the call limit of this
version. **The pass rules above stay as they are. A slow minute counts, whatever
caused it.**

Two records are new. They explain a failure and never excuse one.

- `pauses-CPU.jsonl` comes from [`pauses.py`](pauses.py), one small process per
  vCPU that sleeps 20 ms at a time and notes when it woke more than 10 ms late.
  A slow minute is put down to the machine only if all six were late in it.
- `procs.json` has the private memory of each process, once a minute. Growth in
  a server is compared with what the replay itself keeps for a finished call.

### Result: failed

The run ended on 1 January 2027 with all 276,480,000 frames answered and the
expected number of VAD states. It missed two of the rules.

| | Result | Limit |
| --- | ---: | ---: |
| Minutes with a reply p99 over 20 ms | 8 of 1,440, worst 580.7 ms | 0 |
| Growth of private memory | 11.1% | 10% |
| Growth of open files and threads | 0% | 2% |
| Reply p99 over the whole day | 7.86 ms | |

**Slow minutes.** The guest's monotonic clock ran 0.3% fast, so the two records
were first aligned by that rate. All six watchers were late in six of the eight
minutes, by up to 315 ms, and only in 9% of all minutes. Those six are put down
to the machine. In the other two, with a p99 of 65 and 38 ms, no more than three
watchers were late, so their cause is open.

**Memory.** Each server grew by 6.5 to 7.1 MB between the second and the last
hour, while it finished 21,120 calls. That is 334 bytes per call. The replay
keeps a record of about 344 bytes for each of them, which leaves no growth for
Koetaba. The two traffic processes grew by 9.4 MB each.

This machine also runs a desktop. An endurance result needs one without other
work.

## Run it

The machine needs SSH access, Colima, Docker's command line, Git and `jq`.
Create the VM once. This leaves other VMs and the Docker context alone.

```sh
colima start koetaba --cpu 6 --memory 8 --disk 30 --vm-type vz --arch x86_64 \
    --mount none --activate=false --ssh-config=false
```

From this checkout, with a [fixture](README.md) in `benchmarks/pipecat/.audio`:

```sh
./scripts/dedicated start HOST      # sends the committed HEAD and returns
CALLS=64 ./scripts/dedicated start HOST  # only the 24-hour replay
./scripts/dedicated status HOST
./scripts/dedicated fetch HOST      # copies everything to target/dedicated
./scripts/dedicated stop HOST
```

All three phases take about 32 hours. They continue without the SSH
connection. Each phase builds the source in a new container, runs local CI
and then disconnects it from the network. Results stay in
`~/koetaba-bench/results` on the machine, one directory per run with the
revision, logs, raw recordings and a `summary.json` per phase. The summary
holds the source fingerprint, CPU model and kernel. Compare two runs only
after checking those.
