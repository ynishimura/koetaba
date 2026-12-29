"""Validate identical work and decisions before comparing CPU and latency."""

import argparse
import json
from collections import defaultdict
from pathlib import Path
from statistics import median


def summarize(records, reference="stock"):
    groups = defaultdict(dict)
    modes = set()
    loads = set()
    for row in records:
        key = row["calls"], row["pair"]
        mode = row["mode"]
        if mode in groups[key]:
            raise ValueError(f"Duplicate {mode} for {key}")
        modes.add(mode)
        loads.add((row.get("burst_us", 0), row.get("loop", "asyncio")))
        groups[key][mode] = row
    if reference not in modes or len(modes) < 2:
        raise ValueError(f"Need {reference} and at least one other mode")
    if len(loads) != 1:
        raise ValueError("Different server loops or burst loads")

    compared = defaultdict(list)
    for key, by_mode in groups.items():
        if by_mode.keys() != modes:
            raise ValueError(f"Unpaired trials for {key}")
        ref = by_mode[reference]
        frames = ref["frames_per_call"]
        expected = key[0] * (frames * 20 // 32)
        for mode, r in by_mode.items():
            if (
                r["frames_per_call"] != frames
                or not expected
                or r["windows"] != expected
            ):
                raise ValueError(f"Different workload for {key} {mode}")
            if r["states_sha256"] != ref["states_sha256"]:
                raise ValueError(f"VAD state divergence for {key} {mode}")
            compared[key[0], mode].append((r, ref))

    def mid(xs):
        return round(median(xs), 3)

    result = []
    for calls, mode in sorted(compared, key=lambda k: (k[0], k[1] != reference, k[1])):
        pairs = compared[calls, mode]
        samples = [r for r, _ in pairs]
        savings = [
            100 * (ref["cpu_ns"] - r["cpu_ns"]) / ref["cpu_ns"] for r, ref in pairs
        ]
        result.append(
            {
                "calls": calls,
                "mode": mode,
                "pairs": len(pairs),
                "mean_batch": round(
                    sum(r["windows"] for r in samples)
                    / sum(r.get("batches", r["windows"]) for r in samples),
                    3,
                ),
                "cpu_s": mid(r["cpu_ns"] / 1e9 for r in samples),
                "cpu_pct": mid(100 * r["cpu_ns"] / r["elapsed_ns"] for r in samples),
                "cpu_saved_pct": mid(savings),
                "cpu_saved_range_pct": [round(min(savings), 2), round(max(savings), 2)],
                "pipeline_p99_ms": mid(r["pipeline_p99_ms"] for r in samples),
                "rtt_p99_ms": mid(r["round_trip_p99_ms"] for r in samples),
                "rtt_delta_ms": mid(
                    r["round_trip_p99_ms"] - ref["round_trip_p99_ms"]
                    for r, ref in pairs
                ),
                "slow_trials": sum(r["round_trip_p99_ms"] > 20 for r in samples),
            }
        )
        # Earlier recordings have only p99. Never fill missing tail data
        # with zero or average percentile values across server processes.
        if all("round_trip_p999_ms" in r for r in samples):
            result[-1].update(
                rtt_p999_ms=mid(r["round_trip_p999_ms"] for r in samples),
                rtt_max_ms=max(r["round_trip_max_ms"] for r in samples),
                worst_second_p99_ms=max(r["worst_second_p99_ms"] for r in samples),
                late_frames_pct=round(
                    100
                    * sum(r["frames_over_20ms"] for r in samples)
                    / sum(calls * r["frames_per_call"] for r in samples),
                    4,
                ),
                previous_busy_ms=mid(
                    r["slowest_1pct"]["previous_busy_ms"] for r in samples
                ),
            )
        if all("burst_threads" in r for r in samples):
            result[-1]["burst_thread_pct"] = mid(
                100 * t["cpu_ns"] / t["elapsed_ns"]
                for r in samples
                for t in r["burst_threads"]
            )
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--reference", default="stock")
    args = parser.parse_args()
    try:
        with args.file.open() as file:
            rows = summarize((json.loads(line) for line in file), args.reference)
    except (ValueError, KeyError) as exc:
        parser.error(str(exc))
    if args.json:
        print(json.dumps(rows, indent=2))
    else:
        print(
            "Calls     Mode   Batch   CPU s    Core %    Saved %  Pipe p99   RTT p99   RTT delta   >20ms"
        )
        for r in rows:
            print(
                "{calls:5} {mode:>8} {mean_batch:7.2f} {cpu_s:7.3f} {cpu_pct:9.2f} {cpu_saved_pct:10.2f} {pipeline_p99_ms:9.2f} {rtt_p99_ms:9.2f} {rtt_delta_ms:11.2f}   {slow_trials}/{pairs}".format(
                    **r
                )
            )
        print(
            f"Times in ms. Saved % and RTT delta are medians of paired changes vs {args.reference}."
        )
        if all("rtt_p999_ms" in r for r in rows):
            print(
                "Calls     Mode    p99.9      Max   Worst 1s p99   Late %   Prior busy   Burst CPU %"
            )
            for r in rows:
                print(
                    "{calls:5} {mode:>8} {rtt_p999_ms:8.2f} {rtt_max_ms:8.2f} {worst_second_p99_ms:14.2f} {late_frames_pct:8.4f} {previous_busy_ms:12.2f}".format(
                        **r
                    ),
                    f"{r['burst_thread_pct']:13.2f}"
                    if "burst_thread_pct" in r
                    else "            -",
                )
            print(
                "Late % counts frames above 20 ms. Prior busy is for the slowest 1%. Burst CPU is per loop thread."
            )
