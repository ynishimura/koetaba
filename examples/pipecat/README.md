# Move a Pipecat app to a shared VAD pool

Compare [before.py](before.py) with [after.py](after.py). Both build a
real `VADProcessor` for every call. The migration changes the import and
analyzer construction, then wraps the task group in one `VadPool` per
event loop. The group finishes before the pool closes, including when
one call fails. Each call keeps its own speech history and `VADParams`.

## Try released wheels without recordings

From the repository root on Linux with uv and FFmpeg built with flite,
generate synthetic speech and a second silent call. Run in a subshell
so a failed command stops the comparison. Inspect both output files.
Expect a start and stop for speech and no events for silence.

```sh
(
  set -eu
  tmp=$(mktemp -d)
  echo "$tmp"
  ffmpeg -v error -f lavfi -i 'flite=text=Please check the next available appointment' \
    -af apad=pad_dur=1 -ar 16000 -ac 1 -f s16le "$tmp/voice.raw"
  dd if=/dev/zero of="$tmp/silence.raw" bs=32000 count=3 status=none
  for app in before after; do
    uv run --isolated --no-project --python 3.13 --with 'koetaba[pipecat]==0.1.1' \
      --with 'pipecat-ai==1.19.0' python "examples/pipecat/$app.py" \
      "$tmp/voice.raw" "$tmp/silence.raw" > "$tmp/$app.json"
  done
  cat "$tmp/before.json"
  diff -u "$tmp/before.json" "$tmp/after.json"
)
```

## Run the checkout

From the repository root, try any short 16 kHz mono PCM16LE files without
headers. Each file becomes one concurrent call. Include trailing silence
to observe a stop event. Run each app in its own process.

```sh
./scripts/build-python
export PYTHONPATH="$PWD/bindings/python/python"
py=benchmarks/pipecat/.venv/bin/python
"$py" examples/pipecat/before.py first.raw second.raw
"$py" examples/pipecat/after.py first.raw second.raw
```

The results follow input order. `samples` counts the audio that reached
the downstream processor. Each event records the sample position when
Pipecat reported the transition and the configured start or stop duration
in seconds. This example replays local audio without pacing.

To compare both apps automatically with the prepared speech fixture,
run `./scripts/ci --pipecat` from the repository root. The
[migration check](../../benchmarks/pipecat/migration.py) compares the
entire timeline for each call, including sample counts and durations.
For an app that already accepts an analyzer factory, see [calls.py](calls.py).

## Test a wheel built from source

Build with Rust and uv, then install into an empty environment. The
wheel supports Python 3.11 or newer. The locked constraints use 3.13.
The constraints select the tested dependencies, including the
[Pillow source pin](../../SECURITY.md). Use an empty output directory
so the glob selects a single wheel for this machine.

```sh
./scripts/package target/pipecat-dist
uv venv --python 3.13 target/pipecat-app
uv export --locked --project benchmarks/pipecat --no-dev --no-emit-project \
  --output-file target/pipecat-constraints.txt >/dev/null
py=target/pipecat-app/bin/python
wheel=$(echo target/pipecat-dist/*.whl)
uv pip install --python "$py" -c target/pipecat-constraints.txt "${wheel}[pipecat]"
unset PYTHONPATH
"$py" -m koetaba
```

Look for `OK` and a silence score. This step works without a speech clip.

To test the migration too, first generate [local speech](../../benchmarks/pipecat/README.md#reproduce)
with ffmpeg and Kyoko on macOS or espeak-ng on Linux. Skip preparation if
you already have a fixture you want to keep.

```sh
./benchmarks/pipecat/prepare.sh
target/pipecat-app/bin/python benchmarks/pipecat/migration.py
```

This launches both apps with the installed wheel's Python and compares the
event positions and sample counts. A successful comparison prints `OK`.
