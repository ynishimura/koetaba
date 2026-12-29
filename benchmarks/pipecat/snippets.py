"""Run every Python example in the published documents as written."""

import re
import shutil
import subprocess
import sys
import tempfile
from importlib.resources import files
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PAGES = (
    "README.md",
    "README.ja.md",
    "bindings/python/README.md",
    "docs/api.md",
    "docs/guide.md",
    "docs/models.md",
    "docs/tuning.md",
)

with tempfile.TemporaryDirectory() as directory:
    # The examples without Pipecat expect a downloaded model beside them.
    shutil.copy(files("pipecat.audio.vad.data") / "silero_vad.onnx", directory)
    for page in PAGES:
        text = (ROOT / page).read_text(encoding="utf-8")
        blocks = re.findall(r"^```python\n(.*?)^```", text, re.MULTILINE | re.DOTALL)
        if not blocks:
            raise SystemExit(f"{page} has no Python examples")
        for code in blocks:
            subprocess.run(
                [sys.executable, "-c", code], cwd=directory, check=True, timeout=60
            )
        print(f"OK {page}: {len(blocks)} examples")
