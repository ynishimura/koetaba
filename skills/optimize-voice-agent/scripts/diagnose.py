"""Report static Python import hints without executing application code."""

import argparse
import ast
import json
from pathlib import Path


def hints(source):
    modules = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and not node.level:
            modules.add(node.module)
            modules.update(f"{node.module}.{a.name}" for a in node.names)
    known = ("pipecat", "livekit.agents", "livekit.plugins.silero", "koetaba")
    return [k for k in known if any(m == k or m.startswith(k + ".") for m in modules)]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sources", type=Path, nargs="+")
    args = parser.parse_args()
    for i, path in enumerate(args.sources, 1):
        if path.suffix != ".py" or not path.is_file() or path.is_symlink():
            parser.error(f"expected a regular Python file at position {i}")
        try:
            print(json.dumps({"input": i, "imports": hints(path.read_bytes())}))
        except (SyntaxError, ValueError, OSError, RecursionError):
            parser.error(f"could not parse input {i}")
