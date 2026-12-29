"""Present the trials of a benchmark as text, JSON or one HTML file.

All three show the same numbers, because they format the same rows. This module
needs nothing but the standard library.
"""

import json
from html import escape

from .._doctor import public
from .summary import BUDGET_MS, PERCENTILES, STAGES, STOCK, summarize

KIND, SCHEMA = "koetaba-benchmark", 1
# Smaller differences can disappear when the trials are repeated.
MIN_ROUNDS, MIN_SAVED_PERCENT = 3, 5


def document(environment, fixture, settings, trials):
    """Return everything that a report shows. It holds no audio and no paths."""
    trials = [
        trial | ({"error": public(trial["error"])} if "error" in trial else {})
        for trial in trials
    ]
    rows = summarize(trials)
    return {
        "kind": KIND,
        "schema": SCHEMA,
        "environment": environment,
        "fixture": fixture,
        "settings": settings,
        "trials": trials,
        "summary": rows,
        "advice": advise(rows, settings),
    }


def read(path):
    """Read a report that write() saved, and compute its results again."""
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(found, dict) or found.get("kind") != KIND:
            raise ValueError(f"{path.name} is not a Koetaba benchmark")
        if found.get("schema") != SCHEMA:
            raise ValueError(
                f"{path.name} has schema {found.get('schema')}. "
                f"This version of koetaba reads schema {SCHEMA}"
            )
        parts = "environment", "fixture", "settings", "trials"
        return document(*(found[part] for part in parts))
    except (AttributeError, KeyError, TypeError, ZeroDivisionError) as exc:
        raise ValueError(f"{path.name} is incomplete: {exc!r}") from exc


def write(path, report):
    path.write_text(
        json.dumps(report, indent=1, allow_nan=False) + "\n", encoding="utf-8"
    )


def rejection(row, rows, rounds):
    """Say why a configuration is no improvement, or return None."""
    if row["problems"]:
        return "has no valid result"
    if row["slow_trials"]:
        return (
            f"had a reply p99 above {BUDGET_MS} ms in "
            f"{row['slow_trials']} of {rounds} rounds"
        )
    if row["cpu_saved_range"] is None:
        return "used too little CPU time to measure"
    if row["cpu_saved_range"][0] < MIN_SAVED_PERCENT:
        return f"did not save {MIN_SAVED_PERCENT}% CPU time in every round"
    for other in rows:
        if (
            (other["mode"], other["calls"]) == (STOCK, row["calls"])
            and not other["problems"]
            and not other["slow_trials"]
            and other["cpu_seconds"] <= row["cpu_seconds"]
        ):
            processes = plural(other["processes"], "process", "es")
            return f"used no less CPU time than stock Pipecat in {processes}"
    return None


def advise(rows, settings):
    """Pick a tested configuration for each load, if one is better than stock.

    Differences in CPU time below the smallest saving that counts are ignored,
    so the faster replies decide between two such configurations.
    """
    rounds = settings["rounds"]
    if settings["smoke"]:
        return []
    advice = []
    for calls in sorted({row["calls"] for row in rows}):
        tested = [r for r in rows if r["calls"] == calls and r["mode"] != STOCK]
        reasons, good = [], []
        for row in tested:
            reason = rejection(row, rows, rounds)
            if rounds < MIN_ROUNDS:
                reason = f"needs at least {MIN_ROUNDS} rounds"
            if reason:
                processes = plural(row["processes"], "process", "es")
                reasons.append(f"{row['mode']} in {processes} {reason}")
            else:
                good.append(row)
        least = min((row["cpu_seconds"] for row in good), default=0)
        near = least * (1 + MIN_SAVED_PERCENT / 100)
        choice = min(
            (row for row in good if row["cpu_seconds"] <= near),
            key=lambda row: row["reply_p99_ms"],
            default=None,
        )
        advice.append(
            {
                "calls": calls,
                "processes": choice and choice["processes"],
                "mode": choice and choice["mode"],
                "options": choice and settings["policies"][choice["mode"]],
                "rejected": reasons,
                "tested": {
                    "processes": sorted({row["processes"] for row in tested}),
                    "modes": [STOCK, *settings["policies"]],
                    "seconds": settings["seconds"],
                    "rounds": rounds,
                },
            }
        )
    return advice


def plural(count, noun, ending="s"):
    return f"{count} {noun}{ending if count != 1 else ''}"


def number(value, form, unit=""):
    return "-" if value is None else format(value, form) + unit


# The cells of each table, shared by the terminal and the HTML file.
TRIAL = "Calls", "Processes", "Mode"
COST = "CPU s", "Cores", "CPU saved", "Range %", "Peak MiB", "Saved", "Windows", "Batch"
LATENCY = (
    "Reply p50", "p95", "p99", "Pipeline p50", "p95", "p99", f"Over {BUDGET_MS} ms"
)  # fmt: skip


