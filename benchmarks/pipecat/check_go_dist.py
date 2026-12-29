"""Inspect Go SDK archives against the checkout, without loading them."""

import argparse
import hashlib
import re
import runpy
import tarfile
from pathlib import Path

from check_dist import HOMES, ROOT, check_members, check_versions, machine

PLATFORMS = {
    "darwin-arm64": ("macosx", "arm64"),
    "linux-amd64": ("linux", "x86_64"),
    "linux-arm64": ("linux", "aarch64"),
}
PREFIX = "koetaba-go/"
SOURCES = runpy.run_path(str(ROOT / "scripts/package-go"))["SOURCES"]
# What the Go loader looks up in the library.
LOOKUP = re.compile(rb'(?:RESOLVE\([^,]+, |dlsym\(lib, ")(kt_\w+)')
SYMBOLS = set(LOOKUP.findall((ROOT / "bindings/go/loader.h").read_bytes()))


def check_archive(path, version):
    checksum = path.with_name(path.name + ".sha256").read_text(encoding="utf-8")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if checksum != f"{digest}  {path.name}\n":
        raise ValueError(f"Incorrect checksum for {path.name}")
    platform = path.name.removeprefix(f"koetaba-go-{version}-").removesuffix(".tar.gz")
    if platform not in PLATFORMS:
        raise ValueError(f"Unexpected platform or version: {path.name}")
    library = "lib/libkoetaba_go." + ("dylib" if platform[0] == "d" else "so")
    files = {name: ROOT / name for name in SOURCES}
    files["README.md"] = ROOT / "bindings/go/BUNDLE.md"
    expected = {PREFIX + name for name in (*files, "THIRD-PARTY-LICENSES.txt", library)}
    with tarfile.open(path, "r:gz") as archive:
        check_members(archive.getnames(), expected)
        for member in archive:
            if not member.isfile():
                raise ValueError(f"Expected a regular file: {member.name}")
            name = member.name.removeprefix(PREFIX)
            data = archive.extractfile(member).read()
            if name in files and data != files[name].read_bytes():
                raise ValueError(f"Stale archive member: {name}")
            if any(home in data for home in HOMES):
                raise ValueError(f"Build home directory embedded in {name}")
            if name == "THIRD-PARTY-LICENSES.txt" and b"MIT" not in data:
                raise ValueError("Missing license texts")
            if name == library:
                if machine(data) != PLATFORMS[platform]:
                    raise ValueError(f"{path.name} has a library for {machine(data)}")
                if missing := {s for s in SYMBOLS if s not in data}:
                    raise ValueError(f"{name} lacks {sorted(missing)}")


def check_go_dist(directory, *, release=False):
    version = check_versions(ROOT)
    archives = sorted(directory.glob("*.tar.gz"))
    found = [path.name for path in archives]
    if release:
        check_members(
            found, {f"koetaba-go-{version}-{name}.tar.gz" for name in PLATFORMS}
        )
    sums = {path.name + ".sha256" for path in archives}
    check_members([p.name for p in directory.iterdir()], {*found, *sums})
    if not archives:
        raise ValueError("No Go SDK archive")
    for path in archives:
        check_archive(path, version)
    return archives


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument(
        "--release", action="store_true", help="Require all release platforms"
    )
    args = parser.parse_args()
    for path in check_go_dist(args.directory, release=args.release):
        print(f"Verified {path.name}")
