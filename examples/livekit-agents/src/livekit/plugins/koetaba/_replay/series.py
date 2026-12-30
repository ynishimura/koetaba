"""Run paired Linux replays without mixing jobs from different trials."""

import argparse
import hashlib
import json
import os
import subprocess
import sys
from itertools import islice
from pathlib import Path

from checks import ENVIRONMENT, compare, paired_summary

HERE = Path(__file__).parent
ARMS = {
    "D": ["D"],
    "E": ["E"],
    "F": ["F"],
    "G": ["G"],
    "H": ["H"],
    "S": ["C", "--policy", "builtin"],
    "A": ["A"],
    "B": ["B"],
    "C": ["C"],
    "U": ["C", "--uvloop"],
    "V": ["C", "--policy", "builtin", "--uvloop"],
    "T": ["C", "--batch", "1"],
    "W": ["C", "--wait-us", "2000"],
    "P": ["C", "--reserve-worker"],
    "M": ["C"],  # With both exporters. Their folder comes from the plan.
    "N": ["C", "--policy", "builtin", "--wait-us", "1800"],
    "X": [
        "C",
        "--policy",
        "builtin",
        "--reserve-worker",
        "--uvloop",
        "--wait-us",
        "1800",
    ],
}


def controls(plan):
    if plan.get("loop_sdk"):
        return "DH"
    if plan.get("parent_sdk"):
        return "DG"
    if plan.get("shared_sdk"):
        return "DF"
    if plan.get("inline"):
        return "DE"
    if plan.get("native_sha256"):
        return "DN"
    if plan.get("matrix_sha256"):
        return "DX"
    if plan.get("tune_wait"):
        return "CW"
    if plan.get("tune_affinity"):
        return "CP"
    if plan.get("exporters"):
        return "CM"
    return "DSABC"


def matched(rows, *, required="DSABC", deployment=False):
    if not set(required) <= rows.keys():
        raise ValueError("Missing control")
    owner = required in ("DG", "DH")
    for key, row in rows.items():
        options = ARMS[key]
        arm = options[0]
        detector = {
            "A": "livekit.plugins.silero.vad",
            "D": "livekit.agents.inference.vad",
        }.get(arm, "livekit.plugins.koetaba.vad")
        if (
            row["arm"] != arm
            or row["policy"] != ("builtin" if key in "DEFGHSVXN" else "plugin")
            or bool(row["uvloop"]) != ("--uvloop" in options)
            or row.get("owner", False) != owner
            or row["processes"] != row["calls"] + 2 + (arm in "CF" or owner)
            or row["batch"] != (1 if key in "TFGH" else 8)
            or row["wait_us"] != {"W": 2000, "X": 1800, "N": 1800}.get(key, 0)
            or row.get("reserve_worker", False) != ("--reserve-worker" in options)
            or bool(row.get("matrix_sha256")) != (key in "XN")
            or bool(row.get("native_sha256")) != (key == "N")
            or row.get("exporters", False) != (key == "M")
            or any(job["detector"] != detector for job in row["jobs"])
        ):
            raise ValueError(f"Incorrect configuration for {key}")
        # Both totals also include the forkserver and resource tracker.
        # Allow for floating-point addition in a different process order.
        if ("F" in rows or owner) and (
            len(row["job_cpu_s"]) != row["calls"]
            or row["cpu_s"] + 1e-6 < sum(row["job_cpu_s"]) + row["worker_cpu_s"]
            or row["peak_pss_kib"] != max(pss for pss, _ in row["memory_kib"])
        ):
            raise ValueError(f"Inconsistent CPU or memory totals for {key}")
        if key == "M":
            # Each backend has every window once, whatever the number of jobs.
            phases = "queue", "inference", "delivery"
            every = dict.fromkeys(phases, row["worker"]["stats"]["succeeded"])
            exports = row["worker"]["exports"]
            if exports != {"prometheus": every, "opentelemetry": every}:
                raise ValueError(f"Exporters missed or repeated windows: {exports}")
        if key in "FGH":
            stats = row["worker"]
            if (
                key == "H"
                and "flush_windows" in row
                and (
                    stats.get("connections") != row["calls"]
                    or stats.get("resets") != row["calls"] * len(row["flush_windows"])
                )
            ):
                raise ValueError(
                    "Expected one connection per job and one reset per flush"
                )
            if (
                stats["active_streams"] != row["calls"]
                or stats["succeeded"]
                != row["windows"] + row["calls"] * row["warm_windows_per_call"]
                or stats["errors"]
                or stats["model_cpu_ns"] <= 0
                or row["worker_cpu_s"] <= 0
            ):
                raise ValueError("Incomplete SDK worker")
    return {
        name: compare(
            rows[base],
            rows[candidate],
            same_engine=base in "BCST" or candidate in "EFGH",
            deployment=deployment,
        )
        for name, base, candidate in (
            ("shared_vs_builtin", "D", "S"),
            ("shared_vs_plugin", "A", "C"),
            ("shared_vs_local", "B", "C"),
            ("local_vs_plugin", "A", "B"),
            ("uvloop_vs_asyncio", "C", "U"),
            ("uvloop_vs_local", "B", "U"),
            ("uvloop_vs_plugin", "A", "U"),
            ("uvloop_vs_builtin", "D", "V"),
            ("uvloop_vs_asyncio_builtin", "S", "V"),
            ("batch_vs_single", "T", "C"),
            ("wait_vs_immediate", "C", "W"),
            ("reserved_vs_shared_cpus", "C", "P"),
            ("exporters_vs_none", "C", "M"),
            ("native_vs_builtin", "D", "N"),
            ("inline_vs_builtin", "D", "E"),
            ("shared_sdk_vs_builtin", "D", "F"),
            ("loop_sdk_vs_builtin", "D", "H"),
            ("parent_sdk_vs_builtin", "D", "G"),
            ("deployment_vs_stock" if deployment else "optimized_vs_builtin", "D", "X"),
        )
        if base in rows and candidate in rows
    }