def name(row):
    return [str(row["calls"]), str(row["processes"]), str(row["mode"])]


def cost(row):
    cells = [number(row["cpu_seconds"], ".2f"), number(row["cores"], ".2f"), "", ""]
    memory = [number(row["peak_rss_mib"], ".0f"), ""]
    if "cpu_saved_percent" in row:
        spread = " to ".join(map(str, row["cpu_saved_range"] or ["-"]))
        cells[2:] = number(row["cpu_saved_percent"], ".1f", "%"), spread
        memory[1] = number(row["rss_saved_percent"], ".0f", "%")
    return [*cells, *memory, str(row["windows"]), number(row["mean_batch"], ".2f")]


def latency(row):
    keys = [f"{stage}_{p}_ms" for stage in STAGES for p in PERCENTILES]
    return [*(number(row[key], ".2f") for key in keys), str(row["replies_over_20ms"])]


def problems(rows):
    for row in rows:
        for reason in row["problems"]:
            calls = plural(row["calls"], "call")
            processes = plural(row["processes"], "process", "es")
            yield f"No result for {calls}, {processes}, {row['mode']}: {reason}"


def suggestions(report):
    """Return one sentence per load, then the range that was tested."""
    rows = {tuple(name(row)): row for row in report["summary"]}
    for item in report["advice"]:
        calls = plural(item["calls"], "call")
        if item["mode"] is None:
            reasons = ", and ".join(item["rejected"])
            yield f"{calls}: keep the current analyzer, because {reasons}."
            continue
        row = rows[tuple(name(item))]
        options = ", ".join(f"{k}={v}" for k, v in item["options"].items())
        low, high = row["cpu_saved_range"]
        yield (
            f"{calls}: VadPool({options}) in "
            f"{plural(item['processes'], 'process', 'es')}. "
            f"It saved {row['cpu_saved_percent']}% CPU time ({low} to {high}) "
            f"with a reply p99 of {row['reply_p99_ms']:.2f} ms."
        )
    if report["advice"]:
        tested = report["advice"][0]["tested"]
        counts = sorted({row["processes"] for row in report["summary"]})
        yield (
            f"Tested only {', '.join(tested['modes'])} with "
            f"{', '.join(map(str, counts))} server processes, "
            f"{tested['seconds']:g} seconds per call and "
            f"{plural(tested['rounds'], 'round')}."
        )


def verdict(report):
    """Return the last line, or None if a configuration has no result."""
    if any(row["problems"] for row in report["summary"]):
        return None
    decisions = sum(
        trial["calls"] * trial["frames"]
        for trial in report["trials"]
        if trial["mode"] != STOCK
    )
    return f"OK  all {decisions} speech decisions match stock Pipecat"


def lay_out(heads, cells):
    """Align the first three columns, which name the trial, and the numbers."""
    lines = [heads, *cells]
    widths = [max(map(len, column)) for column in zip(*lines, strict=True)]
    for line in lines:
        yield "  ".join(
            cell.ljust(width) if i == 2 else cell.rjust(width)
            for i, (cell, width) in enumerate(zip(line, widths, strict=True))
        )


def text(report):
    """Return the lines to print. A row with a problem shows only the reason."""
    rows, rounds = report["summary"], report["settings"]["rounds"]
    valid = [row for row in rows if not row["problems"]]
    # Two short trials say nothing about speed.
    if valid and not report["settings"]["smoke"]:
        middle = f"median of {plural(rounds, 'round')}"
        yield f"Server CPU and memory, {middle}"
        yield from lay_out([*TRIAL, *COST], [name(row) + cost(row) for row in valid])
        yield ""
        yield f"Latency in ms, {middle}"
        cells = [name(row) + latency(row) for row in valid]
        yield from lay_out([*TRIAL, *LATENCY], cells)
        yield ""
    yield from problems(rows)
    yield from suggestions(report)
    if line := verdict(report):
        yield line


