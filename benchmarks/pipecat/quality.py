"""Run all independent checks. Missing evidence cannot earn a passing score."""

import argparse
import hashlib
import json
import math
import os
import subprocess
import tarfile
import tempfile
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from itertools import product
from pathlib import Path

from capacity import evaluate, fingerprint
from check_dist import check_dist

BENCH = Path("benchmarks/pipecat")
LIVEKIT = Path("examples/livekit")
AGENTS = Path("examples/livekit-agents")
OBSERVABILITY = Path("examples/observability")
ROOT = Path(__file__).resolve().parents[2]
# macOS verifies every copied library on its first import, which takes about
# nine seconds for LiveKit Agents. Links to the uv cache are verified once.
LINKED = ("env", "UV_LINK_MODE=symlink")


def command(*args, allow_findings=False):
    result = subprocess.run(
        args, check=False, capture_output=True, text=True, timeout=600
    )
    if result.returncode and not (allow_findings and result.returncode == 1):
        tail = (result.stdout + result.stderr)[-1200:]
        raise RuntimeError(f"{args[0]} exited {result.returncode}: {tail}")
    return result


def together(checks):
    with ThreadPoolExecutor() as pool:
        return list(pool.map(lambda check: check(), checks))


def run_ci():
    command("mise", "run", "--force", "rust", ":::", "unit", ":::", "pipecat")
    return "Rust, reports, lifecycle, real calls and differential Silero checks passed"


def lint():
    command("mise", "run", "--force", "lint")
    return "Ruff, ShellCheck, actionlint and zizmor passed"


def install(python, constraints, *packages):
    pip = (*LINKED, "uv", "pip", "install", "--python", python)
    try:
        # The constraints fix every version, so the cache gives the same
        # result without asking the index about each package.
        command(*pip, "--constraints", constraints, *packages, "--offline")
    except RuntimeError:
        command(*pip, "--constraints", constraints, *packages)
    command("uv", "pip", "check", "--python", python)


def check_pipecat_install(wheel):
    # Resolve the wheel's own extra. Constraints keep the audited dependencies
    # without supplying modules the wheel might have forgotten to declare.
    with tempfile.TemporaryDirectory() as directory:
        env = Path(directory) / "venv"
        python = env / "bin/python"
        constraints = Path(directory) / "constraints.txt"
        command(
            "uv",
            "export",
            "--offline",
            "--locked",
            "--project",
            BENCH,
            "--no-dev",
            "--no-emit-project",
            "--output-file",
            constraints,
        )
        command("uv", "venv", "--offline", "--python", BENCH / ".venv/bin/python", env)
        install(python, constraints, f"koetaba[pipecat] @ {wheel.resolve().as_uri()}")
        command(python, "-I", "-m", "koetaba")
        # Keep the script directory for local test helpers. The example apps
        # also spawn Python children, so clear the source import path for all.
        together(
            partial(command, "env", "-u", "PYTHONPATH", python, "-E", BENCH / f"{check}.py")
            for check in ("compatibility", "migration", "lifecycle", "doctor", "benchmark_cli")
        )


def wheel_assets(venv):
    site = venv / "Lib/site-packages"
    if site.is_dir():
        runtime = site / "onnxruntime/capi/onnxruntime.dll"
    else:
        (site,) = (venv / "lib").glob("python*/site-packages")
        (runtime,) = (site / "onnxruntime/capi").glob("libonnxruntime.*")
    model = site / "pipecat/audio/vad/data/silero_vad.onnx"
    return runtime, model


def native_scores(runtime, model):
    native = command(
        "cargo",
        "run",
        "--quiet",
        "--locked",
        "--example",
        "pcm",
        "--",
        runtime,
        model,
    )
    rows = [line.split() for line in native.stdout.splitlines()]
    if [token for token, _ in rows] != ["0", "1", "2"]:
        raise ValueError("Unexpected native token sequence")
    return rows


def check_base_install(wheel, python, runtime, model, rows):
    command(
        *LINKED,
        "uv",
        "run",
        "--offline",
        "--isolated",
        "--no-project",
        "--python",
        python,
        "--with",
        wheel,
        "python",
        "-I",
        BENCH / "standalone.py",
        runtime,
        model,
        *(score for _, score in rows),
    )


