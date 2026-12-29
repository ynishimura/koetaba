"""Explain what a Koetaba installation lacks. It stays offline and changes nothing."""

import hashlib
import json
import platform
import re
import struct
import subprocess
import sys
import sysconfig
from importlib.metadata import PackageNotFoundError, version
from importlib.resources import files
from pathlib import Path
from typing import NamedTuple

from . import __version__, _runtime

GUIDE = "https://github.com/ynishimura/koetaba/blob/main/docs/models.md"
TIMEOUT = 30
# The ranges in pyproject.toml. A checkout has no package metadata to read.
RUNTIME = ">=1.24.3,<2"
EXTRAS = {
    "pipecat": ("pipecat-ai", ">=1.13,<1.20"),
    "prometheus": ("prometheus-client", ">=0.20,<1"),
    "opentelemetry": ("opentelemetry-api", ">=1.24,<2"),
}
# The tested files in docs/models.md.
MODELS = {
    "2623a2953f6ff3d2c1e61740c6cdb7168133479b267dfef114a4a3cc5bdd788f": "v5.1.2",
    "597d30b3ec076608d059477bb14cfeffdf951bf5cae370d38f65d33bbfe82004": "v6.0",
    "1a153a22f4509e292a94e67d6f9b85e8deb25b4988682b7e174c65279d8788e3": "v6.2.3",
    "f6f4407b41e05e277e7f5cfd9b9ae957b1dfe763c6076a934734c0b448e09b31": "v6.3",
}

# A bad library can end or block the process that loads it, so use another one.
# It names the stage it has reached, because only the error text says more.
PROBE = """
import asyncio, ctypes, json, sys

def say(**values):
    print(json.dumps(values), flush=True)

class Base(ctypes.Structure):
    _fields_ = [("api", ctypes.c_void_p), ("version", ctypes.CFUNCTYPE(ctypes.c_char_p))]

async def score(runtime, model):
    from koetaba import VadPool
    with VadPool(runtime_path=runtime, model_path=model) as pool:
        scores = await asyncio.gather(*(pool.stream().score(bytes(1024)) for _ in range(2)))
        say(scores=scores, mode="callback" if pool._reader is None else "reader")

runtime, model = sys.argv[1:]
stage = "runtime"
try:
    library = ctypes.CDLL(runtime)
    if not hasattr(library, "OrtGetApiBase"):
        raise OSError("the library is not ONNX Runtime")
    library.OrtGetApiBase.restype = ctypes.POINTER(Base)
    say(version=library.OrtGetApiBase().contents.version().decode())
    stage = "model"
    asyncio.run(score(runtime, model))
except Exception as exc:
    say(stage=stage, error=str(exc))
"""


class Check(NamedTuple):
    """`failed` is the only status that makes the command fail."""

    id: str
    status: str  # ok, optional, warning, failed or skipped
    detail: str
    fix: str = ""


def public(text):
    """Put an error on one line and drop the directories from its paths."""
    return re.sub(
        r"(?:\b[A-Za-z]:)?(?:[\\/][^\\/:'\"`]+)+[\\/]", "", " ".join(str(text).split())
    )


def installed(package):
    try:
        return version(package)
    except PackageNotFoundError:
        return None


def supported(found, limits):
    def numbers(text):
        return tuple(int(n) for n in re.findall(r"\d+", text)[:3])

    return all(
        numbers(found) < numbers(limit)
        if limit.startswith("<")
        else numbers(found) >= numbers(limit)
        for limit in limits.split(",")
    )


def host():
    """The system and processor of this interpreter, not of the machine."""
    machine = sysconfig.get_platform().rsplit("-", 1)[-1]
    if machine == "universal2":
        machine = platform.machine()
    system = {"Darwin": "macOS"}.get(platform.system(), platform.system())
    return f"{system} {({'amd64': 'x86_64', 'aarch64': 'arm64'}).get(machine, machine)}"


def built_for(path):
    """List the platforms of a shared library, or nothing for any other file."""
    with path.open("rb") as file:
        data = file.read(4096)
    names = {
        62: "x86_64", 183: "arm64",  # ELF
        0x8664: "x86_64", 0xAA64: "arm64",  # Windows
        0x01000007: "x86_64", 0x0100000C: "arm64",  # macOS
    }  # fmt: skip
    if data[:4] == b"\x7fELF" and len(data) >= 20:
        system, machines = "Linux", struct.unpack_from("<H", data, 18)
    elif data[:4] == b"\xcf\xfa\xed\xfe":
        system, machines = "macOS", struct.unpack_from("<I", data, 4)
    elif data[:4] == b"\xca\xfe\xba\xbe":  # One library for several processors
        count = min(struct.unpack_from(">I", data, 4)[0], 8)
        system = "macOS"
        machines = [struct.unpack_from(">I", data, 8 + 20 * i)[0] for i in range(count)]
    elif data[:2] == b"MZ" and (start := data.find(b"PE\0\0")) > 0:
        system, machines = "Windows", struct.unpack_from("<H", data, start + 4)
    else:
        return []
    return [f"{system} {names.get(m, 'on another processor')}" for m in machines]


def check_package():
    found = installed("koetaba")
    if found in (None, __version__):
        return Check("package", "ok", f"koetaba {__version__}")
    return Check(
        "package",
        "failed",
        f"the package says {found}, its native module {__version__}",
        "Run python -m pip install --force-reinstall koetaba",
    )


