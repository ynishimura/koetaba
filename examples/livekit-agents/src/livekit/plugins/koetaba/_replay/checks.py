"""Pure checks for the paced, four-detector LiveKit replay."""

import hashlib
import math
import platform
from importlib.metadata import distribution, version
from statistics import median

ENVIRONMENT = (
    "model",
    "code",
    "versions",
    "kernel",
    "python",
    "script_sha256",
    "cpus",
    "preload",
    "rate",
    "warm_windows_per_call",
)


def replay_blocks(voice, rate, slot, warm, loops, *, long_turn=False):
    """One fixed 4.16 s buffer for all periods, including in long trials."""
    packet = rate // 50  # 10 ms, PCM16 mono
    if long_turn:
        # Join identical 2.08 s clips, leaving a final 2.08 s of silence.
        # Keep the original number of packets and inference windows.
        size = 208 * packet
        if len(voice) < size:
            raise ValueError("A long turn needs at least 2.08 s of speech")
        clip = voice[:size]
        yield bytes(warm * 16 * packet)
        for _ in range(2 * loops - 1):
            yield clip
        yield bytes(size)
        return
    lead = (slot + 2) * packet
    if len(voice) + lead > 336 * packet:
        raise ValueError("Use a single utterance of at most 2.7 seconds")
    period = (bytes(lead) + voice).ljust(416 * packet, b"\0")
    yield bytes(warm * 16 * packet)
    for _ in range(loops):
        yield period
    if rate == 48000:
        yield bytes(packet)


def identity():
    """The model, code and versions that are installed here."""

    def digest(package, name):
        path = distribution(package).locate_file(name)
        return hashlib.sha256(path.read_bytes()).hexdigest()

    return {
        "model": digest(
            "livekit-plugins-silero", "livekit/plugins/silero/resources/silero_vad.onnx"
        ),
        "code": {
            name: digest(package, name)
            for package, name in (
                ("koetaba", "koetaba/__init__.py"),
                ("koetaba", "koetaba/_pool.py"),
                ("koetaba", "koetaba/_wire.py"),
                ("koetaba", "koetaba/shared.py"),
                ("koetaba-livekit-agents", "livekit/plugins/koetaba/__init__.py"),
                ("koetaba-livekit-agents", "livekit/plugins/koetaba/vad.py"),
                ("koetaba-livekit-agents", "livekit/plugins/koetaba/worker.py"),
            )
        },
        "kernel": platform.release(),
        "python": platform.python_version(),
        "versions": {
            name: version(name)
            for name in (
                "koetaba",
                "koetaba-livekit-agents",
                "livekit",
                "livekit-agents",
                "livekit-plugins-silero",
                "livekit-local-inference",
                "onnxruntime",
            )
        },
    }


def timing(samples):
    ordered = sorted(samples)
    return {
        "n": len(ordered),
        **{
            f"p{pct}": round(ordered[math.ceil(len(ordered) * pct / 100) - 1], 4)
            for pct in (50, 95, 99, 99.9)
        },
        "max": round(ordered[-1], 4),
        "over_20": sum(value > 20 for value in ordered),
    }


def paired_summary(rounds):
    """Single-comparison plans. Keep each concurrency separate."""
    by_calls = {}
    for group in rounds:
        (pair,) = group["comparisons"].values()
        by_calls.setdefault(str(group["calls"]), []).append(pair)
    result = {}
    for calls, pairs in by_calls.items():
        valid = [p for p in pairs if p["eligible"]]
        result[calls] = {
            "pairs": len(pairs),
            "eligible": len(valid),
            "both_lower": sum(
                p["cpu_saved_pct"] > 0 and p["pss_saved_pct"] > 0 for p in valid
            ),
            "median_cpu_saved_pct": median(p["cpu_saved_pct"] for p in valid)
            if valid
            else None,
            "median_pss_saved_pct": median(p["pss_saved_pct"] for p in valid)
            if valid
            else None,
        }
    return result


