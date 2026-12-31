"""Report whether one commit is ready to release, from evidence saved for it.

    python3 benchmarks/pipecat/readiness.py EVIDENCE [--json]

EVIDENCE is a directory with the files that RELEASING.md lists. This only reads
them. A file for other sources is stale, and a check without a file is missing.
Neither is a pass. A slow result can be complete evidence, so what was measured
is reported next to the verdict and does not decide it.
"""

import argparse
import hashlib
import json
import subprocess
import sys
import tomllib
from functools import partial
from itertools import permutations
from pathlib import Path
from statistics import median

from capacity import evaluate, fingerprint
from quality import ROOT, check_load

sys.path.insert(0, str(ROOT / "examples/livekit-agents"))
from linux_rooms import verdict

# "passed" stands for every job of the CI workflow, and "sdk" for the Go one.
PLATFORMS = [
    "passed",
    *(
        f"wheel ({system})"
        for system in (
            "macos-15",
            "ubuntu-24.04",
            "ubuntu-24.04-arm",
            "windows-2025",
            "windows-11-arm",
        )
    ),
    *(f"sdk ({system})" for system in ("macos-15", "ubuntu-24.04", "ubuntu-24.04-arm")),
]

# The replay of LiveKit jobs that #16 asks for. D is LiveKit's bundled detector,
# S and C the shared worker with its and the plugin's policy, A LiveKit's plugin
# and B a local pool. One loop has 130 windows of 32 ms for each job.
JOBS = {1, 2, 4, 8, 16, 32, 64}
ROUNDS, WINDOWS = 6, 120 * 1000 // 32
PAIRS = {
    "shared_vs_builtin": ("D", "S"),
    "shared_vs_plugin": ("A", "C"),
    "shared_vs_local": ("B", "C"),
}
OUTAGES = {"outage 2", "outage 20", "outage 45"}
NETWORKS = {
    "go": {f"loss {n}" for n in (0.01, 0.03, 0.1)}
    | {f"jitter {n}" for n in (0.01, 0.02, 0.04)}
    | OUTAGES,
    "python": {"loss 0.1", "jitter 0.04"}
    | OUTAGES
    | {f"worker_loss {cycle}" for cycle in (1, 2, 3)}
    | {f"worker_loss_with_fallback {cycle}" for cycle in (1, 2, 3)},
}


class Stale(Exception):
    pass


def current(value, expected):
    if value != expected:
        raise Stale(f"made for {value}, not for {expected}")


def quality(path, sources, commit):
    result = json.loads(path.read_text())
    current(result["fingerprint"], sources)
    names = {row["name"] for row in result["checks"]}
    absent = {"ci", "lint", "wheel", "rustsec", "osv"} - names
    # The recordings have rows of their own.
    failed = [name for name in result["failed"] if not name.startswith("calls")]
    return not absent and not failed, {"not run": sorted(absent), "failed": failed}


def platforms(path, sources, commit):
    runs = json.loads(path.read_text())["check_runs"]
    for run in runs:
        current(run["head_sha"], commit)
    runs.sort(key=lambda run: run["id"])  # A later run replaces an earlier one.
    ended = {run["name"]: run["conclusion"] for run in runs}
    failed = {
        name: ended.get(name) for name in PLATFORMS if ended.get(name) != "success"
    }
    return not failed, {"without success": failed}


def recovery(path, sources, commit):
    drill = json.loads(path.read_text())
    current(drill["fingerprint"], sources)
    slow = [
        fault
        for fault in drill["faults"]
        if any(fault.get(name, 0) > limit for name, limit in drill["budget"].items())
    ]
    cycles = min(
        sum(fault["fault"] == kind for fault in drill["faults"])
        for kind in ("agent", "kill", "hang")
    )
    return cycles >= 3 and not slow, {"cycles": cycles, "over budget": slow}


def load(calls, path, sources, commit):
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    current(rows[0]["fingerprint"], sources)
    outcome = check_load(path, calls)
    return outcome.pop("pass"), outcome


