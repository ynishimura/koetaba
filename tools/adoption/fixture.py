"""Prepare a stock Pipecat project in a new sandbox for an assisted task."""

import argparse
from pathlib import Path

EXAMPLES = Path(__file__).resolve().parents[2] / "examples/pipecat"


def prepare(destination, task):
    # Keep the pipeline helpers but exclude the CLI's built-in solution.
    helpers, marker, _ = (
        (EXAMPLES / "calls.py").read_text().partition("async def main(args):")
    )
    if not marker or "koetaba" in helpers.lower():
        raise ValueError("review changes to the pipeline helpers")
    if task == "pipeline":
        app = (EXAMPLES / "before.py").read_text()
    else:
        app = """import asyncio
import json
import sys
from pathlib import Path

from calls import serve
from pipecat.audio.vad.silero import SileroVADAnalyzer

if __name__ == "__main__":
    pcm = Path(sys.argv[1]).read_bytes()
    print(json.dumps(asyncio.run(serve(pcm, SileroVADAnalyzer))))
"""
    destination.mkdir()
    (destination / "calls.py").write_text(helpers.rstrip() + "\n")
    (destination / "app.py").write_text(app)
    (destination / "requirements.txt").write_text(
        "pipecat-ai==1.19.0\nonnxruntime>=1.24.3,<2\n"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task", choices=["factory", "pipeline"])
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    prepare(args.destination, args.task)