def compare(a, b, *, same_engine=False, deployment=False):
    """Keep unfavorable deltas even when a pair fails the decision gate."""
    if deployment:
        if (
            (a["arm"], b["arm"], a["policy"]) != ("D", "C", "builtin")
            or (a["preload"], b["preload"]) != ("unset", "0")
            or a["job_uvloop"]
            or not b["job_uvloop"]
        ):
            raise ValueError("Expected stock jobs and a VAD-only deployment")
    elif a.get("job_uvloop") != b.get("job_uvloop"):
        raise ValueError("Different job event loops")
    if a.get("trim", "off") != b.get("trim", "off"):
        raise ValueError("Different heap policies")
    turn = a.get("turn", "short")
    if turn != b.get("turn", "short") or a.get("retained_bytes", 0) != b.get(
        "retained_bytes", 0
    ):
        raise ValueError("Different turn or handoff")
    if (turn == "handoff") != (a.get("retained_bytes", 0) > 0):
        raise ValueError("Unexpected handoff size")
    boundaries = a.get("flush_windows", [])
    if boundaries != b.get("flush_windows", []):
        raise ValueError("Different segment boundaries")
    if boundaries and (
        boundaries != list(range(130, a["windows"] // a["calls"], 130))
        or a.get("trim", "off") != "off"
    ):
        raise ValueError("Incorrect segment workload")
    fields = (*ENVIRONMENT, "calls", "windows", "policy")
    if any(a[key] != b[key] for key in fields if not (deployment and key == "preload")):
        raise ValueError("Unmatched workload")
    for trial in (a, b):
        if (
            len(trial["jobs"]) != trial["calls"]
            or trial["events_ms"]["n"] != trial["windows"]
        ):
            raise ValueError("Incomplete trial")
    mismatch = transitions = durations = 0
    # Older trials did not record event PCM. Require complete evidence for
    # new controls, and never report a match for a legacy pair.
    check_audio = (
        a["policy"] == "builtin"
        and a["rate"] == 16000
        and (
            b.get("arm") in ("E", "F", "G", "H")
            or b.get("native_sha256")
            or any("event_audio" in job for row in (a, b) for job in row["jobs"])
        )
    )
    changed_audio = 0
    max_diff = 0.0
    for left, right in zip(a["jobs"], b["jobs"], strict=True):
        if left["input"] != right["input"]:
            raise ValueError("Different audio")
        for job in (left, right):
            if job.get("flush_windows", []) != boundaries:
                raise ValueError("Incomplete segment replay")
            if (
                not len(job["flags"])
                == len(job["scores"])
                == a["windows"] // a["calls"]
            ):
                raise ValueError("Partial job")
        mismatch += sum(
            x != y for x, y in zip(left["flags"], right["flags"], strict=True)
        )
        transitions += left["transitions"] != right["transitions"]
        durations += left["durations"] != right["durations"]
        if check_audio:
            if not left.get("event_audio") or not right.get("event_audio"):
                raise ValueError("Missing event audio digest")
            changed_audio += left["event_audio"] != right["event_audio"]
        max_diff = max(
            max_diff,
            max(
                abs(x - y) for x, y in zip(left["scores"], right["scores"], strict=True)
            ),
        )
    return {
        # Separate RTC resamplers can change the actual model input.
        "eligible": a["rate"] == 16000
        and not (mismatch or transitions or durations or changed_audio)
        and (b.get("arm") not in ("F", "G", "H") or max_diff == 0)
        and (not same_engine or max_diff <= 1e-6)
        and all(
            t[k]["p99"] <= 20 for t in (a, b) for k in ("events_ms", "publisher_ms")
        ),
        # Adding /proc ticks in a different process order can turn ties
        # into apparent wins. Keep the raw process times in the trial.
        "cpu_saved_pct": 100 * (1 - round(b["cpu_s"], 6) / round(a["cpu_s"], 6)),
        "pss_saved_pct": 100 * (1 - b["peak_pss_kib"] / a["peak_pss_kib"]),
        "flag_errors": mismatch,
        "jobs_with_shifted_events": transitions,
        "jobs_with_duration_changes": durations,
        **({"jobs_with_audio_changes": changed_audio} if check_audio else {}),
        "max_score_delta": max_diff,
    }