def order_cycle(plan):
    """Rotate all six A/B/C orders and alternate the position of D/S (#16)."""
    if (
        plan["rounds"] >= 6
        and controls(plan) == "DSABC"
        and not plan["uvloop"]
        and not plan.get("single")
    ):
        return ["DSABC", "ACBSD", "DSBAC", "BCASD", "DSCAB", "CBASD"]
    return None


def trials(plan):
    for n in plan["calls"]:
        order = controls(plan)
        if n in plan["uvloop"]:
            order += "UV"
        if n in plan.get("single", []):
            order += "T"
        # Recorded plans without a cycle predate the six-order comparison.
        cycle = plan.get("order_cycle") or (order, order[::-1])
        for i in range(plan["rounds"]):
            yield n, i, cycle[i % len(cycle)]


def summarize(folder, *, rounds=None):
    """Recheck the plan before emitting a shareable numeric summary.

    ROUNDS limits this to the rounds that an interrupted series completed.
    """
    plan = json.loads((folder / "plan.json").read_text())
    result = {"plan": plan, "rounds": []}
    boundaries = (
        list(range(130, plan["loops"] * 130, 130)) if plan.get("flush_between") else []
    )
    if plan.get("flush_between") and (not boundaries or controls(plan) != "DH"):
        raise ValueError("Invalid segment plan")
    deployment = plan.get("deployment", False)
    common = [k for k in ENVIRONMENT if not (deployment and k == "preload")]
    if plan.get("streamed_input"):
        common.append("report_sha256")
    for n, i, order in islice(trials(plan), rounds):
        rows = {}
        for key in order:
            raw = (folder / f"{n}-{i}-{key}.json").read_bytes()
            row = rows[key] = json.loads(raw)
            env = {field: row[field] for field in common}
            tuned = deployment and key == "X"
            # 48 kHz input has an optional final 10 ms padding packet. Some
            # resamplers finish the last window before requesting that packet.
            packets = n * plan["loops"] * 416
            padding = n if plan["rate"] == 48000 else 0
            if (
                result.setdefault("environment", env) != env
                or row["calls"] != n
                or row["cpus"] != plan.get("cpus", 8)
                or row["rate"] != plan["rate"]
                or row.get("turn", "short") != plan.get("turn", "short")
                or row.get("retained_bytes", 0)
                != sum(j.get("retained_bytes", 0) for j in row["jobs"])
                or row.get("flush_windows", []) != boundaries
                or row.get("trim", "off") != plan.get("trim", "off")
                or row["warm_windows_per_call"] != plan["warm"] * 5
                or row["windows"] != n * plan["loops"] * 130
                or row.get("matrix_sha256")
                != (plan["matrix_sha256"] if key in "XN" else None)
                or row.get("native_sha256")
                != (plan["native_sha256"] if key == "N" else None)
                or bool(row.get("job_uvloop"))
                != (tuned or plan.get("job_uvloop", False))
                or row["preload"] != ("0" if tuned else plan.get("preload", "unset"))
                or row["inference_ms"]["n"] != row["windows"]
                or not packets <= row["publisher_ms"]["n"] <= packets + padding
            ):
                raise ValueError(f"Trial outside plan: {n}-{i}-{key}")
            row["sha256"] = hashlib.sha256(raw).hexdigest()
        pairs = matched(rows, required=controls(plan), deployment=deployment)
        inputs = [job["input"] for job in rows[order[0]]["jobs"]]
        if len(set(inputs)) != n or any(
            inputs != [job["input"] for job in row["jobs"]] for row in rows.values()
        ):
            raise ValueError("Unmatched or duplicate tracks")
        for row in rows.values():
            row["job_cpu_s"] = round(sum(row["job_cpu_s"]), 6)
            if plan.get("streamed_input"):
                row["initial_pss_kib"] = row["memory_kib"][0][0]
            for field in (*common, "jobs", "memory_kib"):
                del row[field]
        result["rounds"].append(
            {
                "calls": n,
                "round": i,
                "order": order,
                "rows": rows,
                "comparisons": pairs,
                "input_sha256": hashlib.sha256("".join(inputs).encode()).hexdigest(),
            }
        )
    if controls(plan) in ("DE", "DN", "DF", "DG", "DH", "CM"):
        result["paired"] = paired_summary(result["rounds"])
    return result


