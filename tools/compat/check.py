"""List what an application written for one Koetaba would lose with another.

Usage: check.py OLD_ENV NEW_ENV, two virtual environments with Koetaba installed.
"""

import re
import subprocess
import sys
import tempfile
from pathlib import Path

import griffe


def api_breaks(old, new):
    """Compare the public names, signatures, defaults and base classes.

    OLD and NEW are site-packages directories. The stubs take part, and
    neither package is imported.
    """
    # Each collection gets its own lines, or both would show the same source.
    before, after = (
        griffe.load("koetaba", search_paths=[str(path)], allow_inspection=False)
        for path in (old, new)
    )
    found = [
        re.sub(r"\x1b\[\d*m", "", breakage.explain(griffe.ExplanationStyle.ONE_LINE))
        for breakage in griffe.find_breaking_changes(before, after)
    ]
    # Documented, but left out of __all__ because importing it needs Pipecat.
    if "SharedVADAnalyzer" not in after.members:
        found.append("koetaba.SharedVADAnalyzer: Public object was removed")
    return found


def python(env):
    windows = env / "Scripts/python.exe"
    return windows if windows.exists() else env / "bin/python"


def run(executable, *args):
    with tempfile.TemporaryDirectory() as directory:  # Never import a checkout.
        done = subprocess.run(
            [executable, "-m", "koetaba", *args],
            check=False,
            cwd=directory,
            capture_output=True,
            text=True,
            timeout=60,
        )
    return done.returncode, done.stdout, done.stderr


def flags(text):
    return set(re.findall(r"(?<!\S)--?[a-z][a-z-]*", text))


def cli_breaks(old, new, run=run):
    """Run the documented commands with both interpreters."""
    found = []
    for args in (
        (),
        ("--version",),
        ("--model", "missing.onnx"),
        ("--runtime", "."),
        ("--unknown",),
    ):
        (code, out, _), (now, output, error) = run(old, *args), run(new, *args)
        shown = " ".join(("python -m koetaba", *args))
        if now != code:
            found.append(f"{shown}: exit status {code} became {now}. {error.strip()}")
        # Scores and versions may differ. The words around them may not.
        elif re.sub(r"\d[\d.]*", "N", out) != re.sub(r"\d[\d.]*", "N", output):
            found.append(f"{shown}: {out.strip()!r} became {output.strip()!r}")
    lost = flags(run(old, "--help")[1]) - flags(run(new, "--help")[1])
    return found + [f"python -m koetaba {flag}: removed" for flag in sorted(lost)]


def site(env):
    code = "import sysconfig; print(sysconfig.get_path('platlib'))"
    return subprocess.check_output([python(env), "-c", code], text=True).strip()


def main():
    old, new = map(Path, sys.argv[1:])
    found = api_breaks(site(old), site(new)) + cli_breaks(python(old), python(new))
    for line in found:
        print(line)
    if not found:
        print("OK  the Python API and CLI keep every use of the last release")
    return bool(found)


if __name__ == "__main__":
    sys.exit(main())
