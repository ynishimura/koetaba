"""Diagnose saved capacity JSONL files without running a trial or scoring quality."""

import argparse
import json
import os
from pathlib import Path

from capacity import FPS, evaluate, fingerprint
from quality import progress

SOAK = Path(__file__).with_name("results") / "soak"
NOTES = [
    "Only complete trials have overall p99. Completion does not imply a quality pass.",
    "Sender and after-send counts overlap. Do not add percentiles. After-send includes both endpoints and transport.",
    "Server and client counts group the same frames by process. Rotated routing spreads simultaneous replacements.",
    "Compare equal work, CPU sets, fixture and state digest on a quiet host. Alternate revisions and trace event-loop stalls before attributing a cause.",
]


def check_counts(start, row, metric, total):
    for group, n in [
        ("server", start["workers"]),
        ("client", len(start["client_cpus"])),
    ]:
        key = f"{metric}_by_{group}"
        if key in row:
            counts = row[key]
            if len(counts) != n or sum(counts) != total or any(c < 0 for c in counts):
                raise ValueError(f"Inconsistent {key} at {row['end']}s")


def process_totals(minutes, key):
    if not minutes or any(key not in m for m in minutes):
        return None
    return [sum(group) for group in zip(*(m[key] for m in minutes), strict=True)]


def summarize(rows, current):
    if not rows or rows[0]["event"] != "start":
        raise ValueError("Expected a trial starting with a start event")
    start, last = rows[0], rows[-1]
    terminal = last["event"] in ("complete", "overload")
    minutes = rows[1:-1] if terminal else rows[1:]
    previous = 0
    for minute in minutes:
        end = min(previous + 60, start["seconds"])
        if (
            minute["event"] != "interval"
            or end <= previous
            or minute["end"] != end
            or minute["frames"] != (end - previous) * FPS * start["calls"]
        ):
            raise ValueError("Missing or invalid interval")
        check_counts(start, minute, "late", minute["over_20ms"])
        previous = end

    result = progress(rows)
    result.update(
        start=start,
        source_matches=start.get("fingerprint") == current,
        late_by_server=process_totals(minutes, "late_by_server"),
        late_by_client=process_totals(minutes, "late_by_client"),
    )
    if last["event"] == "complete":
        outcome = evaluate(rows)
        if "worst_interval_ms" not in outcome:
            raise ValueError(outcome["reason"])
        result["budget"] = outcome
        result["complete"] = last
    elif last["event"] == "overload":
        end = min(previous + 60, start["seconds"])
        if (
            last["end"] != end
            or last["scheduled"] != end * FPS * start["calls"]
            or not 0 < result["outstanding"] <= (end - previous) * FPS * start["calls"]
        ):
            raise ValueError("Inconsistent overload checkpoint")
        check_counts(start, last, "missing", result["outstanding"])
        result["overload"] = last
    if minutes:
        worst = max(minutes, key=lambda m: m["p99_ms"])
        frames = sum(m["frames"] for m in minutes)
        after = all("after_send_p99_ms" in m for m in minutes)
        result.update(
            worst_minute=(worst["end"] + 59) // 60,
            sender_over_budget=sum(m["send_p99_ms"] > 20 for m in minutes),
            after_send_over_budget=sum(m["after_send_p99_ms"] > 20 for m in minutes)
            if after
            else None,
            both_over_budget=sum(
                m["send_p99_ms"] > 20 and m["after_send_p99_ms"] > 20 for m in minutes
            )
            if after
            else None,
            frames=frames,
            late=sum(m["over_20ms"] for m in minutes),
            server_core_pct=round(
                sum(m["server_core_pct"] * m["frames"] for m in minutes) / frames, 2
            ),
        )
    return result


def collect(paths):
    current = fingerprint()
    trials = []
    for path in paths:
        files = sorted(path.glob("*.jsonl")) if path.is_dir() else [path]
        if not files:
            raise ValueError(f"No JSONL recordings in {path}")
        for file in files:
            try:
                rows = [json.loads(line) for line in file.read_text().splitlines()]
                trials.append(
                    {"path": os.path.relpath(file), **summarize(rows, current)}
                )
            except (KeyError, ValueError, TypeError) as error:
                raise ValueError(f"{file}: {error}") from error
    return {
        "source": current,
        "trials": sorted(trials, key=lambda trial: trial["calls"]),
        "notes": NOTES,
    }


def paired_savings(trials):
    """Compare two completed trials validated by summarize()."""
    by_engine = {trial["start"].get("engine"): trial for trial in trials}
    stock = by_engine.pop("stock", None)
    if len(trials) != 2 or not stock or len(by_engine) != 1:
        raise ValueError("Supply one stock and one Koetaba trial")
    (shared,) = by_engine.values()

    def settings(trial):
        start = trial["start"]
        if not start.get("fixture_sha256") or not start.get("fingerprint"):
            raise ValueError("Need source and fixture hashes for a paired comparison")
        ignored = {"engine", "started_utc", "max_wait_us"}
        return {k: v for k, v in start.items() if k not in ignored}

    if settings(stock) != settings(shared):
        raise ValueError("Replay settings, source or fixture differ")
    a, b = stock.get("complete"), shared.get("complete")
    if (
        not a
        or not b
        or not a.get("states_sha256")
        or a["states_sha256"] != b.get("states_sha256")
    ):
        raise ValueError("Require two completed trials with matching state hashes")

    def saving(key):
        if min(a.get(key, 0), b.get(key, 0)) <= 0:
            raise ValueError(f"Missing or invalid {key}")
        return round(100 * (a[key] - b[key]) / a[key], 3)

    return {
        "cpu_pct": saving("cpu_ns"),
        "peak_rss_pct": saving("peak_sampled_rss_bytes"),
    }