def check_agents(wheel, runtime, model):
    # Install both local wheels without editable imports or registry fallback.
    project = wheel.parent / "agents"
    command("uv", "build", "--wheel", "--out-dir", project, AGENTS)
    (plugin,) = project.glob("koetaba_livekit_agents-*.whl")
    venv = project / "venv"
    python = venv / "bin/python"
    command(
        *LINKED, f"UV_PROJECT_ENVIRONMENT={venv}",
        "uv", "sync", "--locked", "--no-install-project",
        "--no-install-package", "koetaba", "--project", AGENTS,
    )
    command(
        *LINKED,
        "uv", "pip", "install", "--no-index", "--no-deps", "--python", python, wheel, plugin,
    )
    command("uv", "pip", "check", "--python", python)
    together(
        partial(
            command,
            "env",
            f"ORT_LIBRARY={runtime.absolute()}",
            f"SILERO_MODEL={model.absolute()}",
            f"KOETABA_TEST_BACKEND={backend}",
            python,
            script,
        )
        for script, backend in (
            (BENCH / "shared_worker.py", ""),  # Covers both backends in one run.
            *product((AGENTS / "check.py", AGENTS / "check_shared.py"), ("onnxruntime", "native")),
        )
    )


def check_observability(wheel, base_python, runtime, model):
    """Exercise the wheel's declared extras, with audited SDK versions."""
    with tempfile.TemporaryDirectory() as directory:
        env = Path(directory) / "venv"
        python = env / "bin/python"
        constraints = Path(directory) / "constraints.txt"
        command(
            "uv", "export", "--locked", "--project", OBSERVABILITY,
            "--no-emit-project", "--output-file", constraints,
        )
        command("uv", "venv", "--python", base_python, env)
        install(
            python,
            constraints,
            f"koetaba[prometheus,opentelemetry] @ {wheel.resolve().as_uri()}",
            "opentelemetry-sdk",
        )
        command(
            python, "-I", OBSERVABILITY / "check.py",
            runtime.absolute(), model.absolute(),
        )
        # Too short for numbers, but every mode must export every window.
        command(
            python, "-I", OBSERVABILITY / "overhead.py",
            runtime.absolute(), model.absolute(),
            "--calls=4", "--seconds=1", "--idle=0.5", "--every=0.2", "--rounds=1",
        )
        command(
            python, "-m", "unittest", "discover", "-s", BENCH,
            "-p", "test_metrics.py",
        )


def check_go_bundle(runtime, model, reference):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        command("./scripts/package-go", root)
        (archive,) = root.glob("koetaba-go-*.tar.gz")
        checksum = hashlib.sha256(archive.read_bytes()).hexdigest()
        if archive.with_suffix(".gz.sha256").read_text() != f"{checksum}  {archive.name}\n":
            raise ValueError("Incorrect Go SDK checksum")
        with tarfile.open(archive) as bundle:
            bundle.extractall(root, filter="data")
        sdk = root / "koetaba-go"
        (library,) = (sdk / "lib").glob("libkoetaba_go.*")
        app = root / "client"
        # Build before providing any shared library paths. Use go directly,
        # without mise, the checkout, a module proxy or a Rust build.
        go = Path(command("go", "env", "GOROOT").stdout.strip()) / "bin/go"
        command(
            "env", "-u", "KOETABA_LIBRARY",
            "PATH=/usr/bin:/bin", "GOWORK=off", "GOPROXY=off", "GOTOOLCHAIN=local",
            go, "-C", sdk / "examples/go", "build", "-o", app, ".",
        )
        result = command(
            "env", f"KOETABA_LIBRARY={library}", app, runtime.absolute(), model.absolute()
        )
        rows = [line.split() for line in result.stdout.splitlines()]
        if [row[:2] for row in rows] != [
            ["stream=0", "token=0"], ["stream=1", "token=1"], ["stream=0", "token=2"]
        ]:
            raise ValueError("Packed Go SDK did not return all expected scores")
        for row, (_, expected) in zip(rows, reference, strict=True):
            if len(row) != 3 or not math.isclose(
                float(row[2].removeprefix("score=")), float(expected), abs_tol=1e-6
            ):
                raise ValueError(f"Packed Go SDK disagrees with Rust at {row[:2]}")