def show(*values):
    print(*values, flush=True)


def run(args, progress=show, **sources):
    if args.summarize:
        print(json.dumps(summarize(args.out), indent=2, allow_nan=False))
        return
    if args.turn != "short" and (
        not args.loop_sdk
        or args.rate != 16000
        or args.calls != [1]
        or args.flush_between
    ):
        raise ValueError("Use --loop-sdk --calls 1 at 16 kHz without a flush")
    if args.flush_between and (
        not args.loop_sdk or args.rate != 16000 or args.loops < 2 or args.trim != "off"
    ):
        raise ValueError(
            "Use --loop-sdk at 16 kHz with multiple periods and no heap trimming"
        )
    if args.trim != "off" and not args.loop_sdk:
        raise ValueError("Use --trim with --loop-sdk")
    if args.native and (not args.builtin_matrix or args.deployment):
        raise ValueError("Use --native with --builtin-matrix and matching jobs")
    if args.deployment and (
        not args.builtin_matrix
        or args.job_uvloop
        or "LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE" in os.environ
    ):
        raise ValueError(
            "Deployment needs --builtin-matrix and an unmodified SDK control"
        )
    if (
        args.tune_wait
        or args.tune_affinity
        or args.exporters
        or args.builtin_matrix
        or args.inline
        or args.shared_sdk
        or args.parent_sdk
        or args.loop_sdk
    ) and (args.uvloop or args.single):
        raise ValueError("Measure each worker change separately")
    if min(args.loops, args.rounds, args.warm, args.cpus) < 1 or len(
        set(args.calls)
    ) != len(args.calls):
        raise ValueError("Expected positive lengths and distinct job counts")
    args.out.mkdir(parents=True, exist_ok=False)
    settings = {
        "schema": 1,
        **sources,
        "streamed_input": True,
        "calls": args.calls,
        "cpus": args.cpus,
        "rounds": args.rounds,
        "loops": args.loops,
        "warm": args.warm,
        "rate": args.rate,
        "uvloop": args.uvloop,
        "single": args.single,
        "tune_wait": args.tune_wait,
        "tune_affinity": args.tune_affinity,
        "exporters": bool(args.exporters),
        "inline": args.inline,
        "shared_sdk": args.shared_sdk,
        "parent_sdk": args.parent_sdk,
        "loop_sdk": args.loop_sdk,
        "trim": args.trim,
        "flush_between": args.flush_between,
        "turn": args.turn,
        "matrix_sha256": hashlib.sha256(args.builtin_matrix.read_bytes()).hexdigest()
        if args.builtin_matrix
        else None,
        "native_sha256": hashlib.sha256(args.native.read_bytes()).hexdigest()
        if args.native
        else None,
        "job_uvloop": args.job_uvloop,
        "deployment": args.deployment,
        "preload": os.environ.get("LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE", "unset"),
        "arms": ARMS,
        "p99_ms": 20,
        "publisher_p99_ms": 20,
    }
    if cycle := order_cycle(settings):
        settings["order_cycle"] = cycle
    (args.out / "plan.json").write_text(json.dumps(settings, indent=2) + "\n")
    for n, i, order in trials(settings):
        rows = {}
        for key in order:
            cmd = [
                sys.executable,
                str(HERE / "jobs.py"),
                *ARMS[key],
                str(n),
                "--cpus",
                str(args.cpus),
                "--loops",
                str(args.loops),
                "--warm",
                str(args.warm),
                "--rate",
                str(args.rate),
                "--data",
                str(args.data),
            ]
            if args.flush_between:
                cmd.append("--flush-between")
            if args.turn != "short":
                cmd += ["--turn", args.turn]
            if args.loop_sdk:
                cmd += ["--trim", args.trim]
            if args.parent_sdk or args.loop_sdk:
                cmd.append("--owner")
            if key in "XN":
                cmd += ["--matrix", str(args.builtin_matrix)]
            if key == "N":
                cmd += ["--native", str(args.native)]
            if key == "M":
                cmd += ["--exporters", str(args.exporters)]
            tuned = args.deployment and key == "X"
            if args.job_uvloop or tuned:
                cmd.append("--job-uvloop")
            env = (
                dict(os.environ, LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE="0")
                if tuned
                else None
            )
            raw = subprocess.check_output(cmd, env=env)
            (args.out / f"{n}-{i}-{key}.json").write_bytes(raw)
            row = rows[key] = json.loads(raw)
            progress(
                n,
                i,
                key,
                round(row["cpu_s"], 3),
                row["peak_pss_kib"],
                row["events_ms"]["p99"],
            )
        (args.out / f"{n}-{i}-comparison.json").write_text(
            json.dumps(
                matched(rows, required=controls(settings), deployment=args.deployment),
                indent=2,
            )
            + "\n"
        )


