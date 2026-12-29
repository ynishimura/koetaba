"""Inspect local Python distributions against the checkout, without installing them."""

import argparse
import base64
import csv
import hashlib
import re
import tarfile
import tomllib
import zipfile
from email.parser import BytesHeaderParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BINDING = ROOT / "bindings/python"
# Release validation runs on Linux and also inspects the other builders.
HOMES = (
    bytes(Path.home()) + b"/",
    b"/home/runner/",
    b"/Users/runner/",
    b"C:\\Users\\runneradmin\\",
)
# These name the version of the Go module or its archive.
GO_FILES = (
    "bindings/go/BUNDLE.md",
    "bindings/go/README.md",
    "examples/go/go.mod",
    "examples/livekit-go/go.mod",
    "integrations/livekit-go/README.md",
    "integrations/livekit-go/go.mod",
)
GO_VERSION = re.compile(
    r"koetaba/(?:bindings/go|integrations/livekit-go)[@/ ]v([\d.]+\d)"
    r"|koetaba-go-([\d.]+\d)-"
)


def check_versions(root):
    def version(path, section):
        return tomllib.loads((root / path).read_text())[section]["version"]

    versions = {
        version("Cargo.toml", "package"),
        version("bindings/python/Cargo.toml", "package"),
        version("bindings/python/pyproject.toml", "project"),
    }
    if len(versions) != 1:
        raise ValueError(f"Rust and Python package versions differ: {sorted(versions)}")
    version = versions.pop()
    for name in GO_FILES:
        text = (root / name).read_text(encoding="utf-8")
        found = {a or b for a, b in GO_VERSION.findall(text)}
        if found != {version}:
            raise ValueError(f"{name} names {sorted(found)} instead of {version}")
    return version


def machine(data):
    """Return the system and CPU that a shared library was built for."""
    if data[:4] == b"\x7fELF":
        cpus = {62: "x86_64", 183: "aarch64"}
        return "linux", cpus.get(int.from_bytes(data[18:20], "little"))
    if data[:4] == b"\xcf\xfa\xed\xfe":
        cpus = {0x01000007: "x86_64", 0x0100000C: "arm64"}
        return "macosx", cpus.get(int.from_bytes(data[4:8], "little"))
    if data[:2] == b"MZ":
        header = int.from_bytes(data[60:64], "little")
        cpus = {0x8664: "amd64", 0xAA64: "arm64"}
        return "win", cpus.get(int.from_bytes(data[header + 4 : header + 6], "little"))
    return None, None


def check_record(archive, name):
    """Compare every member with its checksum, like an installer does."""
    rows = list(csv.reader(archive.read(name).decode().splitlines()))
    check_members([row[0] for row in rows], set(archive.namelist()))
    for member, digest, size in rows:
        data = archive.read(member)
        found = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=")
        wanted = f"sha256={found.decode()}", str(len(data))
        if member != name and (digest, size) != wanted:
            raise ValueError(f"Incorrect checksum for {member}")


def package_inputs():
    """Map the reviewed build inputs to the paths maturin writes in an sdist."""
    files = {}
    for path in (ROOT / "scripts/package-inputs").read_text().splitlines():
        name = path
        if (
            path.startswith("bindings/python/python/")
            or path == "bindings/python/pyproject.toml"
        ):
            name = path.removeprefix("bindings/python/")
        files[name] = ROOT / path
    files["bindings/python/LICENSE"] = ROOT / "LICENSE"
    for name in ("README.md", "THIRD-PARTY-LICENSES.txt"):
        files[name] = BINDING / name
    return files


def check_members(names, expected):
    actual = set(names)
    if len(names) != len(actual):
        raise ValueError("Duplicate package members")
    if actual != expected:
        raise ValueError(
            f"Missing members: {sorted(expected - actual)}, "
            f"unexpected members: {sorted(actual - expected)}"
        )


def check_metadata(data, version):
    headers = BytesHeaderParser().parsebytes(data)
    if headers["Name"] != "koetaba" or headers["Version"] != version:
        raise ValueError(f"Expected metadata for koetaba {version}")
    if headers["License-Expression"] != "MIT":
        raise ValueError("Missing MIT license expression")
    if (
        data.partition(b"\n\n")[2].rstrip()
        != (BINDING / "README.md").read_bytes().rstrip()
    ):
        raise ValueError("Package description differs from the Python readme")