def check_wheel(runtime, model, rows):
    with tempfile.TemporaryDirectory() as directory:
        command("./scripts/package", directory)
        (wheel,) = check_dist(Path(directory))
        python = BENCH / ".venv/bin/python"
        together([
            partial(check_base_install, wheel, python, runtime, model, rows),
            partial(check_pipecat_install, wheel),
            partial(check_agents, wheel, runtime, model),
            partial(check_observability, wheel, BENCH / ".venv/bin/python", runtime, model),
            partial(
                command,
                *LINKED,
                "uv",
                "run",
                "--locked",
                "--isolated",
                "--project",
                LIVEKIT,
                "--with",
                wheel,
                "python",
                "-E",
                LIVEKIT / "check.py",
                runtime,
                model,
            ),
        ])


def packaging():
    command("mise", "run", "speech")
    command("uv", "sync", "--frozen", "--project", BENCH)
    runtime, model = wheel_assets(BENCH / ".venv")
    rows = native_scores(runtime, model)
    # Only the wheel's own checks have to wait for its build.
    together([
        partial(command, "uv", "lock", "--check", "--project", BENCH),
        partial(check_wheel, runtime, model, rows),
        partial(check_go_bundle, runtime, model, rows),
        partial(
            command,
            "env",
            f"ORT_LIBRARY={runtime.absolute()}",
            f"SILERO_MODEL={model.absolute()}",
            "./scripts/check-native",
        ),
    ])
    return (
        "Base and Agents wheels, Pipecat, Rust, standalone Go bundle, RTC, shared Agents and metrics passed"
    )


def audit_lockfile(path):
    # cargo-audit holds the registry cache lock during network lookups.
    # Keep Cargo builds and other projects independent of that lock.
    result = command(
        "env",
        f"CARGO_HOME={ROOT / 'target/quality/rustsec'}",
        "cargo-audit",
        "audit",
        "--file",
        path,
        "--json",
        allow_findings=True,
    )
    report = json.loads(result.stdout)
    count = report["lockfile"]["dependency-count"]
    issues = report["vulnerabilities"]
    if issues["count"]:
        raise ValueError(", ".join(v["advisory"]["id"] for v in issues["list"]))
    if result.returncode or not count:
        raise ValueError("RustSec audit incomplete")
    return count


def rust_audit():
    workspace = audit_lockfile("Cargo.lock")
    sdk = audit_lockfile("bindings/go/Cargo.lock")
    return f"Cargo dependencies checked: {workspace} in the workspace, {sdk} in the Go SDK"


def advisories(report, expected=()):
    for path in expected:
        if not any(
            r["packages"] and Path(r["source"]["path"]).resolve() == path.resolve()
            for r in report["results"]
        ):
            raise ValueError(f"OSV returned no packages for {path}")
    packages = [p for result in report["results"] for p in result["packages"]]
    if not packages:
        raise ValueError("OSV returned no packages")
    return [
        f"{p['package']['name']} {v['id']}"
        for p in packages
        for v in p.get("vulnerabilities", [])
    ]


def dependency_audit():
    locks = [project / "uv.lock" for project in (BENCH, LIVEKIT, AGENTS, OBSERVABILITY, Path("site"))]
    with tempfile.TemporaryDirectory() as folder:
        # Only query OSV about public dependencies. The SDK is a local replace.
        manifest = Path(folder) / "go.mod"
        manifest.write_bytes(Path("examples/livekit-go/go.mod").read_bytes())
        local = [
            "github.com/ynishimura/koetaba/bindings/go",
            "github.com/ynishimura/koetaba/integrations/livekit-go",
        ]
        command(
            "go", "mod", "edit", "-module=local.test/audit",
            *(f"-{flag}={module}" for module in local for flag in ("droprequire", "dropreplace")),
            manifest,
        )
        if "ynishimura/koetaba" in manifest.read_text():
            raise ValueError("Unexpected private Go dependency")
        scan_locks([*locks, manifest])
    return "OSV scans of Pipecat, LiveKit RTC, Agents, metrics, Go and site dependencies passed"


