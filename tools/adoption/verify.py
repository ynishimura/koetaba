"""Check the pilot's paired raw trials independently of the saved summary.

Run after 'koetaba benchmark --from' to enforce the assigned load and duration.
A keep decision is a valid comparison. Migration still needs manual review.
"""

import argparse
import json
import math
import re
from pathlib import Path

LOADS = {"factory": 8, "pipeline": 32}


def verify(report, task):
    calls = LOADS[task]
    if report["kind"] != "koetaba-benchmark" or report["schema"] != 1:
        raise ValueError("expected benchmark schema 1")
    settings = report["settings"]
    expected = {
        "calls": [calls],
        "processes": [1],
        "seconds": 5,
        "rounds": 3,
        "sample_rate": 16000,
        "smoke": False,
        "budget_ms": 20,
        "policies": {"ready": {"max_batch_size": 8, "max_wait_us": 0}},
    }
    if any(settings.get(k) != v for k, v in expected.items()):
        raise ValueError("wrong benchmark settings")
    frames = 250
    remaining = {(n, mode) for n in range(1, 4) for mode in ("stock", "ready")}
    pairs = {}
    for trial in report["trials"]:
        key = trial["pair"], trial["mode"]
        if key not in remaining:
            raise ValueError("duplicate or unassigned trial")
        remaining.remove(key)
        if (
            trial.get("error")
            or trial["calls"] != calls
            or trial["processes"] != 1
            or trial["frames"] != frames
            or trial["replies"] != calls * frames
            or trial["windows"] != calls * (frames * 20 // 32)
        ):
            raise ValueError("incomplete work")
        for name in ("cpu_ns", "reply_p99_ms", "peak_rss"):
            value = trial[name]
            if (
                type(value) not in (int, float)
                or not math.isfinite(value)
                or value <= 0
            ):
                raise ValueError(f"invalid {name}")
        states = trial["states"]
        if len(states) != calls or any(
            len(bytes.fromhex(states[str(i)])) != frames for i in range(calls)
        ):
            raise ValueError("missing decisions")
        evidence = trial["input_sha256"], states
        if (
            not re.fullmatch("[0-9a-f]{64}", evidence[0])
            or pairs.setdefault(trial["pair"], evidence) != evidence
        ):
            raise ValueError("input or decisions differ")
    if remaining:
        raise ValueError("missing trials")
    return calls * frames * 3


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task", choices=LOADS)
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    try:
        data = json.loads(args.report.read_text(encoding="utf-8"))
        print(f"{verify(data, args.task)} paired decisions verified")
    except (AttributeError, KeyError, TypeError, ValueError, OSError) as error:
        parser.error(str(error))
