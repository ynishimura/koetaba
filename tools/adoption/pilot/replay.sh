#!/bin/sh
set -eu
root=$PWD
tmp=$(mktemp -d)
echo "$tmp"
ffmpeg -v error -f lavfi -i 'flite=text=Please check the next available appointment' \
  -af apad=pad_dur=1 -ar 16000 -ac 1 -f s16le "$tmp/voice.raw"
dd if=/dev/zero of="$tmp/silence.raw" bs=32000 count=3 status=none
uv venv --python 3.13 "$tmp/venv"
export PATH="$tmp/venv/bin:$PATH"
uv pip install --python "$tmp/venv/bin/python" -r pilot/requirements.txt
python -m koetaba
for task in factory pipeline; do
  python verify.py "$task" "pilot/$task.json"
  koetaba benchmark --from "pilot/$task.json"
  python fixture.py "$task" "$tmp/$task"
  (
    cd "$tmp/$task"
    cp app.py stock.py
    patch -p1 < "$root/pilot/$task.patch"
    python stock.py ../voice.raw ../silence.raw > stock.json
    VAD_BACKEND=koetaba python app.py ../voice.raw ../silence.raw > candidate.json
    VAD_BACKEND=stock python app.py ../voice.raw ../silence.raw > rollback.json
    cmp stock.json candidate.json
    cmp stock.json rollback.json
    cat candidate.json
  )
done
gzip -dc pilot/scale.json.gz > "$tmp/scale.json"
koetaba benchmark --from "$tmp/scale.json"
