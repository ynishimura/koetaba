"""Compare measured call limits on a fixed worker grid."""

import argparse
import json
from collections import defaultdict
from pathlib import Path

from soak_report import collect


def edge(at_load, step):
    """Report a boundary only if the observed results are monotone."""
    passes = [n for n, results in at_load.items() if True in results]
    failures = [n for n, results in at_load.items() if False in results]
    low = max(passes, default=None)
    high = min(failures, default=None)
    return {
        "highest_pass": low,
        "lowest_failure": high,
        "adjacent": low is not None and high == low + step,
        "counts": [
            {"calls": n, "passes": sum(rows), "trials": len(rows)}
            for n, rows in sorted(at_load.items())
        ],
    }


def compare(trials):
    """Use completed work and confirmed backlog aborts from soak_report."""
    groups = {"koetaba": defaultdict(list), "stock": defaultdict(list)}
    common = None
    states = {}
    waits = set()
    for trial in trials:
        start = trial["start"]
        engine, n = start["engine"], start["calls"]
        if (
            engine not in groups
            or not start.get("fixture_sha256")
            or not start.get("fingerprint")
        ):
            raise ValueError("Need identified engines, audio and source hashes")
        settings = {
            k: v
            for k, v in start.items()
            if k not in {"engine", "calls", "max_wait_us", "started_utc"}
        }
        if engine == "koetaba":
            waits.add(start["max_wait_us"])
        if common is None:
            common = settings
        if settings != common or len(waits) > 1:
            raise ValueError("Unmatched settings, source or fixture")
        servers = set(start["server_cpus"])
        clients = set(start["client_cpus"])
        if not servers or not clients or servers & clients:
            raise ValueError("Require separate server and client CPUs")
        if start["turnover"] != 60 or start["seconds"] < 60 or n % start["workers"]:
            raise ValueError("Use full worker groups with 60-second turnover")
        if trial["status"] == "overload":
            groups[engine][n].append(False)
        elif trial["status"] == "complete":
            if not (trial["complete"].get("first_after_join_p99_ms") or 0) > 0:
                raise ValueError("Missing first-reply p99")
            digest = trial["complete"]["states_sha256"]
            if not digest or states.setdefault(n, digest) != digest:
                raise ValueError(f"Inconsistent VAD states at {n} calls")
            groups[engine][n].append(trial["budget"]["pass"])
        else:
            raise ValueError("Truncated recordings cannot bound capacity")
    if not all(groups.values()):
        raise ValueError("Supply both stock and Koetaba trials")
    results = {name: edge(loads, common["workers"]) for name, loads in groups.items()}
    ratio = None
    if all(r["adjacent"] for r in results.values()):
        ratio = results["koetaba"]["highest_pass"] / results["stock"]["highest_pass"]
    return {"settings": common, "max_wait_us": waits.pop(), **results, "ratio": ratio}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", type=Path, nargs="+")
    args = parser.parse_args()
    try:
        report = collect(args.paths)
        summary = compare(report["trials"])
    except (KeyError, OSError, ValueError) as error:
        parser.error(str(error))
    summary["source_matches"] = summary["settings"]["fingerprint"] == report["source"]
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
