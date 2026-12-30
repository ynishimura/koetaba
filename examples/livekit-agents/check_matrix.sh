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

    # Keep this job environment free of the reference plugin and model.
    client=$python
    if [ "$base" != koetaba==0.1.0 ]; then
        "$client" -I -c 'import sys
from livekit.plugins.koetaba.worker import LoopSileroWorker
assert "livekit.plugins.koetaba.vad" not in sys.modules
assert "koetaba.shared" not in sys.modules
from livekit.plugins.koetaba import KoetabaVAD
from livekit.plugins.koetaba.vad import KoetabaVAD as Detector
assert KoetabaVAD is Detector
assert "koetaba._native" not in sys.modules
import koetaba.shared
assert "koetaba._pool" not in sys.modules
assert "koetaba._native" not in sys.modules
import pickle
from koetaba import VadPool, VadStream, PoolStats
assert "koetaba._pool" in sys.modules and "koetaba._native" not in sys.modules
for cls in (VadPool, VadStream, PoolStats):
    assert cls is getattr(koetaba, cls.__name__) and cls.__module__ == "koetaba"
    assert pickle.loads(pickle.dumps(cls)) is cls
from koetaba import PoolClosed, QueueFull, __version__
assert PoolClosed is koetaba._native.PoolClosed
assert QueueFull is koetaba._native.QueueFull
assert __version__ == koetaba._native.__version__'
        "$client" -I "$here/check_sdk_worker.py"
    fi
    uv venv --quiet --python 3.13 "$work/$version-worker"
    python="$work/$version-worker/bin/python"
    uv pip install --quiet --python "$python" "$1" "$2[silero]" \
        "livekit-agents==$version" "livekit-plugins-silero==$version" onnxruntime==1.32.0
    uv pip check --python "$python"
    "$python" -I -m livekit.plugins.koetaba
    "$python" -I "$here/compare_silero.py" --check-scales
    (
        site="$work/$version-worker/lib/python3.13/site-packages"
        set -- "$site"/onnxruntime/capi/libonnxruntime.*
        export ORT_LIBRARY="$1" SILERO_MODEL="$site/livekit/plugins/silero/resources/silero_vad.onnx"
        "$python" -I "$here/check.py"
        # The first release has no shared worker.
        if [ "$base" != koetaba==0.1.0 ]; then
            "$python" "$here/test_compare_jobs.py"
            "$python" "$here/test_replay.py"
            "$python" "$here/check_shared.py" "$client"
            "$python" "$here/check_fallback.py"
        fi
    )
done
