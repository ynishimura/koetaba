"""Upgrade, roll back and upgrade again while calls are running.

Usage: upgrade.py OLD_ENV NEW_ENV, two virtual environments with koetaba[pipecat].

Each process with calls gets orders from this script, so an old and a new
version always hold calls in the middle of their audio at the same moment.
"""

import json
import os
import signal
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[2]
sys.path.append(str(ROOT / "benchmarks/pipecat"))
WINDOW = 1024


# In a process with calls, under one of the two versions.


async def host(kind, path):
    import asyncio

    from compatibility import chunks

    pool = None
    if kind == "stock":
        from pipecat.audio.vad.silero import SileroVADAnalyzer as analyzer
    elif kind == "shared":
        from koetaba.shared import RemotePool

        analyzer = RemotePool(path).analyzer
    else:
        from koetaba import VadPool

        pool = VadPool()
        analyzer = pool.analyzer

    def tell(**values):
        print(json.dumps(values), flush=True)

    async def play(call, packets):
        for packet in packets:
            call["states"].append((await call["vad"].analyze_audio(packet)).value)

    calls = {}
    tell(ready=kind)
    while order := await asyncio.to_thread(sys.stdin.readline):
        verb, *names = order.split()
        if verb == "open":
            for i in names:
                vad = analyzer()
                vad.set_sample_rate(16000)
                packets = list(chunks(int(i)))
                calls[i] = {"vad": vad, "packets": packets, "states": []}
        halves = []
        for i in names:
            packets = calls[i]["packets"]
            middle = len(packets) // 2
            part = packets[:middle] if verb == "open" else packets[middle:]
            halves.append(play(calls[i], part))
        await asyncio.gather(*halves)
        if verb == "open":
            tell(opened=names)
            continue
        ended = {i: calls.pop(i) for i in names}
        for call in ended.values():
            await call["vad"].cleanup()
        tell(
            ended={
                i: {
                    "states": call["states"],
                    "windows": sum(map(len, call["packets"])) // WINDOW,
                }
                for i, call in ended.items()
            }
        )
    if calls:
        raise RuntimeError(f"calls {sorted(calls)} were cut off")
    if pool:
        stats = pool.stats()
        pool.close()
        tell(windows=stats.accepted, succeeded=stats.succeeded)


# In the script that gives the orders.


class Host:
    def __init__(self, env, kind, path=""):
        self.process = subprocess.Popen(
            [env / "bin/python", __file__, "--host", kind, str(path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        self.answer("ready")

    def answer(self, key):
        line = self.process.stdout.readline()
        if not line:
            raise RuntimeError(f"a process with calls ended: {self.process.wait(30)}")
        return json.loads(line)[key]

    def open(self, *calls):
        self.process.stdin.write(f"open {' '.join(calls)}\n")
        self.process.stdin.flush()
        self.answer("opened")

    def end(self, *calls):
        self.process.stdin.write(f"end {' '.join(calls)}\n")
        self.process.stdin.flush()
        return self.answer("ended")

    def stop(self):
        """Close an empty process and return how many windows it scored."""
        rest, _ = self.process.communicate(timeout=30)
        if self.process.returncode:
            raise RuntimeError(
                f"a process with calls failed: {self.process.returncode}"
            )
        return json.loads(rest)["windows"] if rest else None


class Worker:
    """The shared worker of an environment, behind its public command."""

    def __init__(self, env, path):
        self.command, self.path = env / "bin/koetaba", path
        self.process = subprocess.Popen(
            [self.command, "serve", path], stdout=subprocess.PIPE, text=True
        )
        if not self.process.stdout.readline().startswith("Listening on"):
            raise RuntimeError("the worker did not start")
        self.start = self.status()

    def status(self):
        done = subprocess.run(
            [self.command, "status", "--json", self.path],
            capture_output=True, text=True, timeout=30, check=True,
        )  # fmt: skip
        return json.loads(done.stdout)

    def stop(self):
        """End an unused worker and return how many windows it scored."""
        for _ in range(20):  # It notices a closed connection a moment later.
            status = self.status()
            if not status["clients"]:
                break
            time.sleep(0.1)
        if status["clients"] or status["pool"]["inflight"]:
            raise RuntimeError(f"the worker still has work: {status}")
        self.process.send_signal(signal.SIGTERM)
        if self.process.wait(30) or self.path.exists():
            raise RuntimeError("the worker left something behind")
        return status["pool"]["accepted"] - self.start["pool"]["accepted"]


def check(name, ended, expected, windows):
    """Every call decided like stock, and its audio was scored exactly once."""
    for i, call in ended.items():
        if call["states"] != expected[i]["states"]:
            at = next(
                (n for n, pair in enumerate(zip(call["states"], expected[i]["states"]))
                 if pair[0] != pair[1]),
                "the end",
            )  # fmt: skip
            raise RuntimeError(f"{name}: call {i} differs from stock at packet {at}")
    wanted = sum(expected[i]["windows"] for i in ended)
    if windows != wanted:
        raise RuntimeError(f"{name}: {windows} windows scored instead of {wanted}")
    print(f"  {name:28} calls {' '.join(ended)}, {windows} windows")


def drill(old_env, new_env, kind, path, expected):
    """Move new calls to the new version and back. Nobody's call is cut off."""

    def new():
        return Host(new_env, kind, path)

    print(f"{kind} pool")
    worker = Worker(new_env, path) if kind == "shared" else None
    before, after = Host(old_env, "local"), new()
    before.open("0", "1")
    after.open("2", "3")  # Upgraded, while 0 and 1 are still talking.
    ended = before.end("0", "1")
    check("old version drained", ended, expected, before.stop())

    back = Host(old_env, "local")
    back.open("4", "5")  # Rolled back, while 2 and 3 are still talking.
    ended = after.end("2", "3")
    windows = after.stop()
    check("new version drained", ended, expected, worker.stop() if worker else windows)

    worker = Worker(new_env, path) if worker else None
    jobs = new(), new()
    jobs[0].open("6")  # Upgraded again, in two processes.
    jobs[1].open("7")
    ended = back.end("4", "5")
    check("rolled back, then drained", ended, expected, back.stop())
    ended = jobs[0].end("6") | jobs[1].end("7")
    windows = [job.stop() for job in jobs]
    check("upgraded again", ended, expected, worker.stop() if worker else sum(windows))


def main(old_env, new_env):
    calls = [str(i) for i in range(8)]
    stock = Host(new_env, "stock")
    stock.open(*calls)
    expected = stock.end(*calls)
    stock.stop()
    if any(len(set(call["states"])) < 3 for call in list(expected.values())[1:]):
        raise RuntimeError("the audio has no speech")
    for kind in ("local", "shared"):
        with TemporaryDirectory(dir="/tmp") as folder:
            drill(old_env, new_env, kind, Path(folder) / "vad.sock", expected)


if __name__ == "__main__":
    if sys.argv[1] == "--host":
        import asyncio

        asyncio.run(host(sys.argv[2], sys.argv[3]))
    else:
        # A failed drill must not leave its processes behind.
        os.setpgrp()
        try:
            main(*map(Path, sys.argv[1:3]))
        except BaseException:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            with suppress(ProcessLookupError):
                os.killpg(0, signal.SIGTERM)
            raise
