"""Compare trials only after checking that they did the same work.

This module needs nothing but the standard library.
"""

from collections import defaultdict
from statistics import median

STOCK = "stock"
BUDGET_MS = 20
STAGES = "reply", "pipeline"
PERCENTILES = "p50", "p95", "p99"


def percentile(ordered, percent):
    """Nearest rank: the smallest value that covers this percentage."""
    rank = -(-percent * len(ordered) // 100)
    return round(ordered[max(0, rank - 1)], 3)


def problem(trial, reference):
    """Say why a trial cannot be compared with stock Pipecat, or return None."""
    if trial.get("error"):
        return trial["error"]
    calls, frames = trial["calls"], trial["frames"]
    if trial["replies"] != calls * frames:
        return f"{trial['replies']} of {calls * frames} replies arrived"
    windows = calls * (frames * 20 // 32)
    if trial["windows"] != windows:
        return f"scored {trial['windows']} of {windows} windows"
    if reference is None or (trial is not reference and problem(reference, reference)):
        return "stock Pipecat has no valid result to compare with"
    if trial["input_sha256"] != reference["input_sha256"]:
        return "received different audio from stock Pipecat"
    if trial["states"] != reference["states"]:
        ours, theirs = (
            [bytes.fromhex(t["states"].get(str(i), "")) for i in range(calls)]
            for t in (trial, reference)
        )
        same = sum(
            a == b
            for x, y in zip(ours, theirs, strict=True)
            for a, b in zip(x, y, strict=False)
        )
        total = calls * frames
        return f"{total - same} of {total} speech decisions differ from stock Pipecat"
    return None


def summarize(trials):
    """Return one row per load and mode. Rows with problems carry no savings."""
    pairs = defaultdict(dict)
    for trial in trials:
        key = trial["calls"], trial["processes"], trial["pair"]
        if trial["mode"] in pairs[key]:
            raise ValueError(f"Duplicate {trial['mode']} trial for {key}")
        pairs[key][trial["mode"]] = trial
    modes = list(dict.fromkeys(trial["mode"] for trial in trials))
    rounds = sorted({trial["pair"] for trial in trials})
    rows = []
    for calls, processes in sorted({(calls, count) for calls, count, _ in pairs}):
        load = [pairs[calls, processes, pair] for pair in rounds]
        for mode in modes:
            missing = {"error": "the trial is missing"}
            problems = [
                f"round {pair}: {reason}"
                for pair, trials in zip(rounds, load, strict=True)
                if (reason := problem(trials.get(mode, missing), trials.get(STOCK)))
            ]
            row = {
                "calls": calls,
                "processes": processes,
                "mode": mode,
                "problems": problems,
            }
            if not problems:
                samples = [trials[mode] for trials in load]
                row |= medians(samples)
                if mode != STOCK:
                    row |= savings(samples, [trials[STOCK] for trials in load])
            rows.append(row)
    return rows


def medians(samples):
    def middle(key, scale=1):
        values = [sample[key] for sample in samples]
        if None in values:
            return None
        return round(median(values) / scale, 3)

    return {
        "pairs": len(samples),
        "cpu_seconds": middle("cpu_ns", 1e9),
        "cores": round(median(s["cpu_ns"] / s["elapsed_ns"] for s in samples), 3),
        "peak_rss_mib": middle("peak_rss", 2**20),
        "windows": samples[0]["windows"],
        "mean_batch": round(
            sum(s["windows"] for s in samples) / sum(s["batches"] for s in samples), 3
        ),
        **{
            f"{stage}_{p}_ms": middle(f"{stage}_{p}_ms")
            for stage in STAGES
            for p in PERCENTILES
        },
        "replies_over_20ms": sum(s["replies_over_20ms"] for s in samples),
        "slow_trials": sum(s["reply_p99_ms"] > BUDGET_MS for s in samples),
    }


def savings(samples, references):
    # Windows counts CPU time in steps of 16 ms, so a short trial can show none.
    measured = all(trial["cpu_ns"] for trial in (*samples, *references))
    cpu = [
        100 * (1 - sample["cpu_ns"] / reference["cpu_ns"])
        for sample, reference in zip(samples, references, strict=True)
        if measured
    ]
    memory = [
        100 * (1 - sample["peak_rss"] / reference["peak_rss"])
        for sample, reference in zip(samples, references, strict=True)
        if sample["peak_rss"] and reference["peak_rss"]
    ]
    return {
        "cpu_saved_percent": round(median(cpu), 1) if cpu else None,
        "cpu_saved_range": [round(min(cpu), 1), round(max(cpu), 1)] if cpu else None,
        "rss_saved_percent": round(median(memory), 1) if memory else None,
        "reply_p99_change_ms": round(
            median(
                sample["reply_p99_ms"] - reference["reply_p99_ms"]
                for sample, reference in zip(samples, references, strict=True)
            ),
            3,
        ),
    }