def scan_locks(locks):
    result = command(
        "osv-scanner",
        "scan",
        "source",
        "--format",
        "json",
        "--all-packages",
        "--no-call-analysis=go",
        *(arg for path in locks for arg in ("--lockfile", path)),
        allow_findings=True,
    )
    report = json.loads(result.stdout)
    findings = advisories(report, locks)
    if findings:
        raise ValueError(", ".join(findings))
    if result.returncode:
        raise ValueError("OSV audit incomplete")


def check_load(path, calls):
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    if any(not isinstance(row, dict) for row in rows):
        raise ValueError("Expected one event object per line")
    if not rows or rows[0].get("fingerprint") != fingerprint():
        raise ValueError("missing or stale recording")
    start = rows[0]
    if start.get("engine", "koetaba") != "koetaba":
        raise ValueError("Capacity scores require the default Koetaba engine")
    if start["calls"] != calls or start["seconds"] < 3600 or start["turnover"] != 60:
        raise ValueError("Need one hour with a 60-second turnover interval")
    outcome = evaluate(rows)
    last = rows[-1]
    if last["event"] == "overload":
        outcome.update(
            reason="overload",
            end=last["end"],
            outstanding=last["scheduled"] - last["received"],
        )
    if "worst_interval_ms" in outcome:
        outcome.update(
            p99_ms=last["p99_ms"],
            first_after_join_p99_ms=last.get("first_after_join_p99_ms"),
        )
    minutes = [r for r in rows if r["event"] == "interval"]
    if minutes:
        worst = max(minutes, key=lambda m: m["p99_ms"])
        outcome.update(
            intervals=len(minutes),
            bad_intervals=sum(m["p99_ms"] > 20 for m in minutes),
            worst_interval_ms=worst["p99_ms"],
            worst_minute=(worst["end"] + 59) // 60,
            sender_over_budget=sum(m["send_p99_ms"] > 20 for m in minutes),
            after_send_over_budget=sum(m["after_send_p99_ms"] > 20 for m in minutes),
        )
    return outcome


def progress(rows):
    """Report observed minutes without extrapolating a full-run percentile."""
    start, last = rows[0], rows[-1]
    minutes = [r for r in rows if r["event"] == "interval"]
    result = {
        "calls": start["calls"],
        "seconds_planned": start["seconds"],
        "seconds_recorded": minutes[-1]["end"] if minutes else 0,
        "intervals": len(minutes),
        "minutes_in_budget": sum(m["p99_ms"] <= 20 for m in minutes),
        "latest_interval_ms": minutes[-1]["p99_ms"] if minutes else None,
        "worst_interval_ms": max((m["p99_ms"] for m in minutes), default=None),
        "status": "incomplete",
    }
    if last["event"] == "overload":
        result.update(
            status="overload", outstanding=last["scheduled"] - last["received"]
        )
    elif last["event"] == "complete":
        result.update(status="complete", p99_ms=last["p99_ms"])
    return result


def show_progress(directory, as_json):
    if directory is None:
        host = os.getenv("DOCKER_HOST", "")
        if not host.startswith("unix://"):
            raise SystemExit(
                "Set DOCKER_HOST to the test VM socket or specify --runs DIR"
            )
        try:
            lines = command(
                "docker",
                "--host",
                host,
                "exec",
                "koetaba-soak",
                "sh",
                "-c",
                'for f in /w/benchmarks/pipecat/.audio/trial/*.jsonl; do [ ! -f "$f" ] || cat "$f"; done',
            ).stdout.splitlines()
        except RuntimeError as error:
            raise SystemExit(str(error)) from error
    else:
        paths = sorted(directory.glob("*.jsonl"))
        if not paths:
            raise SystemExit(f"No trial files in {directory}")
        lines = [line for p in paths for line in p.read_text().splitlines()]
    trials = []
    for line in lines:
        row = json.loads(line)
        if row["event"] == "start":
            trials.append([])
        trials[-1].append(row)
    snapshots = [progress(rows) for rows in trials]
    if as_json:
        print(json.dumps(snapshots))
    elif not snapshots:
        print("Preparing the environment or running CI")
    else:
        for r in snapshots:
            print(
                f"{r['calls']} calls ({r['status']})  "
                f"{r['seconds_recorded']}/{r['seconds_planned']} s  "
                f"within 20 ms: {r['minutes_in_budget']}/{r['intervals']}  "
                f"latest p99: {r['latest_interval_ms']} ms  worst p99: {r['worst_interval_ms']} ms"
            )


