# Estimate voice AI infrastructure cost

CPU time saved by a VAD component does not directly predict a cloud bill. Measure the full service at peak load with the same quality, latency and failover headroom.

## Run a comparison

See the [setup and decision guide](adoption.md). Use the disposable environment described there.

```sh
koetaba benchmark --calls 8,32 --json cost.json
koetaba benchmark --from cost.json
```

Use the [local comparison](benchmarks.md) to select a candidate. Then measure sustainable calls per host end to end. For example, at 200 peak calls and 40 versus 50 usable calls per host, round up to 5 versus 4 hosts. With one spare each this becomes 6 versus 5. Multiply by hours and actual host rates, then include any extra worker costs. These numbers illustrate arithmetic only.

## When to stop

If host count and purchased capacity stay fixed, report extra headroom only. Revert to the previous deployment size and detector if deadlines or availability regress.

[Migration and rollback checklist](adoption.md#migrate-and-revert)
