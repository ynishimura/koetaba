"""Keep missing, stale and unreviewed files out of the release artifacts."""

import base64
import hashlib
import tarfile
import unittest
import zipfile
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from check_dist import (
    BINDING,
    ROOT,
    check_dist,
    check_sdist,
    check_versions,
    check_wheel,
    package_inputs,
)

MACHO_ARM64 = b"\xcf\xfa\xed\xfe\x0c\x00\x00\x01"
MACHO_X86_64 = b"\xcf\xfa\xed\xfe\x07\x00\x00\x01"
ELF_ARM64 = b"\x7fELF".ljust(18, b"\x00") + b"\xb7\x00"


def record(entries, name):
    """The checksums that an installer compares."""

    def digest(data):
        value = base64.urlsafe_b64encode(hashlib.sha256(data).digest())
        return value.rstrip(b"=").decode()

    rows = [
        f"{member},sha256={digest(data)},{len(data)}"
        for member, data in entries.items()
        if member != name
    ]
    return "\n".join([*rows, f"{name},,"]).encode()


class Distribution(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.directory = Path(folder.name)
        self.version = check_versions(ROOT)
        self.name = f"koetaba-{self.version}"
        self.source = self.directory / f"{self.name}.tar.gz"
        self.metadata = (
            f"Name: koetaba\nVersion: {self.version}\nLicense-Expression: MIT\n\n".encode()
            + (BINDING / "README.md").read_bytes()
        )

    def test_source_needs_every_reviewed_file_and_matching_contents(self):
        files = {name: path.read_bytes() for name, path in package_inputs().items()}
        files["PKG-INFO"] = self.metadata
        files["pyproject.toml"] += b'\nmanifest-path = "bindings/python/Cargo.toml"\n'
        files["bindings/python/Cargo.toml"] = files[
            "bindings/python/Cargo.toml"
        ].replace(b"[package]", b'[package]\nreadme = "README.md"')

        def check(entries):
            with tarfile.open(self.source, "w:gz") as archive:
                for name, data in entries.items():
                    member = tarfile.TarInfo(f"{self.name}/{name}")
                    member.size = len(data)
                    archive.addfile(member, BytesIO(data))
            check_sdist(self.source, self.version)

        check(files)
        for name in (
            "src/worker.rs",
            "python/koetaba/py.typed",
            "THIRD-PARTY-LICENSES.txt",
        ):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, name):
                check({key: value for key, value in files.items() if key != name})
        for name in (
            "src/.env",
            "voice.ogg",
            "Cargo.lock",
            "LICENSE",
            "tests/stream_parity.rs",
            "src/error.rs",
            "python/koetaba/pipecat.py",
        ):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, name):
                check(files | {name: b"stale"})

    def test_wheel_rejects_missing_adapter_and_unlisted_files(self):
        wheel = self.directory / f"{self.name}-cp311-abi3-macosx_11_0_arm64.whl"
        info = self.name + ".dist-info"
        files = {
            f"koetaba/{name}": (BINDING / "python/koetaba" / name).read_bytes()
            for name in (
                "__init__.py",
                "__main__.py",
                "_benchmark/__init__.py",
                "_benchmark/__main__.py",
                "_benchmark/audio.py",
                "_benchmark/report.py",
                "_benchmark/server.py",
                "_benchmark/summary.py",
                "_benchmark/traffic.py",
                "_doctor.py",
                "_pool.py",
                "_wire.py",
                "__init__.pyi",
                "metrics.py",
                "otel.py",
                "pipecat.py",
                "pipecat.pyi",
                "py.typed",
                "shared.py",
            )
        }
        files.update(
            {
                "koetaba/_native.abi3.so": MACHO_ARM64,
                f"{info}/licenses/LICENSE": (ROOT / "LICENSE").read_bytes(),
                f"{info}/licenses/THIRD-PARTY-LICENSES.txt": (
                    BINDING / "THIRD-PARTY-LICENSES.txt"
                ).read_bytes(),
                f"{info}/METADATA": self.metadata,
                f"{info}/WHEEL": b"Tag: cp311-abi3-macosx_11_0_arm64\n",
                f"{info}/entry_points.txt": b"[console_scripts]",
                f"{info}/sboms/koetaba-python.cyclonedx.json": b"{}",
            }
        )

        def check(entries, **changed):
            name = f"{info}/RECORD"
            entries = entries | {name: record(entries, name)} | changed
            with zipfile.ZipFile(wheel, "w") as archive:
                for name, data in entries.items():
                    archive.writestr(name, data)
            check_wheel(wheel, self.version)

        check(files)
        for home in (b"/Users/runner/", b"C:\\Users\\runneradmin\\"):
            with self.subTest(home=home), self.assertRaisesRegex(ValueError, "home"):
                check(files | {"koetaba/_native.abi3.so": home + b".cargo"})
        for name in (
            "koetaba/_pool.py",
            "koetaba/_wire.py",
            "koetaba/pipecat.py",
            "koetaba/otel.py",
            f"{info}/sboms/koetaba-python.cyclonedx.json",
        ):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, name):
                check({key: value for key, value in files.items() if key != name})
        for name in ("call.PCM", "voice.ogg", "config.local.json", "pipecat.py"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, name):
                check(files | {f"koetaba/{name}": b"unexpected"})
        for library in (MACHO_X86_64, ELF_ARM64, b"native"):
            with (
                self.subTest(library=library),
                self.assertRaisesRegex(ValueError, "library for"),
            ):
                check(files | {"koetaba/_native.abi3.so": library})
        with self.assertRaisesRegex(
            ValueError, "Incorrect checksum for koetaba/_native"
        ):
            check(files, **{"koetaba/_native.abi3.so": MACHO_ARM64 + b"damaged"})
        with self.assertRaisesRegex(ValueError, "metadata"):
            check(files | {f"{info}/METADATA": b"Version: 99.0.0\n"})
        with self.assertRaisesRegex(ValueError, "tag"):
            check(
                files | {f"{info}/WHEEL": b"Tag: cp311-abi3-manylinux_2_28_aarch64\n"}
            )

    def test_release_rejects_missing_platform_and_unrelated_builds(self):
        self.source.touch()
        for platform in (
            "manylinux_2_28_aarch64",
            "manylinux_2_28_x86_64",
            "macosx_11_0_arm64",
            "win_amd64",
        ):
            (self.directory / f"{self.name}-cp311-abi3-{platform}.whl").touch()
        with self.assertRaisesRegex(ValueError, "win_arm64"):
            check_dist(self.directory, release=True)
        (self.directory / f"{self.name}-cp311-abi3-win_arm64.whl").touch()
        with patch("check_dist.check_sdist"), patch("check_dist.check_wheel"):
            self.assertEqual(len(check_dist(self.directory, release=True)), 5)
        (self.directory / "koetaba-0.0.0.tar.gz").touch()
        with self.assertRaisesRegex(ValueError, "0.0.0"):
            check_dist(self.directory, release=True)
