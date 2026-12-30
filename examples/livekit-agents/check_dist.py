"""Verify the two plugin archives against the checkout before publishing."""

import argparse
import hashlib
import tarfile
import tomllib
import zipfile
from email.parser import BytesHeaderParser
from pathlib import Path

HERE = Path(__file__).resolve().parent
NAME = "koetaba-livekit-agents"
PACKAGE = "livekit/plugins/koetaba"


def check_metadata(data, project):
    meta = BytesHeaderParser().parsebytes(data)
    expected = project["dependencies"] + [
        f"{requirement} ; extra == 'silero'"
        for requirement in project["optional-dependencies"]["silero"]
    ]
    if (
        meta["Name"] != NAME
        or meta["Version"] != project["version"]
        or meta["License-Expression"] != "MIT"
        or meta["Requires-Python"].replace(" ", "") != project["requires-python"]
        or sorted(meta.get_all("Requires-Dist", [])) != sorted(expected)
        or meta.get_all("Provides-Extra") != ["silero"]
        or data.partition(b"\n\n")[2].rstrip()
        != (HERE / "PYPI.md").read_bytes().rstrip()
    ):
        raise ValueError("Unexpected plugin metadata")


def check_files(files, expected):
    if set(files) != set(expected):
        raise ValueError(f"Unexpected or missing paths: {set(files) ^ set(expected)}")
    for name, path in expected.items():
        if path and files[name] != (HERE / path).read_bytes():
            raise ValueError(f"Stale package member: {name}")


def check(directory, tag=None):
    config = tomllib.loads((HERE / "pyproject.toml").read_text())
    project = config["project"]
    version = project["version"]
    if tag is not None and tag != f"v-livekit-agents-{version}":
        raise ValueError(f"Tag does not match plugin version {version}")
    stem = f"{NAME.replace('-', '_')}-{version}"
    wheel = directory / f"{stem}-py3-none-any.whl"
    source = directory / f"{stem}.tar.gz"
    if set(directory.iterdir()) - {directory / ".gitignore"} != {wheel, source}:
        raise ValueError("Expected exactly the plugin wheel and source archive")
    code = {
        f"{PACKAGE}/{file}": f"src/{PACKAGE}/{file}"
        for file in (
            "__init__.py",
            "__main__.py",
            "vad.py",
            "worker.py",
            "_replay/__init__.py",
            "_replay/checks.py",
            "_replay/jobs.py",
            "_replay/series.py",
        )
    }
    info = f"{stem}.dist-info"
    with zipfile.ZipFile(wheel) as archive:
        members = [m for m in archive.infolist() if not m.is_dir()]
        files = {m.filename: archive.read(m) for m in members}
        if len(files) != len(members):
            raise ValueError("Duplicate wheel member")
        check_files(
            files,
            {
                **code,
                f"{info}/licenses/LICENSE": "LICENSE",
                f"{info}/METADATA": None,
                f"{info}/WHEEL": None,
                f"{info}/RECORD": None,
            },
        )
        check_metadata(files[f"{info}/METADATA"], project)
        headers = BytesHeaderParser().parsebytes(files[f"{info}/WHEEL"])
        if headers.get_all("Tag") != ["py3-none-any"]:
            raise ValueError("Expected a pure Python wheel")
    with tarfile.open(source, "r:gz") as archive:
        files = {}
        for member in archive:
            if member.isdir():
                continue
            name = member.name.removeprefix(f"{stem}/")
            if name == member.name or name in files or not member.isfile():
                raise ValueError(f"Invalid source member: {member.name}")
            files[name] = archive.extractfile(member).read()
        check_files(
            files,
            {
                **{path: path for path in code.values()},
                "LICENSE": "LICENSE",
                "PYPI.md": "PYPI.md",
                "pyproject.toml.orig": "pyproject.toml",
                "pyproject.toml": None,
                "PKG-INFO": None,
            },
        )
        if tomllib.loads(files["pyproject.toml"].decode()) != config:
            raise ValueError("Source manifest differs from the checkout")
        check_metadata(files["PKG-INFO"], project)
    for artifact in (wheel, source):
        print(f"{hashlib.sha256(artifact.read_bytes()).hexdigest()}  {artifact.name}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--tag")
    args = parser.parse_args()
    check(args.directory, args.tag)