def parse(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    parser.add_argument(
        "--cpus", type=int, default=8, help="shared CPU budget in both arms"
    )
    parser.add_argument("--data", type=Path, default=Path("/data"))
    parser.add_argument("--summarize", action="store_true")
    parser.add_argument(
        "--native", type=Path, help="path to the Rust shared_worker executable"
    )
    parser.add_argument(
        "--calls", type=int, nargs="+", default=[1, 2, 4, 8, 16, 32, 64]
    )
    parser.add_argument("--uvloop", type=int, nargs="*", default=[])
    parser.add_argument("--single", type=int, nargs="*", default=[])
    parser.add_argument(
        "--deployment",
        action="store_true",
        help="compare stock SDK defaults with the whole VAD-only deployment",
    )
    parser.add_argument(
        "--job-uvloop",
        action="store_true",
        help="use uvloop in every job, including controls",
    )
    parser.add_argument(
        "--turn",
        choices=["short", "long", "handoff"],
        default="short",
        help="repeat short utterances, play one long turn or also retain its final audio",
    )
    parser.add_argument(
        "--flush-between",
        action="store_true",
        help="flush both VAD streams at the same boundaries between 4.16 second periods",
    )
    parser.add_argument(
        "--trim",
        choices=["off", "worker", "both"],
        default="off",
        help="release glibc heap pages in Koetaba parent and jobs, or in both arms",
    )
    tuning = parser.add_mutually_exclusive_group()
    tuning.add_argument(
        "--loop-sdk",
        action="store_true",
        help="serve separate jobs on the AgentServer event loop",
    )
    tuning.add_argument(
        "--parent-sdk",
        action="store_true",
        help="include an AgentServer host on both sides and run shared VAD on its thread",
    )
    tuning.add_argument(
        "--shared-sdk",
        action="store_true",
        help="run bundled Silero in one dedicated forkserver child",
    )
    tuning.add_argument(
        "--inline",
        action="store_true",
        help="compare job-local SDK inference with bundled VAD",
    )
    tuning.add_argument(
        "--builtin-matrix",
        type=Path,
        help="compare bundled VAD with a shared matrix model",
    )
    tuning.add_argument(
        "--tune-affinity", action="store_true", help="reserve two CPUs for the worker"
    )
    tuning.add_argument(
        "--exporters",
        type=Path,
        metavar="FOLDER",
        help="measure Prometheus and OpenTelemetry in the worker, with "
        "examples/observability and its virtual environment",
    )
    tuning.add_argument(
        "--tune-wait", action="store_true", help="compare only 0 and 2 ms batch wait"
    )
    parser.add_argument("--rounds", type=int, default=2)
    parser.add_argument("--rate", type=int, default=16000)
    parser.add_argument("--loops", type=int, default=1)
    parser.add_argument("--warm", type=int, default=8)
    return parser.parse_args(argv)


if __name__ == "__main__":
    run(parse())
