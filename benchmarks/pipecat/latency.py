"""Post-process timestamps from both ends of the same loopback connection."""

from heapq import nlargest


def client_report(measurements, start, interval):
    calls = len(measurements)
    frames = len(measurements[0][1])
    n = calls * frames
    sends = sorted(lag for lags, _ in measurements for lag in lags)
    replies = sorted(rtt for _, times in measurements for rtt in times)
    per_second = round(1 / interval)
    seconds = []
    for i in range(0, frames, per_second):
        chunk = sorted(t for _, ts in measurements for t in ts[i : i + per_second])
        seconds.append(chunk[(99 * len(chunk) - 1) // 100])
    # Keep call and frame indices so we can join the slowest 1% with the
    # server's timestamps. All this runs after the stop barrier.
    tail = nlargest(
        (n + 99) // 100,
        (
            (rtt, call, i, lags[i])
            for call, (lags, times) in enumerate(measurements)
            for i, rtt in enumerate(times)
        ),
    )
    return {
        "send_lag_p99_ms": round(sends[(99 * n - 1) // 100], 3),
        "round_trip_p99_ms": round(replies[(99 * n - 1) // 100], 3),
        "round_trip_p999_ms": round(replies[(999 * n - 1) // 1000], 3),
        "round_trip_max_ms": round(replies[-1], 3),
        "frames_over_20ms": sum(t > 20 for t in replies),
        "worst_second_p99_ms": round(max(seconds), 3),
        "seconds_over_20ms": sum(p > 20 for p in seconds),
        "tail": [
            (c, i, round((start + c * interval / calls + i * interval) * 1e9), lag, rtt)
            for rtt, c, i, lag in tail
        ],
    }


def tail_breakdown(tail, arrival, finished, pipeline):
    """Mean additive components for the SAME frames, in milliseconds."""
    send = ingress = processing = other = egress = total = busy = 0.0
    for c, i, due, lag, rtt in tail:
        entry = (arrival[c][i] - due) / 1e6
        done = (finished[c][i] - due) / 1e6
        stage = pipeline[c][i] / 1e6
        send += lag
        ingress += entry - lag
        processing += stage
        other += done - entry - stage
        egress += rtt - done
        total += rtt
        if i:
            # Subset of ingress. Each handler must finish the previous
            # response before reading from this connection again.
            busy += max(0, (finished[c][i - 1] - due) / 1e6 - lag)
    return {
        name + "_ms": round(value / len(tail), 3)
        for name, value in {
            "send": send,
            "ingress": ingress,
            "previous_busy": busy,
            "pipeline": processing,
            "other_handler": other,
            "return": egress,
            "total": total,
        }.items()
    }


def merge_servers(client, servers, frames):
    """Combine raw samples in global connection order, never average p99s."""
    from hashlib import sha256

    def flatten(name):
        return [series for s in servers for series in s[name]]

    pipeline = flatten("delays")
    delays = sorted(x for series in pipeline for x in series)
    start = min(s["started_ns"] for s in servers)
    stop = max(s["started_ns"] + s["elapsed_ns"] for s in servers)
    client = client.copy()
    tail = client.pop("tail")
    if "burst_threads" in servers[0]:
        client["burst_threads"] = flatten("burst_threads")
    return {
        **client,
        "calls": len(pipeline),
        "vad": True,
        "frames_per_call": frames,
        "cpu_ns": sum(s["cpu_ns"] for s in servers),
        "elapsed_ns": stop - start,
        "windows": sum(s["windows"] for s in servers),
        "batches": sum(s["batches"] for s in servers),
        "delivery": servers[0]["delivery"],
        "states_sha256": sha256(b"".join(s["states"] for s in servers)).hexdigest(),
        "pipeline_p99_ms": round(delays[(99 * len(delays) - 1) // 100] / 1e6, 3),
        "slowest_1pct": tail_breakdown(
            tail, flatten("arrival"), flatten("finished"), pipeline
        ),
    }
