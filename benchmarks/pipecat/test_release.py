"""Stop a release that is incomplete, mixed up or already partly published."""

import contextlib
import hashlib
import io
import json
import tarfile
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import check_go_dist
import published
from check_dist import ROOT, check_versions
from test_dist import ELF_ARM64, MACHO_ARM64, MACHO_X86_64

VERSION = check_versions(ROOT)
MACHINES = {
    "darwin-arm64": MACHO_ARM64,
    "linux-amd64": b"\x7fELF".ljust(18, b"\x00") + b"\x3e\x00",
    "linux-arm64": ELF_ARM64,
}


class Folder(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.directory = Path(folder.name)


class GoArchive(Folder):
    def write(self, platform, changed=None, version=VERSION):
        """Write an archive. A changed member of None is left out."""
        library = "dylib" if platform.startswith("darwin") else "so"
        self.library = f"lib/libkoetaba_go.{library}"
        files = {name: (ROOT / name).read_bytes() for name in check_go_dist.SOURCES}
        files["README.md"] = (ROOT / "bindings/go/BUNDLE.md").read_bytes()
        files["THIRD-PARTY-LICENSES.txt"] = b"MIT"
        files[self.library] = MACHINES[platform] + b"".join(check_go_dist.SYMBOLS)
        path = self.directory / f"koetaba-go-{version}-{platform}.tar.gz"
        with tarfile.open(path, "w:gz") as archive:
            for name, data in (files | (changed or {})).items():
                if data is not None:
                    member = tarfile.TarInfo(f"koetaba-go/{name}")
                    member.size = len(data)
                    archive.addfile(member, io.BytesIO(data))
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        self.checksum = path.with_name(path.name + ".sha256")
        self.checksum.write_text(f"{digest}  {path.name}\n")

    def check(self, **options):
        return check_go_dist.check_go_dist(self.directory, **options)

    def test_the_loader_symbols_are_known(self):
        self.assertIn(b"kt_abi_version", check_go_dist.SYMBOLS)
        self.assertIn(b"kt_export", check_go_dist.SYMBOLS)
        self.assertNotIn(b"kt_api", check_go_dist.SYMBOLS)

    def test_a_release_needs_every_platform(self):
        self.write("linux-amd64")
        self.write("linux-arm64")
        self.assertEqual(len(self.check()), 2)
        with self.assertRaisesRegex(ValueError, "darwin-arm64"):
            self.check(release=True)
        self.write("darwin-arm64")
        self.assertEqual(len(self.check(release=True)), 3)
        (self.directory / "notes.txt").touch()
        with self.assertRaisesRegex(ValueError, "notes.txt"):
            self.check(release=True)

    def test_a_damaged_download_does_not_match_its_checksum(self):
        self.write("linux-amd64")
        self.checksum.write_text("0" * 64 + self.checksum.read_text()[64:])
        with self.assertRaisesRegex(ValueError, "checksum"):
            self.check()

    def test_another_version_or_cpu_is_rejected(self):
        self.write("darwin-arm64")
        symbols = b"".join(check_go_dist.SYMBOLS)
        self.write("darwin-arm64", {self.library: MACHO_X86_64 + symbols})
        with self.assertRaisesRegex(ValueError, "x86_64"):
            self.check()
        self.write("darwin-arm64")
        self.write("linux-amd64", version="99.0.0")
        with self.assertRaisesRegex(ValueError, "99.0.0"):
            self.check()

    def test_members_are_exact(self):
        self.write("linux-amd64")
        library = MACHINES["linux-amd64"] + b"".join(check_go_dist.SYMBOLS)
        for changed, message in (
            ({"LICENSE": None}, "LICENSE"),
            ({"call.wav": b"voice"}, "call.wav"),
            ({"bindings/go/native.go": b"package old"}, "Stale"),
            ({"THIRD-PARTY-LICENSES.txt": b""}, "license"),
            ({self.library: library + b"/home/runner/work"}, "home"),
            ({self.library: library.replace(b"kt_submit", b"")}, "kt_submit"),
        ):
            with self.subTest(message), self.assertRaisesRegex(ValueError, message):
                self.write("linux-amd64", changed)
                self.check()


class Replay(Folder):
    """Run the release again after it stopped at different points."""

    def setUp(self):
        super().setUp()
        names = ("one.whl", "two.whl", "source.tar.gz")
        for name in names:
            (self.directory / name).write_text(name)
        self.crate = self.directory / f"koetaba-{VERSION}.crate"
        self.crate.write_text("crate")
        self.sha = published.digests([*map(self.directory.joinpath, names), self.crate])
        self.names = names

    def state(self, wheels=(), crate=None):
        urls = [
            {"filename": n, "digests": {"sha256": self.sha.get(n, "0")}} for n in wheels
        ]
        index = [{"vers": "0.0.1", "cksum": "0"}]
        if crate:
            index.append({"vers": VERSION, "cksum": crate})
        pages = {
            "pypi.org": json.dumps({"urls": urls}) if urls else "",
            "index.crates.io": "\n".join(map(json.dumps, index)),
        }
        output = io.StringIO()
        with (
            patch.object(published, "fetch", lambda url: pages[url.split("/")[2]]),
            contextlib.redirect_stdout(output),
        ):
            published.main(self.directory, self.crate)
        return dict(line.split("=") for line in output.getvalue().splitlines())

    def test_only_unpublished_packages_are_uploaded(self):
        crate = self.sha[self.crate.name]
        for wheels, uploaded, pypi, crates in (
            ((), None, "missing", "missing"),
            (self.names[:1], None, "missing", "missing"),
            (self.names, None, "complete", "missing"),
            (self.names, crate, "complete", "complete"),
        ):
            with self.subTest(wheels=wheels, crate=uploaded):
                self.assertEqual(
                    self.state(wheels, uploaded), {"pypi": pypi, "crate": crates}
                )

    def test_a_published_file_from_another_build_stops_the_release(self):
        with self.assertRaisesRegex(ValueError, "other contents"):
            self.state(crate="0" * 64)
        with self.assertRaisesRegex(ValueError, "does not have"):
            self.state(["three.whl"])
        self.sha["one.whl"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "other contents"):
            self.state(["one.whl"])

    def test_a_registry_failure_is_not_an_unpublished_version(self):
        error = published.urllib.error.HTTPError
        with patch.object(published.urllib.request, "urlopen") as urlopen:
            urlopen.side_effect = error("https://pypi.org", 404, "", {}, io.BytesIO())
            self.assertEqual(published.on_pypi(VERSION), {})
            urlopen.side_effect = error("https://pypi.org", 503, "", {}, io.BytesIO())
            with self.assertRaises(error):
                published.on_pypi(VERSION)


class Workflows(unittest.TestCase):
    def test_the_install_check_cannot_change_anything(self):
        for path in (".github/workflows/install.yml", "scripts/check-published"):
            text = (ROOT / path).read_text(encoding="utf-8")
            for word in (
                ": write",
                "secrets.",
                "environment:",
                "publish --",
                "git push",
            ):
                self.assertNotIn(word, text, path)


if __name__ == "__main__":
    unittest.main()