def check_sdist(path, version):
    prefix = f"koetaba-{version}/"
    files = package_inputs()
    expected = {prefix + name for name in [*files, "PKG-INFO"]}
    with tarfile.open(path, "r:gz") as archive:
        check_members(archive.getnames(), expected)
        for member in archive:
            if not member.isfile():
                raise ValueError(f"Expected a regular file: {member.name}")
            name = member.name.removeprefix(prefix)
            with archive.extractfile(member) as source:
                data = source.read()
            if name == "PKG-INFO":
                check_metadata(data, version)
                continue
            original = files[name].read_bytes()
            # Maturin relocates pyproject.toml and makes the crate readme explicit.
            if name in ("pyproject.toml", "bindings/python/Cargo.toml"):
                original = tomllib.loads(original.decode())
                if name == "pyproject.toml":
                    original["tool"]["maturin"]["manifest-path"] = (
                        "bindings/python/Cargo.toml"
                    )
                else:
                    original["package"].setdefault("readme", "README.md")
                data = tomllib.loads(data.decode())
            if original != data:
                raise ValueError(f"Source distribution differs from {name}")


def check_wheel(path, version):
    info = f"koetaba-{version}.dist-info"
    files = {
        name.removeprefix("python/"): source
        for name, source in package_inputs().items()
        if name.startswith("python/")
    }
    files[f"{info}/licenses/LICENSE"] = ROOT / "LICENSE"
    files[f"{info}/licenses/THIRD-PARTY-LICENSES.txt"] = (
        BINDING / "THIRD-PARTY-LICENSES.txt"
    )
    native = "_native.pyd" if "-win_" in path.name else "_native.abi3.so"
    expected = set(files) | {
        f"koetaba/{native}",
        f"{info}/METADATA",
        f"{info}/WHEEL",
        f"{info}/RECORD",
        f"{info}/entry_points.txt",
        f"{info}/sboms/koetaba-python.cyclonedx.json",
    }
    with zipfile.ZipFile(path) as archive:
        check_members(archive.namelist(), expected)
        for name in archive.namelist():
            data = archive.read(name)
            if name in files and data != files[name].read_bytes():
                raise ValueError(f"Stale wheel member: {name}")
            if name.endswith(".cyclonedx.json") and b"path+file:" in data:
                raise ValueError(f"Workspace path embedded in {name}")
            if any(home in data for home in HOMES):
                raise ValueError(f"Build home directory embedded in {name}")
        check_metadata(archive.read(f"{info}/METADATA"), version)
        wheel = BytesHeaderParser().parsebytes(archive.read(f"{info}/WHEEL"))
        platforms = path.stem.rsplit("-", 1)[1].split(".")
        if set(wheel.get_all("Tag", [])) != {f"cp311-abi3-{p}" for p in platforms}:
            raise ValueError(f"Wheel tags differ from {path.name}")
        system, cpu = machine(archive.read(f"koetaba/{native}"))
        for platform in platforms:
            # manylinux_2_28_x86_64, macosx_11_0_arm64, win_amd64
            if not (system and system in platform and platform.endswith(cpu or "?")):
                raise ValueError(f"{path.name} has a library for {system} {cpu}")
        check_record(archive, f"{info}/RECORD")


def check_dist(directory, *, release=False):
    version = check_versions(ROOT)
    source = directory / f"koetaba-{version}.tar.gz"
    wheels = sorted(directory.glob(f"koetaba-{version}-cp311-abi3-*.whl"))
    check_members(list(directory.iterdir()), {source, *wheels})
    if release:
        # Each platform in the release matrix must contribute one wheel.
        for pattern in (
            "manylinux*_x86_64",
            "manylinux*_aarch64",
            "macosx*_arm64",
            "win_amd64",
            "win_arm64",
        ):
            matches = [p for p in wheels if p.match(f"*-{pattern}.whl")]
            if len(matches) != 1:
                raise ValueError(f"Expected one {pattern} wheel, found {len(matches)}")
    if len(wheels) != (5 if release else 1):
        raise ValueError(f"Unexpected wheel count: {len(wheels)}")
    check_sdist(source, version)
    for wheel in wheels:
        check_wheel(wheel, version)
    return wheels


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "directory", type=Path, nargs="?", help="Omit it to print the common version"
    )
    parser.add_argument(
        "--release", action="store_true", help="Require all release platforms"
    )
    args = parser.parse_args()
    if not args.directory:
        raise SystemExit(print(check_versions(ROOT)))
    for wheel in check_dist(args.directory, release=args.release):
        print(f"Verified {wheel.name} and its source distribution")
