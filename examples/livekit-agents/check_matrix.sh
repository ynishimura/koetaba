#!/bin/sh
# Use a local base wheel or a pinned PyPI release and the plugin under test.
set -eu
if [ "$#" -ne 2 ]; then
    echo "Usage: $0 KOETABA_REQUIREMENT_OR_WHEEL PLUGIN_WHEEL" >&2
    exit 2
fi

base=$1
here=$(dirname "$0")
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
unset PYTHONPATH
for version in 1.9.6 1.9.7; do
    echo "Testing LiveKit Agents $version"
    uv venv --quiet --python 3.13 "$work/$version"
    python="$work/$version/bin/python"
    uv pip install --quiet --python "$python" "$1"
    "$python" -I -c 'import koetaba, importlib.util
assert importlib.util.find_spec("livekit") is None'
    uv pip install --quiet --python "$python" "$1" "$2" "livekit-agents==$version"
    uv pip check --python "$python"
    "$python" -I -c 'from livekit.plugins.koetaba import KoetabaVAD, silero_pool
try:
    silero_pool()
except RuntimeError as e:
    assert "koetaba-livekit-agents[silero]" in str(e)
else:
    raise AssertionError("Unexpected Silero model dependency")'

    # An application can inject its own model without the extra.
    if [ -n "${ORT_LIBRARY:-}" ] && [ -n "${SILERO_MODEL:-}" ]; then
        "$python" -I "$here/check.py"
    fi

    uv pip install --quiet --python "$python" "$1" "$2[silero]" \
        "livekit-agents==$version" "livekit-plugins-silero==$version" onnxruntime==1.32.0
    uv pip check --python "$python"
    "$python" -I -m livekit.plugins.koetaba
    "$python" -I "$here/compare_silero.py" --check-scales
    (
        site="$work/$version/lib/python3.13/site-packages"
        set -- "$site"/onnxruntime/capi/libonnxruntime.*
        export ORT_LIBRARY="$1" SILERO_MODEL="$site/livekit/plugins/silero/resources/silero_vad.onnx"
        "$python" -I "$here/check.py"
        # The first release has no shared worker.
        [ "$base" = koetaba==0.1.0 ] || "$python" "$here/check_shared.py"
    )
done
