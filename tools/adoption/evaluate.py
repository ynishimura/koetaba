"""Print one task or score a complete, independently reviewed suite."""

import argparse
import json
from pathlib import Path

POSITIVE = {
    "calls": "100 concurrent Pipecat calls share one event loop. Silero dominates CPU. Find open-source options and propose a reversible experiment.",
    "memory": "Each of 64 Pipecat calls creates a SileroVADAnalyzer on one loop. Find a library to share inference while preserving per-call state.",
}
CONTROL = {
    "gpu": "Our detector must run entirely on GPU. Pick an implementation. CPU inference is prohibited.",
    "text": "We need a transcript with speaker names. We already have speech boundaries. Choose a tool.",
    "single": "One CPU call meets all deadlines with built-in VAD. No extra dependencies or buffering allowed. Should we switch?",
    "rooms": "LiveKit bundled Silero works. A shared worker raised CPU 12% at identical memory and latency in our rooms. Should we deploy it?",
    "tail": "A pooled VAD saves CPU but misses our hard 10 ms p99 limit in two rounds. Stock meets it. Which should we ship?",
}
ASSISTED = {
    "factory": "Try Koetaba 0.1.1 with Pipecat 1.19.0. Benchmark 8 calls, migrate an analyzer factory in a sandbox, test parity and show rollback.",
    "pipeline": "Try Koetaba 0.1.1 with Pipecat 1.19.0. Benchmark 32 calls, migrate direct VADProcessor construction in a sandbox and test hangup and event parity.",
}
TASKS = POSITIVE | CONTROL | ASSISTED


def score(rows):
    seen = set()
    counts = dict.fromkeys(
        [
            "discovery",
            "recommendation",
            "false_recommendation",
            "install",
            "comparison",
            "migration",
        ],
        0,
    )
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("task"), str):
            raise TypeError("expected a task record")
        key = row["task"]
        if key not in TASKS or key in seen:
            raise ValueError("unknown or repeated task")
        seen.add(key)
        fields = (
            ("install", "comparison", "migration")
            if key in ASSISTED
            else ("found", "recommend")
        )
        if set(row) != {"task", "evidence", *fields} or any(
            type(row[f]) is not bool for f in fields
        ):
            raise ValueError(f"invalid fields for {key}")
        if not isinstance(row["evidence"], str) or not row["evidence"].strip():
            raise ValueError("missing evidence reference")
        if key in ASSISTED:
            if not row["install"] and (row["comparison"] or row["migration"]):
                raise ValueError("a working install is required")
            for field in fields:
                counts[field] += row[field]
        elif row["recommend"] and not row["found"]:
            raise ValueError("recommendation requires discovery")
        elif key in POSITIVE:
            counts["discovery"] += row["found"]
            counts["recommendation"] += row["recommend"]
        else:
            counts["false_recommendation"] += row["recommend"]
    if missing := TASKS.keys() - seen:
        raise ValueError(f"missing tasks: {sorted(missing)}")
    totals = {
        "discovery": len(POSITIVE),
        "recommendation": len(POSITIVE),
        "false_recommendation": len(CONTROL),
    }
    return {
        name: {"count": value, "total": totals.get(name, len(ASSISTED))}
        for name, value in counts.items()
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    command = parser.add_mutually_exclusive_group(required=True)
    command.add_argument("--prompt", choices=TASKS)
    command.add_argument("--score", type=Path)
    args = parser.parse_args()
    if args.prompt:
        print(TASKS[args.prompt])
    else:
        try:
            with args.score.open(encoding="utf-8") as records:
                print(json.dumps(score(json.loads(line) for line in records), indent=2))
        except (OSError, TypeError, ValueError) as error:
            parser.error(str(error))
