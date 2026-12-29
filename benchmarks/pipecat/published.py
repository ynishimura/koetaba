"""Compare built packages with what the registries already have.

    python published.py dist [CRATE]

Prints pypi= and, with a crate, crate= as "missing" or "complete" for a workflow, so a second
run uploads only what the first one did not. Nobody can replace a published
file. If one differs from the build, this fails and the release needs another
version. It only reads, and needs no credentials.
"""

import hashlib
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

from check_dist import ROOT, check_versions


def fetch(url):
    request = urllib.request.Request(url, headers={"User-Agent": "koetaba-release"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.read().decode()
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return ""
        raise


def on_pypi(version):
    page = fetch(f"https://pypi.org/pypi/koetaba/{version}/json")
    files = json.loads(page)["urls"] if page else []
    return {file["filename"]: file["digests"]["sha256"] for file in files}


def on_crates_io(version):
    lines = fetch("https://index.crates.io/ko/et/koetaba").splitlines()
    crates = {crate["vers"]: crate["cksum"] for crate in map(json.loads, lines)}
    if version not in crates:
        return {}
    return {f"koetaba-{version}.crate": crates[version]}


def compare(built, published):
    for name in sorted(published):
        if name not in built:
            raise ValueError(f"{name} is published, but this build does not have it")
        if built[name] != published[name]:
            raise ValueError(f"{name} is published with other contents")
    return "complete" if built.keys() == published.keys() else "missing"


def digests(paths):
    return {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}


def main(dist, crate=None):
    version = check_versions(ROOT)
    packages = [*dist.glob("*.whl"), *dist.glob("*.tar.gz")]
    print(f"pypi={compare(digests(packages), on_pypi(version))}")
    if crate:
        print(f"crate={compare(digests([crate]), on_crates_io(version))}")


if __name__ == "__main__":
    try:
        main(*map(Path, sys.argv[1:]))
    except ValueError as exc:
        sys.exit(f"{exc}. Release the next version instead")
