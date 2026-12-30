"""Compare detectors for LiveKit Agents jobs, for `koetaba benchmark`.

Each call is an AgentSession in a process of its own, as AgentServer runs it.
The scripts next to this file do the work and also run from a checkout. This
adds the checks before a run, generated speech and the words for the result.
"""

import json
import math
import os
import subprocess
import sys
from array import array
from html import escape
from importlib.metadata import version
from itertools import pairwise
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory

from koetaba._benchmark.audio import little_endian, speech
from koetaba._benchmark.report import STYLE, lay_out, plural, table
from koetaba._benchmark.summary import BUDGET_MS

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
import series

KIND, SCHEMA = "koetaba-livekit-benchmark", 1
TESTED = "1.9.6", "1.9.7"
CALLS = 1, 2, 4, 8, 16, 32, 64
PERIOD = 4.16  # Seconds of one utterance and the silence around it.
SETUPS = {
    "D": "LiveKit's bundled detector",
    "S": "Shared worker, bundled rules",
    "A": "livekit-plugins-silero",
    "B": "Koetaba in every job",
    "C": "Shared worker, plugin rules",
}
PAIRS = {
    "shared_vs_builtin": ("D", "S"),
    "shared_vs_plugin": ("A", "C"),
    "shared_vs_local": ("B", "C"),
}
# As in the comparison with Pipecat. Less can disappear in the next run.
MIN_ROUNDS, MIN_SAVED_PERCENT = 3, 5
MIB = 1024


