"""Measure call limits on a dedicated machine too small for the scored trial.

DEDICATED.md fixes the conditions. Every replay is kept, including failures.
"""

import argparse
import json
import os
import platform
import statistics
import subprocess
import sys
import threading
from pathlib import Path

from capacity import evaluate, fingerprint

HERE = Path(__file__).parent
ENGINES = ("koetaba", "stock")
LEVELS = (1, 2, 4, 8, 16, 32, 64, 96, 128, 160, 192, 256)
STEP = 8
SERVER_CPUS = 4
SCREEN, CONFIRM, HOUR = 120, 300, 3600
# capacity.py keeps every reply time in memory. 64 calls for a day need 6 GB.
ENDURANCE_CALLS = 64


def judge(rows):
    """Apply the scored limits, then the tail limit from the product roadmap.

    "steady" leaves out the first reply after a connection change.
    """
    if not rows:
        return {"pass": False, "steady": False, "reason": "no recording"}
    outcome = {**evaluate(rows), "steady": False}
    if rows[-1]["event"] == "overload":
        outcome["reason"] = "overload"
    elif "worst_interval_ms" in outcome:  # The recording is complete.
        total = rows[-1]
        tail = total["p999_ms"] <= 40
        outcome["steady"] = (
            tail and max(total["p99_ms"], outcome["worst_interval_ms"]) <= 20
        )
        if outcome["pass"] and not tail:
            outcome.update({"pass": False, "reason": "p99.9 exceeds 40 ms"})
    return outcome