def control(path, sources, commit):
    """Stock Pipecat may miss its deadlines or give up. Report that as it is."""
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    start, last = rows[0], rows[-1]
    current(start["fingerprint"], sources)
    if (start["engine"], start["calls"]) != ("stock", 128) or start["seconds"] < 3600:
        raise ValueError("not one hour of stock Pipecat with 128 calls")
    if last["event"] == "overload":
        return True, {"gave up after": last["end"]}
    whole = "worst_interval_ms" in evaluate(rows)
    detail = {"p99_ms": last.get("p99_ms")}
    shared = path.with_name("128.jsonl")
    if whole and shared.exists():
        other = json.loads(shared.read_text().splitlines()[-1])
        if other["event"] == "complete":
            whole = other["states_sha256"] == last["states_sha256"]
            detail |= {
                "same speech states": whole,
                **{
                    f"{name} saved by Koetaba, %": round(
                        100 - 100 * other[key] / last[key], 1
                    )
                    for name, key in (
                        ("CPU time", "cpu_ns"),
                        ("peak memory", "peak_sampled_rss_bytes"),
                    )
                },
            }
    return whole, detail


def replayed(names):
    """The sources behind the installed files that a trial recorded."""
    folders = ROOT / "bindings/python/python", ROOT / "examples/livekit-agents/src"
    return {
        name: hashlib.sha256(path.read_bytes()).hexdigest()
        for name in names
        for path in (folder / name for folder in folders)
        if path.exists()
    }


def jobs(path, sources, commit):
    """A shared worker may lose. Report that, and require the whole comparison."""
    result = json.loads(path.read_text())
    plan, code = result["plan"], result["environment"]["code"]
    current(plan["fingerprint"], sources)
    current(code, replayed(code))
    if plan["rate"] != 16000 or plan["preload"] != "unset":
        raise ValueError("not 16 kHz input with LiveKit's own preload setting")
    if plan["warm"] * 5 * 32 < 30_000:
        raise ValueError("less than 30 seconds of warm-up")
    rounds, changed, detail = {}, [], {name: {} for name in PAIRS}
    for item in result["rounds"]:
        rounds.setdefault(item["calls"], []).append(item)
    orders = ["".join(order) for order in permutations("ABC")]
    wrong_order = sorted(
        calls
        for calls, items in rounds.items()
        if any(
            item["round"] != i
            or sorted(item["order"]) != sorted("DSABC")
            or "".join(arm for arm in item["order"] if arm in "ABC")
            != orders[i % ROUNDS]
            for i, item in enumerate(items)
        )
    )
    short = sorted(
        calls
        for calls in JOBS
        if len(rounds.get(calls, [])) < ROUNDS
        or any(
            item["rows"][arm]["windows"] < calls * WINDOWS
            for item in rounds[calls]
            for arm in "DSABC"
        )
    )
    for name, (_, shared) in PAIRS.items():
        for calls, items in sorted(rounds.items()):
            pairs = [item["comparisons"][name] for item in items]
            if any(
                pair[key]
                for pair in pairs
                for key in (
                    "flag_errors",
                    "jobs_with_shifted_events",
                    "jobs_with_duration_changes",
                )
            ):
                changed.append(f"{name} at {calls}")
            detail[name][calls] = {
                "rounds within 20 ms": f"{sum(p['eligible'] for p in pairs)}/{len(pairs)}",
                **{
                    f"{label} saved, %": [
                        round(pick(pair[key] for pair in pairs), 1)
                        for pick in (min, median, max)
                    ]
                    for label, key in (
                        ("CPU time", "cpu_saved_pct"),
                        ("memory", "pss_saved_pct"),
                    )
                },
                "p99_ms": max(
                    item["rows"][shared]["events_ms"]["p99"] for item in items
                ),
            }
    return not short and not wrong_order and not changed, {
        "too short": short,
        "wrong order": wrong_order,
        "other speech decisions": changed,
        "min, median and max of the rounds": detail,
    }


def rooms(path, sources, commit):
    """One hour of the same calls with the bundled detector and a shared worker.

    The shared worker has to meet its deadlines. It may use more CPU or memory.
    """
    result = json.loads(path.read_text())
    current(result["fingerprint"], sources)
    runs = {run["plan"]["arm"]: run for run in result["runs"]}
    problems, detail = [], {}
    for arm in "DS":
        run = runs[arm]
        code = run["environment"]["code"]
        current(code, replayed(code))
        found = verdict(run)
        problems += [f"{arm}: {problem}" for problem in found["problems"]]
        if run["plan"]["seconds"] < 3600:
            problems.append(f"{arm}: not one hour")
        detail[arm] = {
            "calls": run["plan"]["calls"],
            "jobs": run["jobs"],
            "p99_ms": run["events_ms"]["p99"],
            "minutes over 20 ms": found["minutes_over_limit"],
            "CPU time, s": round(
                run["usage"]["agents_cpu_s"] + run["usage"]["worker_cpu_s"], 1
            ),
            "memory, MiB": run["usage"]["pss_mib"],
        }
    if runs["D"]["plan"] | {"arm": "S"} != runs["S"]["plan"]:
        problems.append("the two hours had different plans")
    met = verdict(runs["S"])["within_limit"]
    return met and not problems, {"problems": problems, **detail}


