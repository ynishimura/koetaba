"""Run the packaged replay (LINUX.md) and record the sources of this checkout."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [
    str(ROOT / "examples/livekit-agents/src/livekit/plugins/koetaba/_replay"),
    str(ROOT / "benchmarks/pipecat"),
]
from capacity import fingerprint
from series import parse, run

if __name__ == "__main__":
    run(parse(), fingerprint=fingerprint())
