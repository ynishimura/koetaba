"""Fake commands for the script tests."""

from pathlib import Path


def stub(path, body):
    path.with_name(path.name + ".body").write_text(body + "\n")
    if not path.exists():
        path.symlink_to(Path(__file__).with_name("stub.sh"))