def media(path, sources, commit):
    result = json.loads(path.read_text())
    current(result["commit"], commit)
    absent, stuck = [], []
    for side, expected in NETWORKS.items():
        kinds = {name.split()[0] for name in expected}
        seen = {
            f"{kind} {row[kind]}": row
            for row in result[side]
            for kind in kinds & row.keys()
        }
        absent += [f"{side} {name}" for name in sorted(expected - seen.keys())]
        stuck += [
            f"{side} {name}"
            for name, row in seen.items()
            if name in OUTAGES and row["ended_after"] > 2
        ]
    return not absent and not stuck, {
        "not run": absent,
        "speech stayed active": stuck,
    }


# Name, issues, file and judge.
BEFORE = [
    ("Checks, packages and advisories", "#14 #27", "quality.json", quality),
    ("Every release platform", "#26 #27", "github.json", platforms),
    ("128 calls for one hour", "#18", "128.jsonl", partial(load, 128)),
    ("256 calls for one hour", "#17 #18", "256.jsonl", partial(load, 256)),
    ("Stock Pipecat with 128 calls", "#18", "stock-128.jsonl", control),
    ("Recovery of the shared worker", "#20", "recovery.json", recovery),
    ("LiveKit jobs with a shared worker", "#12 #16", "livekit-jobs.json", jobs),
    (
        "LiveKit calls in real rooms for one hour",
        "#16 #18",
        "livekit-rooms.json",
        rooms,
    ),
    ("LiveKit network and worker recovery", "#20 #21", "livekit-media.json", media),
]


def installed(path, sources, commit):
    jobs = json.loads(path.read_text())["jobs"]
    ended = {job["name"]: job["conclusion"] for job in jobs if "(" in job["name"]}
    failed = {name: end for name, end in ended.items() if end != "success"}
    return bool(ended) and not failed, {"without success": failed}


AFTER = [("Install from the registries", "#27", "install.json", installed)]


def judge(checks, directory, sources, commit):
    rows = []
    for name, issues, file, check in checks:
        path = directory / file
        row = {"name": name, "issues": issues, "file": file, "sha256": None}
        if not path.exists():
            row |= {"result": "missing", "detail": "no evidence"}
        else:
            row["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
            try:
                passed, detail = check(path, sources, commit)
                row |= {"result": "pass" if passed else "fail", "detail": detail}
            except Stale as stale:
                row |= {"result": "stale", "detail": str(stale)}
            except (IndexError, KeyError, TypeError, ValueError) as broken:
                row |= {
                    "result": "fail",
                    "detail": f"{type(broken).__name__}: {broken}",
                }
        rows.append(row)
    return rows


def versions(root):
    lock = tomllib.loads((root / "benchmarks/pipecat/uv.lock").read_text())
    locked = {package["name"]: package.get("version") for package in lock["package"]}
    manifest = tomllib.loads((root / "Cargo.toml").read_text())
    return {
        "koetaba": manifest["package"]["version"],
        **{name: locked[name] for name in ("pipecat-ai", "onnxruntime", "numpy")},
    }


def report(directory, root=ROOT):
    def git(*args):
        return subprocess.check_output(["git", "-C", root, *args], text=True).rstrip()

    commit, sources = git("rev-parse", "HEAD"), fingerprint()
    before = judge(BEFORE, directory, sources, commit)
    changed = git("status", "--porcelain").splitlines()
    return {
        "schema": 1,
        "commit": commit,
        "fingerprint": sources,
        "uncommitted": changed,
        "versions": versions(root),
        "ready": not changed and all(row["result"] == "pass" for row in before),
        "before_publication": before,
        "after_publication": judge(AFTER, directory, sources, commit),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__.partition("\n")[0])
    parser.add_argument("evidence", type=Path)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    result = report(args.evidence)
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(f"{result['versions']['koetaba']} at {result['commit']}")
        for title in ("before_publication", "after_publication"):
            print(f"\n{title.replace('_', ' ').capitalize()}")
            for row in result[title]:
                shown = "" if row["result"] == "pass" else f"  {row['detail']}"
                print(f"  {row['result']:8}{row['name']} ({row['issues']}){shown}")
        for line in result["uncommitted"]:
            print(f"Not committed: {line}")
        print("\nReady to publish" if result["ready"] else "\nNot ready")
    return 0 if result["ready"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
