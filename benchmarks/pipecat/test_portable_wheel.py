"""Keep the CycloneDX graph and wheel hashes in sync across build hosts."""

import base64
import hashlib
import json
import unittest
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory

from portable_wheel import normalize


class PortableWheel(unittest.TestCase):
    def test_local_components_and_record(self):
        with TemporaryDirectory() as root:
            wheel = Path(root) / "test.whl"
            sbom = "test.dist-info/sboms/koetaba-python.cyclonedx.json"
            record = "test.dist-info/RECORD"
            a = "path+file:///home/runner/x#koetaba@0.1.0"
            b = "path+file:///D:/a/x/bindings/python#koetaba-python@0.1.0"
            body = json.dumps(
                {
                    "components": [{"bom-ref": a}, {"bom-ref": b}],
                    "dependencies": [{"ref": b, "dependsOn": [a, "registry:c"]}],
                }
            ).encode()
            with zipfile.ZipFile(wheel, "w") as out:
                out.writestr("unrelated", b"unchanged")
                out.writestr(sbom, body)
                out.writestr(record, f"{sbom},sha256=old,1\n{record},,\n")
            normalize(wheel)
            with zipfile.ZipFile(wheel) as out:
                self.assertEqual(out.read("unrelated"), b"unchanged")
                contents = out.read(sbom)
                self.assertNotIn(b"path+file:", contents)
                doc = json.loads(contents)
                core, binding = (item["bom-ref"] for item in doc["components"])
                self.assertNotEqual(core, binding)
                self.assertEqual(
                    doc["dependencies"],
                    [{"ref": binding, "dependsOn": [core, "registry:c"]}],
                )
                digest = (
                    base64.urlsafe_b64encode(hashlib.sha256(contents).digest())
                    .decode()
                    .rstrip("=")
                )
                self.assertIn(
                    f"{sbom},sha256={digest},{len(contents)}", out.read(record).decode()
                )

    def test_unknown_local_reference_is_an_error(self):
        with TemporaryDirectory() as root:
            wheel = Path(root) / "test.whl"
            with zipfile.ZipFile(wheel, "w") as out:
                out.writestr(
                    "test.dist-info/sboms/koetaba-python.cyclonedx.json",
                    b'{"ref":"path+file:///home/example#unknown@1"}',
                )
                out.writestr("test.dist-info/RECORD", "")
            original = wheel.read_bytes()
            with self.assertRaises(ValueError):
                normalize(wheel)
            self.assertEqual(wheel.read_bytes(), original)