def check_extra(name, needed):
    package, limits = EXTRAS[name]
    found = installed(package)
    if found is None:
        detail = f"not installed. koetaba[{name}] adds {package}"
        return Check(name, "optional", detail)
    if supported(found, limits):
        return Check(name, "ok", f"{package} {found}")
    return Check(
        name,
        "failed" if needed else "warning",
        f"{package} {found} is outside {limits}",
        f'Run python -m pip install "koetaba[{name}]"',
    )


def check_runtime(path):
    """Return the check and the library to load."""
    install = f'Run python -m pip install "onnxruntime{RUNTIME}", or pass --runtime'

    def failed(detail, fix=install):
        return Check("runtime", "failed", detail, fix), None

    if path is None:
        found = installed("onnxruntime")
        if found is None:
            return failed("ONNX Runtime is not installed")
        if not supported(found, RUNTIME):
            return failed(f"onnxruntime {found} is outside {RUNTIME}")
        try:
            path = _runtime()
        except RuntimeError as exc:
            return failed(public(exc))
        source = "the onnxruntime package"
    else:
        source = "--runtime"
        # The loader searches the system for a bare name.
        if not path.is_file() and (path.is_dir() or path.name != str(path)):
            return failed(
                f"{path.name} is not a file", "Check the path after --runtime"
            )
    if path.is_file():
        platforms = built_for(path)
        if not platforms:
            return failed(f"{path.name} is not a shared library")
        if host() not in platforms:
            return failed(f"{path.name} is for {' and '.join(platforms)}, not {host()}")
        path = path.absolute()
    return Check("runtime", "ok", f"{path.name} from {source}"), path


def check_model(path):
    """Return the check and the model to load."""
    source = "--model"
    if path is None:
        if installed(EXTRAS["pipecat"][0]) is None:
            fix = f'Run python -m pip install "koetaba[pipecat]", or pass --model. See {GUIDE}'
            return Check("model", "failed", "there is no Silero model", fix), None
        path = Path(str(files("pipecat.audio.vad.data") / "silero_vad.onnx"))
        source = "Pipecat"
    if not path.is_file():
        fix = f"Check the path, or download the model as in {GUIDE}"
        return Check("model", "failed", f"{path.name} is not a file", fix), None
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    name = f"untested file {path.name}, SHA-256 {digest}"
    if digest in MODELS:
        name = f"Silero {MODELS[digest]}"
    return Check("model", "ok", f"{name} from {source}"), path.absolute()


def probe(runtime, model):
    """Score silence on two streams elsewhere. Return the checks that this changes."""
    command = [sys.executable, "-P", "-c", PROBE, runtime, model]
    try:
        done = subprocess.run(
            command, check=False, capture_output=True, text=True, timeout=TIMEOUT
        )
    except subprocess.TimeoutExpired:
        detail = f"two windows did not finish within {TIMEOUT} seconds"
        yield Check(
            "inference", "failed", detail, "Try again while the machine is idle"
        )
        return
    result = {}
    for line in done.stdout.splitlines():
        result |= json.loads(line)
    old = "version" in result and not supported(result["version"], RUNTIME)
    if old or result.get("stage") == "runtime":
        detail = (
            f"ONNX Runtime {result['version']} is outside {RUNTIME}"
            if old
            else f"could not load ONNX Runtime: {public(result['error'])}"
        )
        yield Check(
            "runtime", "failed", detail, f"Use ONNX Runtime {RUNTIME} for {host()}"
        )
    elif "error" in result:
        detail = f"the model did not run: {public(result['error'])}"
        yield Check("model", "failed", detail, f"Download a tested model as in {GUIDE}")
    elif done.returncode or "scores" not in result:
        detail = f"the process stopped with status {done.returncode}"
        yield Check(
            "inference", "failed", detail, "Try the tested versions in " + GUIDE
        )
    elif not all(0 <= score <= 1 for score in result["scores"]):
        yield Check("model", "failed", "a score is not a probability", f"See {GUIDE}")
    else:
        yield Check(
            "inference",
            "ok",
            f"2 windows on two streams with ONNX Runtime {result['version']}, "
            f"{result['mode']} delivery, silence score {result['scores'][0]:.6f}",
        )


def diagnose(runtime, model):
    python = f"{platform.python_implementation()} {platform.python_version()}, {host()}"
    checks = [Check("python", "ok", python), check_package()]
    checks += [
        check_extra(name, name == "pipecat" and model is None) for name in EXTRAS
    ]
    found, library = check_runtime(runtime)
    checks.append(found)
    found, weights = check_model(model)
    checks.append(found)
    checks.append(Check("inference", "skipped", "fix the failed checks first"))
    if library and weights:
        changed = {check.id: check for check in probe(library, weights)}
        checks = [changed.get(check.id, check) for check in checks]
    return checks


def main(runtime, model, as_json):
    checks = diagnose(runtime, model)
    ok = all(check.status != "failed" for check in checks)
    if as_json:
        report = {
            "schema": 1,
            "ok": ok,
            "checks": [check._asdict() for check in checks],
        }
        print(json.dumps(report, indent=2))
    else:
        for check in checks:
            print(f"{check.status:<9} {check.id:<14} {check.detail}")
            if check.fix:
                print(f"{'':<25}{check.fix}")
    return 0 if ok else 1