def run_check(name, points, check):
    started = time.monotonic()
    try:
        detail = check()
        passed = detail["pass"] if isinstance(detail, dict) else True
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        RuntimeError,
        subprocess.TimeoutExpired,
        tarfile.TarError,
        zipfile.BadZipFile,
    ) as error:
        detail = f"{type(error).__name__}: {error}"
        passed = False
    return {
        "name": name,
        "points": points,
        "passed": passed,
        "detail": detail,
        "duration_s": round(time.monotonic() - started, 3),
    }


def source_snapshot(root):
    """Track quality inputs separately from the narrower Linux replay fingerprint."""
    suffixes = {".go", ".h", ".mod", ".sum", ".rs", ".py", ".pyi", ".sh", ".toml", ".lock", ".md"}
    excluded = {"target", "results", "__pycache__"}
    sources = {}
    for folder, dirs, files in root.walk():
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in excluded]
        for name in files:
            path = folder / name
            script = folder == root / "scripts" and not name.startswith(".")
            if script or name in {"LICENSE", "py.typed", "THIRD-PARTY-LICENSES.txt"} or path.suffix in suffixes:
                sources[path] = hashlib.sha256(path.read_bytes()).digest()
    return sources


def assess(checks, root=ROOT):
    started = time.monotonic()
    before = source_snapshot(root)
    replay = fingerprint()
    rows = together(partial(run_check, *check) for check in checks)

    def verify_sources():
        if source_snapshot(root) != before:
            raise ValueError(
                "Score invalid. Sources changed during checks. Rerun quality."
            )
        return "Sources unchanged"

    validation = run_check("sources", 0, verify_sources)
    score = sum(r["points"] for r in rows if r["passed"])
    if not validation["passed"]:
        rows.append(validation)
        score = 0
    return {
        "duration_s": round(time.monotonic() - started, 3),
        "fingerprint": replay,
        "score": score,
        "failed": [r["name"] for r in rows if not r["passed"]],
        "checks": rows,
    }


def run_suite(runs):
    """Only the full suite with saved capacity evidence can award a score."""
    checks = [
        ("ci", 35, run_ci),
        ("lint", 5, lint),
        ("wheel", 10, packaging),
        ("rustsec", 10, rust_audit),
        ("osv", 10, dependency_audit),
    ]
    loads = (128, 256)
    if runs is not None:
        checks.extend(
            (f"calls{n}", 15, partial(check_load, runs / f"{n}.jsonl", n))
            for n in loads
        )
    result = assess(checks)
    if runs is None:
        result.update(score=None, skipped=[f"calls{n}" for n in loads])
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=Path)
    parser.add_argument("--json", action="store_true")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument(
        "--functional",
        action="store_true",
        help="Run CI, lint, package and dependency checks without scoring capacity",
    )
    modes.add_argument(
        "--audit",
        action="store_true",
        help="Only look up known vulnerabilities in the lockfiles",
    )
    modes.add_argument(
        "--progress",
        action="store_true",
        help="Read live or saved intervals and skip all builds",
    )
    args = parser.parse_args()
    if args.progress:
        show_progress(args.runs, args.json)
        return 0
    if args.audit:
        print(rust_audit())
        print(dependency_audit())
        return 0
    if args.functional and args.runs is not None:
        parser.error("--functional does not read --runs")
    result = run_suite(None if args.functional else args.runs or BENCH / "results/soak")
    result["timestamp"] = int(time.time())
    history = Path("target/quality")
    if args.functional:
        history /= "functional"
    history.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(result, indent=2)
    (history / f"{result['timestamp']}.json").write_text(payload + "\n")
    if args.json:
        print(payload)
    else:
        title = (
            "Functional checks (capacity skipped)"
            if args.functional
            else f"{result['score']}/100"
        )
        print(f"{title} in {result['duration_s']} s")
        for row in result["checks"]:
            print("PASS" if row["passed"] else "FAIL", row["name"], row["detail"])
    return int(bool(result["failed"]))


if __name__ == "__main__":
    raise SystemExit(main())