def render(report):
    def known(value):
        return "unknown" if value is None else value

    lines = [f"Source {report['source'][:12]} | scheduled-to-reply budget 20 ms"]
    for r in report["trials"]:
        start = r["start"]
        source = "current source" if r["source_matches"] else "different source"
        if not start.get("fingerprint"):
            source = "unknown source"
        lines.append(f"\n{r['calls']} calls | {r['status']} | {r['path']}")
        lines.append(
            f"  {source} {start.get('fingerprint', '')[:12]} | "
            f"{start['workers']} workers | turnover {start['turnover']}s | "
            f"CPUs server {start['server_cpus']} client {start['client_cpus']}"
        )
        if "server_loop" in start:
            wait = start.get("max_wait_us")
            lines.append(
                f"  {start.get('engine', 'koetaba')} | {start['server_loop']} | "
                f"{start['vad_dispatch']} VAD | "
                f"{start.get('server_affinity', 'shared')} server CPUs | "
                f"{start.get('client_loop', 'asyncio')} clients"
                f" | turn tracking {start.get('turn_tracking', 'on')}"
                + (f" | batch wait {wait} us" if wait is not None else "")
            )
        intervals = (
            f"{r['minutes_in_budget']}/{r['intervals']}"
            if r["intervals"]
            else "no observations"
        )
        lines.append(
            f"  recorded {r['seconds_recorded']}/{r['seconds_planned']}s | intervals in budget {intervals}"
        )
        if "complete" in r:
            total = r["complete"]
            if "peak_sampled_rss_bytes" in total:
                mib = total["peak_sampled_rss_bytes"] / 2**20
                lines.append(f"  peak sampled server RSS {mib:.1f} MiB")
            lines.append(
                f"  overall p99 (ms) {r['p99_ms']} | send {total['send_p99_ms']} | "
                f"after {known(total.get('after_send_p99_ms'))} | "
                f"join {known(total.get('first_after_join_p99_ms'))}"
            )
            if "join_send_p99_ms" in total:
                lines.append(
                    f"  first replies | send p99 {total['join_send_p99_ms']} ms | "
                    f"after send p99 {total['join_after_send_p99_ms']} ms | "
                    f"late {total['joins_over_20ms']}/{total['replacements']}"
                )
            if sample := total.get("join_p99_sample"):
                lines.append(
                    f"  join p99 session {sample['session']} | offsets (us) "
                    f"previous reply {sample['previous_reply_us']} "
                    f"closed {sample['closed_us']} connected {sample['connected_us']} "
                    f"ready {sample['ready_us']} send {sample['send_us']} "
                    f"reply {sample['reply_us']} | "
                    f"server setup {sample['server_setup_duration_us']} us"
                )
            lines.append(f"  {r['budget']['reason']}")
        if r["intervals"]:
            lines.append(
                f"  worst minute #{r['worst_minute']} p99 {r['worst_interval_ms']} ms | "
                f"intervals >20 ms send {r['sender_over_budget']} "
                f"after {known(r['after_send_over_budget'])} both {known(r['both_over_budget'])}"
            )
            lines.append(
                f"  server CPU {r['server_core_pct']}% | late {r['late']}/{r['frames']} | "
                f"server {known(r['late_by_server'])} client {known(r['late_by_client'])}"
            )
        if "overload" in r:
            stop = r["overload"]
            lines.append(
                f"  checkpoint {stop['end']}s | outstanding {r['outstanding']}/{stop['scheduled']} | "
                f"server {known(stop.get('missing_by_server'))} client {known(stop.get('missing_by_client'))}"
            )
    if "paired_savings" in report:
        pair = report["paired_savings"]
        lines.append(
            f"\nKoetaba savings vs stock | server CPU {pair['cpu_pct']}% | "
            f"peak sampled server RSS {pair['peak_rss_pct']}%"
        )
    return "\n".join([*lines, "", *report["notes"]])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "paths",
        type=Path,
        nargs="*",
        help="Files or directories (default: initial and latest soak)",
    )
    parser.add_argument("--json", action="store_true")
    parser.add_argument(
        "--pair", action="store_true", help="Match one trial per engine"
    )
    args = parser.parse_args(argv)
    try:
        report = collect(args.paths or [SOAK / "initial", SOAK])
        if args.pair:
            report["paired_savings"] = paired_savings(report["trials"])
    except (OSError, ValueError) as error:
        parser.error(str(error))
    print(json.dumps(report, indent=2) if args.json else render(report))


if __name__ == "__main__":
    main()