def search():
    """Yield (calls, seconds), receive whether the replay passed, return the limit."""
    good, bad = 0, None
    for calls in LEVELS:
        # One slow reconnect decides a short replay at low load, so try it twice.
        if (yield calls, SCREEN) or (yield calls, SCREEN):
            good = calls
        else:
            bad = calls
            break
    while bad and bad - good > STEP:
        middle = (good + bad) // 2 // STEP * STEP
        if (yield middle, CONFIRM):
            good = middle
        else:
            bad = middle
    while good:
        for _ in range(3):
            if not (yield good, CONFIRM):
                break
        else:
            break
        bad, good = good, max(0, (good - 1) // STEP * STEP)
    if bad:
        for _ in range(3):
            yield bad, CONFIRM
    return good


def rated(limit):
    """Leave a quarter of the confirmed limit as headroom."""
    return limit * 3 // 4 // STEP * STEP or limit


def growth(samples):
    """Compare the median of the second hour with the last one."""
    hours = [samples[i : i + 60] for i in range(0, len(samples), 60)]
    hours = [hour for hour in hours if len(hour) == 60]
    if len(hours) < 3:
        return None
    return {
        key: statistics.median(s[key] for s in hours[-1])
        / statistics.median(s[key] for s in hours[1])
        - 1
        for key in ("fds", "threads", "anon_kb")
    }


def leaks(change):
    tolerance = {"fds": 0.02, "threads": 0.02, "anon_kb": 0.10}
    return [key for key, limit in tolerance.items() if change[key] > limit]


def sample_children(pid):
    total = {"fds": 0, "threads": 0, "anon_kb": 0, "processes": {}}
    for child in Path(f"/proc/{pid}/task/{pid}/children").read_text().split():
        status = dict(
            line.split(":", 1)
            for line in Path(f"/proc/{child}/status").read_text().splitlines()
        )
        total["threads"] += int(status["Threads"])
        anon_kb = int(status["RssAnon"].split()[0])
        total["anon_kb"] += anon_kb
        # The CPUs tell servers and traffic apart.
        total["processes"][child] = [status["Cpus_allowed_list"].strip(), anon_kb]
        total["fds"] += len(os.listdir(f"/proc/{child}/fd"))
    return total


class Campaign:
    def __init__(self, directory):
        self.directory = directory
        self.rows = []

    def replay(self, engine, calls, seconds):
        workers, clients = min(calls, SERVER_CPUS), min(calls, 2)
        cpus = sorted(os.sched_getaffinity(0))
        mask = cpus[:SERVER_CPUS] + cpus[-clients:]
        name = f"{len(self.rows) + 1:03}-{engine}-{calls}x{seconds}"
        path = self.directory / f"{name}.jsonl"
        process = subprocess.Popen(
            ["taskset", "-c", ",".join(map(str, mask))]
            + [sys.executable, HERE / "capacity.py", "--out", path, "--engine", engine]
            + [
                "--calls",
                str(calls),
                "--workers",
                str(workers),
                "--clients",
                str(clients),
            ]
            + ["--seconds", str(seconds), "--turnover", "60", "--max-wait-us", "3000"]
            + ["--server-loop", "uvloop", "--client-loop", "uvloop"]
            + ["--vad-dispatch", "direct", "--turn-tracking", "off"],
            stderr=(self.directory / f"{name}.err").open("w"),
        )
        watchers = [
            subprocess.Popen(
                ["taskset", "-c", str(cpu), sys.executable, HERE / "pauses.py"],
                stdout=(self.directory / f"{name}.pauses-{cpu}.jsonl").open("w"),
            )
            for cpu in mask
        ]
        samples, done = [], threading.Event()

        def sampler():
            while not done.wait(60):
                try:
                    samples.append(sample_children(process.pid))
                except (FileNotFoundError, ProcessLookupError):
                    pass  # The replay ended while we read /proc.

        thread = threading.Thread(target=sampler)
        thread.start()
        try:
            process.wait(seconds + 600)
        finally:
            for started in (process, *watchers):
                started.kill()
            done.set()
            thread.join()
        (self.directory / f"{name}.procs.json").write_text(json.dumps(samples))
        recording = [json.loads(line) for line in path.read_text().splitlines()]
        last = recording[-1] if recording else {}
        row = {
            "file": path.name,
            "engine": engine,
            "calls": calls,
            "seconds": seconds,
            **judge(recording),
            "busiest_client_pct": max(
                (
                    max(r["cpu_by_client_pct"])
                    for r in recording
                    if "end" in r and "p99_ms" in r
                ),
                default=None,
            ),
            **{
                key: last.get(key)
                for key in (
                    "p99_ms",
                    "p999_ms",
                    "max_ms",
                    "send_p99_ms",
                    "first_after_join_p99_ms",
                    "over_20ms",
                    "frames",
                    "cpu_ns",
                    "peak_sampled_rss_bytes",
                    "states_sha256",
                )
            },
        }
        self.rows.append(row)
        print(json.dumps(row), flush=True)
        return row, samples

    def summary(self, **results):
        states = {}
        for row in self.rows:
            if row["states_sha256"]:
                key = row["calls"], row["seconds"]
                states.setdefault(key, set()).add(row["states_sha256"])
        results = {
            "fingerprint": fingerprint(),
            "cpu": next(
                line.split(":")[1].strip()
                for line in Path("/proc/cpuinfo").read_text().splitlines()
                if line.startswith(("model name", "CPU part"))
            ),
            "platform": platform.platform(),
            "cpus": sorted(os.sched_getaffinity(0)),
            "identical_states": all(len(found) == 1 for found in states.values()),
            **results,
            "replays": self.rows,
        }
        (self.directory / "summary.json").write_text(
            json.dumps(results, indent=2) + "\n"
        )
        return results["identical_states"]


def limits(campaign):
    searches = {engine: search() for engine in ENGINES}
    pending = {engine: next(steps) for engine, steps in searches.items()}
    found, order = {}, list(ENGINES)
    while pending:
        for engine in [name for name in order if name in pending]:
            row, _ = campaign.replay(engine, *pending[engine])
            # Loading a model for every new call can fail stock at any load.
            ok = row["steady" if engine == "stock" else "pass"]
            try:
                pending[engine] = searches[engine].send(ok)
            except StopIteration as end:
                found[engine] = end.value
                del pending[engine]
        order.reverse()
    calls = rated(found["koetaba"])
    return campaign.summary(limits=found, rated=calls) and calls > 0


def qualify(campaign, calls):
    while calls > 0:
        if all(campaign.replay("koetaba", calls, HOUR)[0]["pass"] for _ in range(3)):
            break
        calls -= STEP
    if calls > 0:
        campaign.replay("stock", calls, HOUR)
    return campaign.summary(qualified=max(calls, 0)) and calls > 0


def endure(campaign, calls, hours):
    calls = min(calls, ENDURANCE_CALLS)
    row, samples = campaign.replay("koetaba", calls, hours * HOUR)
    change = growth(samples)
    leaking = leaks(change) if change else ["not measured"]
    same = campaign.summary(
        endured=row["pass"] and not leaking, growth=change, leaking=leaking
    )
    return same and row["pass"] and not leaking


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=["limits", "qualify", "endure"])
    parser.add_argument("directory", type=Path)
    parser.add_argument("--calls", type=int, help="Required after limits")
    parser.add_argument("--hours", type=int, default=24)
    args = parser.parse_args()
    if args.phase != "limits" and not args.calls:
        parser.error("Specify --calls from the previous phase")
    args.directory.mkdir(parents=True)
    campaign = Campaign(args.directory)
    if args.phase == "limits":
        return limits(campaign)
    if args.phase == "qualify":
        return qualify(campaign, args.calls)
    return endure(campaign, args.calls, args.hours)


if __name__ == "__main__":
    raise SystemExit(not main())
