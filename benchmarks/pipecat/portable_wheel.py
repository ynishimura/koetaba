"""Replace Cargo workspace paths in unsigned maturin wheel SBOM IDs."""

import base64
import csv
import hashlib
import io
import json
import re
import sys
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory


def normalize(wheel: Path):
    # Replace the same IDs in components, graph edges and binary target IDs.
    with TemporaryDirectory(dir=wheel.parent) as directory:
        tmp = Path(directory) / wheel.name
        with zipfile.ZipFile(wheel) as src:
            names = src.namelist()
            if len(set(names)) != len(names) or any(
                name.endswith(("RECORD.jws", "RECORD.p7s")) for name in names
            ):
                raise ValueError("Requires an unsigned wheel with distinct members")
            (sbom,) = [
                n
                for n in names
                if n.endswith(".dist-info/sboms/koetaba-python.cyclonedx.json")
            ]
            (record,) = [n for n in names if n.endswith(".dist-info/RECORD")]
            original = src.read(sbom)
            data = re.sub(
                rb'path\+file://[^"\r\n#]+#(?=koetaba(?:-python)?@)',
                b"koetaba-workspace:",
                original,
            )
            if b"path+file:" in data:
                raise ValueError("Unknown local dependency in SBOM")
            if data == original:
                return
            json.loads(data)
            rows = list(csv.reader(io.StringIO(src.read(record).decode())))
            (entry,) = [r for r in rows if r[0] == sbom]
            digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(
                b"="
            )
            entry[1:] = ["sha256=" + digest.decode(), str(len(data))]
            buf = io.StringIO()
            csv.writer(buf, lineterminator="\n").writerows(rows)
            updated = {sbom: data, record: buf.getvalue().encode()}
            with zipfile.ZipFile(tmp, "w") as dst:
                for item in src.infolist():
                    name = item.filename
                    dst.writestr(
                        item, updated[name] if name in updated else src.read(item)
                    )
        tmp.replace(wheel)


if __name__ == "__main__":
    (only,) = sys.argv[1:]
    normalize(Path(only))
