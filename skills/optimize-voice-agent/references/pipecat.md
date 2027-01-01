# Concurrent Pipecat calls

Run in an empty temporary directory with uv. Use a new output name per run.

```sh
uv run --isolated --no-project --python 3.13 --with 'koetaba[pipecat]==0.1.1' python -m koetaba
uv run --isolated --no-project --python 3.13 --with 'koetaba[pipecat]==0.1.1' koetaba benchmark --calls 8,32 --json result.json
uv run --isolated --no-project --python 3.13 --with 'koetaba[pipecat]==0.1.1' koetaba benchmark --from result.json
```

Require the two-stream OK message. If missing, substitute `koetaba doctor` for
`python -m koetaba` and inspect the local diagnosis. Adjust loads to the service.
Keep one VadPool per event loop after fork and one analyzer per call.
Pass pool.analyzer as the factory or call pool.analyzer(params=params) per pipeline.
Close after every call task exits. Compare [stock and pooled code](https://github.com/ynishimura/koetaba/tree/v0.1.1/examples/pipecat)
on identical inputs. Never share an analyzer across callers.
