"""Run the release Rust burst example on Linux. No Python audio processing."""

import argparse
import json
import os
import resource
import subprocess
import time
from pathlib import Path

DRIVER = 8
SERVERS = set(range(8))


def check_affinity(child):
    pid = child.pid
    # Inspect the driver and inference threads once, after taskset has moved
    # the driver. A queue overflow may stop a replay before we can sample it.
    root = Path(f"/proc/{pid}/task")
    try:
        while child.poll() is None:
            if os.sched_getaffinity(pid) == {DRIVER}:
                for thread in root.iterdir():
                    if (thread / "comm").read_text().strip() == "koetaba-vad":
                        if os.sched_getaffinity(int(thread.name)) != SERVERS:
                            raise RuntimeError("Unexpected VAD worker affinity")
                        return True
            time.sleep(0.01)
    except (FileNotFoundError, ProcessLookupError):
        pass
    return False


def child_cpu():
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    return usage.ru_utime + usage.ru_stime


def trial(calls, ticks, limit):
    cpu = child_cpu()
    with subprocess.Popen(
        [
            "taskset",
            "-c",
            "0-7",
            "target/release/examples/core_replay",
            str(calls),
            str(ticks),
            str(limit),
        ],
        env={**os.environ, "KOETABA_DRIVER_CPU": str(DRIVER)},
        stdout=subprocess.PIPE,
        text=True,
    ) as child:
        verified = check_affinity(child)
        output, _ = child.communicate()
    result = json.loads(output)
    result.update(
        cpu_s=round(child_cpu() - cpu, 6),
        affinity_verified=verified,
        worker_cpus=sorted(SERVERS),
        driver_cpu=DRIVER,
    )
    if child.returncode:
        if not (
            result.get("reason") == "queue_full"
            and result["completed"]
            == result["accepted"]
            < result["expected"]
            == calls * ticks
        ):
            raise RuntimeError(result)
    elif (
        not verified
        or result["completed"] != calls * ticks
        or result["accepted"] != calls * ticks
        or result["status"] != "complete"
    ):
        raise ValueError("Missing work or CPU assignment evidence")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ticks", type=int, default=600)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    incomplete = False
    with args.out.open("x") as out:
        for repeat, limits in enumerate(((1, 8), (8, 1)), start=1):
            for calls in (32, 64, 128, 256):
                for limit in limits:
                    row = trial(calls, args.ticks, limit)
                    incomplete |= row["status"] != "complete"
                    print(json.dumps(dict(repeat=repeat, **row)), file=out, flush=True)
    return int(incomplete)


if __name__ == "__main__":
    raise SystemExit(main())