STYLE = """
:root{color-scheme:light dark;--card:#fff;--ink:#191919;--soft:#666;--line:#e7e7e7;
--axis:#c2c2c2;--rest:#8a8a8a;--a:#23805a;--b:#a8620a}
@media (prefers-color-scheme:dark){:root{--card:#191919;--ink:#efefef;--soft:#a6a6a6;
--line:#303030;--axis:#5a5a5a;--rest:#9a9a9a;--a:#35a072;--b:#d9982a}}
body{margin:0 auto;max-width:60rem;padding:1.5rem 1rem 4rem;background:var(--card);
color:var(--ink);font:1rem/1.55 system-ui,sans-serif;overflow-wrap:anywhere}
h1{font-size:1.5rem;line-height:1.25}h2{font-size:1.1rem;margin:2.5rem 0 .5rem}
p,li{max-width:44rem}.soft{color:var(--soft);font-size:.875rem}
.bad{border-left:3px solid var(--b);padding-left:.75rem}
.scroll{overflow-x:auto}.scroll:focus-visible{outline:2px solid var(--a);outline-offset:2px}
table{border-collapse:collapse;font-size:.875rem;font-variant-numeric:tabular-nums;
white-space:nowrap;overflow-wrap:normal}
caption{text-align:left;color:var(--soft);padding-bottom:.4rem;white-space:normal}
th,td{padding:.35rem .7rem;text-align:right;border-bottom:1px solid var(--line)}
th{font-weight:600}.word{text-align:left}
dl{display:grid;grid-template-columns:max-content 1fr;gap:.25rem 1rem;font-size:.875rem}
dt{color:var(--soft)}dd{margin:0}
.plot{display:grid;grid-template-columns:max-content 1fr;gap:.45rem .9rem;
font-size:.875rem;align-items:center;margin:0 .5rem 2rem 0}
.track{position:relative;height:1.1rem;border-bottom:1px solid var(--line)}
.track i{position:absolute;top:.2rem;width:.6rem;height:.6rem;margin-left:-.3rem;
border-radius:50%;box-shadow:0 0 0 2px var(--card);background:var(--a)}
.track i.rest{background:var(--rest)}
.track b{position:absolute;top:0;bottom:0;border-left:1px dashed var(--axis)}
.axis{position:relative;height:1.2rem;color:var(--soft);font-size:.8rem}
.axis span{position:absolute;transform:translateX(-50%);white-space:nowrap}
@media (max-width:40rem){.plot{grid-template-columns:1fr;gap:.1rem;margin-left:.5rem}
.track{margin-bottom:.6rem}.name{display:none}}
.key i{display:inline-block;width:.6rem;height:.6rem;border-radius:50%;
background:var(--a);margin:0 .35rem 0 0}.key i.rest{background:var(--rest);margin-left:1rem}
"""


def table(caption, heads, cells, words=(2,)):
    """A table that scrolls on narrow screens, by keyboard as well."""

    def line(tag, values):
        return "<tr>" + "".join(
            f"<{tag}{' class=word' if i in words else ''}"
            f"{' scope=col' if tag == 'th' else ''}>{escape(str(value))}</{tag}>"
            for i, value in enumerate(values)
        ) + "</tr>"  # fmt: skip

    return (
        f'<div class="scroll" role="region" tabindex="0" aria-label="{escape(caption)}">'
        f"<table><caption>{escape(caption)}</caption><thead>{line('th', heads)}</thead>"
        f"<tbody>{''.join(line('td', row) for row in cells)}</tbody></table></div>"
    )


def plot(rows, marks, low, high, line, unit, label):
    """One line of dots per configuration. The table below has the numbers."""

    def at(value):
        return f"left:{100 * (value - low) / ((high - low) or 1):.2f}%"

    lines = []
    for row in rows:
        calls = plural(row["calls"], "call")
        processes = plural(row["processes"], "process", "es")
        title = f"{calls}, {processes}, {row['mode']}"
        lines.append(f"<span>{escape(title)}</span>")
        dots = "".join(
            f'<i{" class=rest" if rest else ""} style="{at(value)}" '
            f'title="{escape(title)}"></i>'
            for value, rest, title in marks(row)
        )
        lines.append(f'<div class="track"><b style="{at(line)}"></b>{dots}</div>')
    # Leave out an end of the axis that would touch the label of the line.
    ends = [end for end in (low, high) if abs(end - line) > (high - low) / 5]
    axis = "".join(
        f'<span style="{at(value)}">{value:.0f}{unit}</span>' for value in [*ends, line]
    )
    lines.append(f'<span class="name"></span><div class="axis">{axis}</div>')
    return f'<div class="plot" role="img" aria-label="{escape(label)}">{"".join(lines)}</div>'


