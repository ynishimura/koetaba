#!/bin/sh
# Opt in after building both wheels and preparing the local speech fixture.
set -eu
if [ "$#" -ne 2 ]; then
    echo "Usage: $0 KOETABA_WHEEL PLUGIN_WHEEL" >&2
    exit 2
fi
: "${ORT_LIBRARY:?Set ORT_LIBRARY as in the README}"
: "${SILERO_MODEL:?Set SILERO_MODEL as in the README}"

here=$(dirname "$0")
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
unset PYTHONPATH
for version in 1.9.6 1.9.7; do
    echo "Testing LiveKit Agents $version"
    uv venv --quiet --python 3.13 "$work/$version"
    python="$work/$version/bin/python"
    uv pip install --quiet --python "$python" "$1" "$2" "livekit-agents==$version"
    uv pip check --python "$python"
    "$python" -I "$here/check.py"
    PYTHONPATH="$here/../shared-worker" "$python" "$here/check_shared.py"

    # Exercise the plugin without the optional reference dependency first.
    uv pip install --quiet --python "$python" "livekit-agents==$version" \
        "livekit-plugins-silero==$version" onnxruntime==1.32.0
    uv pip check --python "$python"
    "$python" -I "$here/compare_silero.py"
done