def obstacle(calls):
    """Say why this host cannot run the comparison, or return None."""
    if sys.platform != "linux":
        return "The LiveKit profile needs Linux, where it can count shared memory once"
    if (found := version("livekit-agents")) not in TESTED:
        return f"The LiveKit profile needs LiveKit Agents {' or '.join(TESTED)}, not {found}"
    if wrong := [n for n in calls if n not in CALLS]:
        return f"The LiveKit profile takes {', '.join(map(str, CALLS))} calls, not {wrong[0]}"
    if not {0, 1, 2} <= os.sched_getaffinity(0):
        return "The LiveKit profile needs CPUs 0 to 2, one of them to watch the others"
    # The largest setup loads a model in every job.
    needed = 600 + 55 * max(calls)
    memory = Path("/proc/meminfo").read_text().partition("MemAvailable:")[2]
    if (available := int(memory.split()[0]) // MIB) < needed:
        return f"{plural(max(calls), 'job')} need about {needed} MiB, and {available} are free"
    return None


def fixture(folder):
    """Generated speech at 16 kHz. Every job hears it at another moment."""
    samples = [x for a, b in pairwise([*speech(), 0]) for x in (a, (a + b) // 2)]
    (folder / "16000.raw").write_bytes(little_endian(array("h", samples)))


def judge(rounds, name):
    """Compare one pair of setups at one load, in every round."""
    control, shared = PAIRS[name]
    pairs = [item["comparisons"][name] for item in rounds]
    result = {
        "calls": rounds[0]["calls"],
        "control": SETUPS[control],
        "shared": SETUPS[shared],
        "rounds": len(pairs),
        "slow_rounds": sum(
            item["rows"][shared]["events_ms"]["p99"] > BUDGET_MS for item in rounds
        ),
        "problem": None,
    }
    if any(
        pair["flag_errors"]
        or pair["jobs_with_shifted_events"]
        or pair["jobs_with_duration_changes"]
        for pair in pairs
    ):
        return result | {"problem": "the speech decisions differ"}
    for label, key in (("cpu", "cpu_saved_pct"), ("memory", "pss_saved_pct")):
        saved = [round(pair[key], 1) for pair in pairs]
        result[f"{label}_saved_percent"] = round(median(saved), 1)
        result[f"{label}_saved_range"] = [min(saved), max(saved)]
    return result


def change(result, label, noun):
    middle = result[f"{label}_saved_percent"]
    low, high = result[f"{label}_saved_range"]
    if low >= MIN_SAVED_PERCENT:
        return f"saved {middle}% {noun} ({low} to {high})"
    if high <= -MIN_SAVED_PERCENT:
        return f"used {-middle}% more {noun} ({-high} to {-low})"
    return f"made no clear difference in {noun} ({low} to {high}% saved)"


def conclusions(report):
    """One sentence per load and pair. A late or changed result never wins."""
    for result in report["results"]:
        title = f"{plural(result['calls'], 'call')}, instead of {result['control']}"
        if result["problem"]:
            yield f"{title}: no result, because {result['problem']}."
        elif report["smoke"]:
            continue
        elif result["rounds"] < MIN_ROUNDS:
            yield f"{title}: unknown, because it takes {MIN_ROUNDS} rounds."
        elif late := result["slow_rounds"]:
            yield (
                f"{title}: keep it, because sharing had a p99 above {BUDGET_MS} ms "
                f"in {late} of {result['rounds']} rounds."
            )
        else:
            yield (
                f"{title}: sharing {change(result, 'cpu', 'CPU time')} and "
                f"{change(result, 'memory', 'memory')}."
            )


def cells(report):
    """Medians of every setup. Memory counts pages of several jobs once."""
    loads = {}
    for item in report["rounds"]:
        loads.setdefault(item["calls"], []).append(item["rows"])
    for calls, rounds in sorted(loads.items()):
        for arm, setup in SETUPS.items():
            rows = [row[arm] for row in rounds]
            yield [
                str(calls),
                str(rows[0]["processes"]),
                setup,
                f"{median(row['cpu_s'] for row in rows):.2f}",
                f"{median(row['peak_pss_kib'] for row in rows) / MIB:.0f}",
                f"{median(row['events_ms']['p50'] for row in rows):.2f}",
                f"{median(row['events_ms']['p99'] for row in rows):.2f}",
                str(sum(row["events_ms"]["over_20"] for row in rows)),
                str(rows[0]["windows"]),
                shared_batches(rows),
            ]


def shared_batches(rows):
    """The share of inferences that scored more than one call."""
    sizes = [row["worker"]["sizes"] for row in rows if row["worker"]]
    if not sizes:
        return "-"
    total = sum(n for size in sizes for n in size.values())
    several = sum(n for size in sizes for k, n in size.items() if int(k) > 1)
    return f"{100 * several / total:.0f}%"


HEADS = [
    "Calls", "Processes", "Setup", "CPU s", "Peak MiB", "Event p50", "p99 ms",
    "Over 20 ms", "Windows", "Batches of several",
]  # fmt: skip


def document(summary, *, smoke, error=None):
    loads = {}
    for item in summary["rounds"]:
        loads.setdefault(item["calls"], []).append(item)
    return summary | {
        "kind": KIND,
        "schema": SCHEMA,
        "smoke": smoke,
        "error": error,
        "results": [
            judge(rounds, name) for _, rounds in sorted(loads.items()) for name in PAIRS
        ],
    }


def text(report):
    if report["rounds"] and not report["smoke"]:
        yield f"All processes of a setup, median of {plural(rounds(report), 'round')}"
        yield from lay_out(HEADS, list(cells(report)))
        yield ""
    yield from conclusions(report)
    if report["error"]:
        yield f"Incomplete: {report['error']}"
    elif not any(result["problem"] for result in report["results"]):
        windows = sum(
            row["windows"] for item in report["rounds"] for row in item["rows"].values()
        )
        yield f"OK  all speech decisions agree, from {windows} windows in {len(SETUPS)} setups"


def rounds(report):
    return len({item["round"] for item in report["rounds"]})


def html(report):
    """Return one page without scripts, links to other files or audio."""
    body = ["<h1>Shared and separate detectors for LiveKit Agents jobs</h1>"]
    if report["error"]:
        body.append(f"<p class=bad>Incomplete: {escape(report['error'])}</p>")
    if report["smoke"]:
        body.append("<p>This was a smoke test. It says nothing about speed.</p>")
    items = "".join(f"<li>{escape(line)}</li>" for line in conclusions(report))
    if items:
        body.append(f"<h2>What to choose</h2><ul>{items}</ul>")
    if report["rounds"] and not report["smoke"]:
        caption = (
            f"All processes of a setup, median of {plural(rounds(report), 'round')}. "
            "Memory counts a page that several processes share once"
        )
        body.append("<h2>Every setup</h2>" + table(caption, HEADS, cells(report)))
    facts = {**report.get("environment", {}).get("versions", {}), **limits(report)}
    items = "".join(
        f"<dt>{escape(str(key))}</dt><dd>{escape(str(value))}</dd>"
        for key, value in facts.items()
    )
    body.append(f"<h2>How it was measured</h2><dl>{items}</dl>")
    return (
        '<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8">'
        '<meta http-equiv="Content-Security-Policy" '
        "content=\"default-src 'none'; style-src 'unsafe-inline'\">"
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>Koetaba benchmark</title><style>{STYLE}</style></head><body>"
        + "\n".join(body)
        + "</body></html>\n"
    )


def limits(report):
    plan = report["plan"]
    return {
        "Calls": ", ".join(map(str, plan["calls"])),
        "Processes per call": 1,
        "Seconds per call": round(plan["loops"] * PERIOD, 2),
        "Rounds": plan["rounds"],
        "CPUs": plan["cpus"],
        "LiveKit's preloading": plan["preload"],
        "Audio": f"Generated speech at {plan['rate']} Hz",
    }


def show(report, args):
    for line in text(report):
        print(line)
    if args.json:
        args.json.write_text(json.dumps(report, indent=1) + "\n", encoding="utf-8")
    if args.html:
        args.html.write_text(html(report), encoding="utf-8")
    return int(
        bool(report["error"]) or any(row["problem"] for row in report["results"])
    )


def read(path):
    found = json.loads(path.read_text(encoding="utf-8"))
    if found["schema"] != SCHEMA:
        raise ValueError(f"{path.name} has schema {found['schema']}, not {SCHEMA}")
    return document(found, smoke=found["smoke"], error=found["error"])


def main(args):
    if args.saved:
        try:
            return show(read(args.saved), args)
        except (OSError, KeyError, ValueError) as exc:
            print(f"Cannot read {args.saved.name}: {exc!r}", file=sys.stderr)
            return 2
    if args.smoke:
        args.calls, args.rounds, args.seconds = [1, 2], 1, PERIOD
    if reason := obstacle(args.calls):
        print(reason, file=sys.stderr)
        return 1
    loops = math.ceil(args.seconds / PERIOD)
    cpus = min(8, len(os.sched_getaffinity(0)) - 2)
    trials = len(args.calls) * len(SETUPS) * args.rounds
    print(
        f"LiveKit Agents {version('livekit-agents')}. Every call is a job in a "
        f"process of its own, on {plural(cpus, 'CPU')}"
    )
    for name in SETUPS.values():
        print(f"  {name}")
    print(f"{trials} trials, about {trials * (loops * PERIOD + 6) / 60:.1f} minutes")
    done = []

    def progress(calls, i, arm, *_):
        done.append(arm)
        if sys.stderr.isatty():
            line = (
                f"Trial {len(done)} of {trials}: {plural(calls, 'call')}, {SETUPS[arm]}"
            )
            print(f"\r{line:<70}", end="", file=sys.stderr, flush=True)

    with TemporaryDirectory() as folder:
        fixture(Path(folder))
        out, error, code = Path(folder) / "series", None, 0
        options = {
            "--data": [folder], "--calls": args.calls, "--rounds": [args.rounds],
            "--loops": [loops], "--cpus": [cpus],
        }  # fmt: skip
        words = [str(x) for name, values in options.items() for x in (name, *values)]
        try:
            series.run(series.parse([str(out), *words]), progress)
        except KeyboardInterrupt:
            error, code = "stopped", 130
        except (subprocess.CalledProcessError, ValueError) as exc:
            # The trial has already written its own error to the terminal.
            reason = (
                "" if isinstance(exc, subprocess.CalledProcessError) else f": {exc}"
            )
            plan = json.loads((out / "plan.json").read_text())
            calls, arm = [
                (calls, arm) for calls, _, order in series.trials(plan) for arm in order
            ][min(len(done), trials - 1)]
            error = f"{SETUPS[arm]} failed with {plural(calls, 'call')}{reason}"
            code = 1
        finally:
            if sys.stderr.isatty():
                print("\r" + " " * 70 + "\r", end="", file=sys.stderr)
        whole = len(done) // len(SETUPS)
        summary = series.summarize(out, rounds=whole)
    shown = show(document(summary, smoke=args.smoke, error=error), args)
    return code or shown
