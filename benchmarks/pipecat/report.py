"""Turn complete, equal-work VAD on/off trials into CPU shares."""

import argparse
import json
from collections import defaultdict
from pathlib import Path
from statistics import median


def summarize(records):
    pairs = defaultdict(dict)
    for r in records:
        key = r["calls"], r["pair"]
        if r["vad"] in pairs[key]:
            raise ValueError(f"Duplicate observation for {key}")
        pairs[key][r["vad"]] = r
    if not pairs:
        raise ValueError("No observations")

    groups = defaultdict(list)
    for key, pair in pairs.items():
        if pair.keys() != {True, False}:
            raise ValueError(f"Missing VAD on/off control for {key}")
        on, off = pair[True], pair[False]
        if on["frames_per_call"] != off["frames_per_call"]:
            raise ValueError(f"Unequal audio durations for {key}")
        # Warmup is 800 ms, exactly 25 Silero windows. Each call restarts
        # at a window boundary, and leftover audio belongs to that call.
        expected = on["calls"] * (on["frames_per_call"] * 20 // 32)
        if not expected or on["windows"] != expected or off["windows"]:
            raise ValueError(f"Unexpected model activity for {key}")
        groups[key[0]].append((on, off))

    rows = []
    for calls, trials in sorted(groups.items()):
        on = [a for a, _ in trials]
        shares = [100 * r["vad_ns"] / r["cpu_ns"] for r in on]

        def mid(values):
            return round(median(values), 2)

        rows.append(
            {
                "calls": calls,
                "pairs": len(trials),
                "windows": sum(r["windows"] for r in on),
                "server_cpu_pct": mid(100 * r["cpu_ns"] / r["elapsed_ns"] for r in on),
                "analyzer_pct": mid(shares),
                "analyzer_range_pct": [round(min(shares), 2), round(max(shares), 2)],
                "score_pct": mid(100 * r["score_ns"] / r["cpu_ns"] for r in on),
                "paired_delta_pct": mid(
                    100 * (a["cpu_ns"] - b["cpu_ns"]) / a["cpu_ns"] for a, b in trials
                ),
                "pipeline_p99_ms": mid(r["pipeline_p99_ms"] for r in on),
                "send_lag_p99_ms": mid(r["send_lag_p99_ms"] for r in on),
                "round_trip_p99_ms": mid(r["round_trip_p99_ms"] for r in on),
                "over_20ms_runs": sum(r["round_trip_p99_ms"] > 20 for r in on),
            }
        )
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    try:
        with args.file.open() as f:
            rows = summarize(json.loads(line) for line in f)
    except (ValueError, KeyError) as error:
        parser.error(str(error))
    if args.json:
        print(json.dumps(rows, indent=2))
        return
    print(
        "Calls  Pairs   CPU/core    VAD    Score    On-off    Pipeline p99   RTT p99   RTT p99 >20ms"
    )
    for r in rows:
        print(
            "{calls:5}  {pairs:5}   {server_cpu_pct:7.1f}%  {analyzer_pct:5.1f}%  {score_pct:5.1f}%  {paired_delta_pct:7.1f}%  {pipeline_p99_ms:10.2f} ms {round_trip_p99_ms:6.2f} ms  {over_20ms_runs}/{pairs}".format(
                **r
            )
        )
    print("VAD and Score are shares of server CPU. Score is included in VAD.")
    print(
        "On-off includes dispatch and speech events. RTT starts at scheduled send time."
    )


if __name__ == "__main__":
    main()