def html(report):
    """Return one page without scripts, links to other files or audio."""
    rows, settings = report["summary"], report["settings"]
    rounds, trials = settings["rounds"], report["trials"]
    shown = [] if settings["smoke"] else [row for row in rows if not row["problems"]]
    pairs = {
        (t["calls"], t["processes"], t["pair"], t["mode"]): t for t in trials
    }  # fmt: skip

    def of(row, mode=None):
        """Return the trials of a row, or of stock Pipecat next to it."""
        key = row["calls"], row["processes"]
        return [
            pairs[(*key, pair, mode or row["mode"])]
            for pair in sorted({t["pair"] for t in trials})
        ]

    def saved(row):
        for ours, stock in zip(of(row), of(row, STOCK), strict=True):
            value = 100 * (1 - ours["cpu_ns"] / stock["cpu_ns"])
            yield value, False, f"Round {ours['pair']}: {value:.1f}%"

    def replies(row):
        for trial in of(row):
            value = trial["reply_p99_ms"]
            yield (
                value,
                row["mode"] == STOCK,
                f"Round {trial['pair']}: {value:.2f} ms",
            )

    body = ["<h1>Koetaba and stock Pipecat on this machine</h1>"]
    if line := verdict(report):
        body.append(f"<p>{escape(line.replace('OK  a', 'A'))}.</p>")
    failed = list(problems(rows))
    if failed:
        items = "".join(f"<li>{escape(line)}</li>" for line in failed)
        body.append(
            "<h2>Without a result</h2><p>These trials did not do the same work as "
            f"stock Pipecat, so their speed is not shown.</p><ul class=bad>{items}</ul>"
        )
    if settings["smoke"]:
        body.append(
            "<p>This was a smoke test. It is too short to say anything about speed.</p>"
        )
    if advice := list(suggestions(report)):
        items = "".join(f"<li>{escape(line)}</li>" for line in advice[:-1])
        body.append(
            f"<h2>What to choose</h2><ul>{items}</ul><p class=soft>"
            f"{escape(advice[-1])} A choice must save at least {MIN_SAVED_PERCENT}% "
            f"in every round and keep the reply p99 within {BUDGET_MS} ms. A few "
            "seconds do not show how many calls a server can hold.</p>"
        )
    middle = f"median of {plural(rounds, 'round')}"
    compared = [row for row in shown if row.get("cpu_saved_range")]
    if compared:
        values = [value for row in compared for value, *_ in saved(row)]
        body.append(
            "<h2>Server CPU time saved</h2><p class=soft>One dot per round. The "
            "dashed line is stock Pipecat. A dot to its left used more CPU time.</p>"
            + plot(
                compared, saved, min(0, *values), max(0, *values), 0, "%",
                "CPU time saved in each round. The next table has the medians.",
            )
        )  # fmt: skip
    if shown:
        body.append(
            table(
                f"Server CPU and memory, {middle}",
                [*TRIAL, *COST],
                [name(row) + cost(row) for row in shown],
            )
        )
        values = [value for row in shown for value, *_ in replies(row)]
        body.append(
            "<h2>Time to reply, p99</h2><p class=soft>One dot per round. The dashed "
            f"line is {BUDGET_MS} ms, the time between two packets.</p>"
            '<p class="soft key"><i></i>Koetaba<i class="rest"></i>Stock Pipecat</p>'
            + plot(
                shown, replies, 0, max(BUDGET_MS, *values), BUDGET_MS, " ms",
                "Reply p99 of each round. The next table has the medians.",
            )
            + table(
                f"Latency in ms, {middle}",
                [*TRIAL, *LATENCY],
                [name(row) + latency(row) for row in shown],
            )
        )  # fmt: skip
    facts = {
        **report["environment"],
        "Audio": f"{report['fixture']['description']}, SHA-256 "
        f"{report['fixture']['sha256']}",
        "Sample rate": f"{settings['sample_rate']} Hz",
        "Audio per call": f"{settings['seconds']:g} s",
        "Rounds": rounds,
    }
    items = "".join(
        f"<dt>{escape(str(key))}</dt><dd>{escape(str(value))}</dd>"
        for key, value in facts.items()
    )
    body.append(f"<h2>How it was measured</h2><dl>{items}</dl>")
    heads = ["Order", "Round", *TRIAL, "Replies", "Windows", "Runs", "CPU s"]
    heads += ["Elapsed s", "Peak MiB", "Reply p99", "Error"]
    keys = "replies", "windows", "batches"
    cells = [
        [
            trial["order"], trial["pair"], *name(trial),
            *(trial.get(key, "-") for key in keys),
            *(
                number(value if value is None else value / scale, form)
                for key, scale, form in (
                    ("cpu_ns", 1e9, ".3f"), ("elapsed_ns", 1e9, ".2f"),
                    ("peak_rss", 2**20, ".0f"), ("reply_p99_ms", 1, ".2f"),
                )
                for value in [trial.get(key)]
            ),
            trial.get("error", ""),
        ]
        for trial in trials
    ]  # fmt: skip
    if not settings["smoke"]:
        body.append(
            "<h2>Every trial</h2>"
            + table("In the order in which they ran", heads, cells, words=(4, 12))
        )
    return (
        '<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8">'
        '<meta http-equiv="Content-Security-Policy" '
        "content=\"default-src 'none'; style-src 'unsafe-inline'\">"
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>Koetaba benchmark</title><style>{STYLE}</style></head><body>"
        + "\n".join(body)
        + "</body></html>\n"
    )
