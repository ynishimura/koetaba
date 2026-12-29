"""Exercise the built wheel with only CPython, a shared library and a model."""

import asyncio
import math
import platform
import subprocess
import sys
from importlib import import_module
from importlib.metadata import version
from importlib.util import find_spec
from pathlib import Path
from unittest import TestCase

import koetaba
from koetaba import PoolStats, VadPool, __version__


def check_cli(runtime, model):
    print(platform.python_implementation(), platform.python_version(), platform.machine())
    for package in ("pipecat", "numpy", "onnxruntime"):
        if find_spec(package):
            raise AssertionError(
                f"Unexpected dependency in isolated environment: {package}"
            )
    cli = [sys.executable, "-I", "-m", "koetaba"]
    if __version__ != version("koetaba") or subprocess.check_output(
        [*cli, "--version"], text=True
    ).strip() != f"koetaba {__version__}":
        raise AssertionError("Native, CLI and wheel versions differ")
    for args, hints in (
        ([], ("--model", "--runtime", "koetaba[pipecat]")),
        (["--model", model], ("--runtime", "onnxruntime")),
        (["--runtime", runtime], ("--model",)),
        (["--model", Path(model).parent, "--runtime", runtime], ("--model", "file")),
        (["--runtime", Path(runtime).parent, "--model", model], ("--runtime", "file")),
    ):
        result = subprocess.run(
            [*cli, *args], check=False, capture_output=True, text=True
        )
        if result.returncode != 1 or not all(hint in result.stderr for hint in hints):
            raise AssertionError(f"Expected {hints} for {args}, got {result.stderr}")
    subprocess.run([*cli, "--runtime", runtime, "--model", model], check=True)
    subprocess.run([*cli, "doctor", "--runtime", runtime, "--model", model], check=True)


def check_missing_extra(pool):
    for load in (
        lambda: import_module("koetaba.pipecat"),
        lambda: koetaba.SharedVADAnalyzer,
        pool.analyzer,
    ):
        with TestCase().assertRaisesRegex(ImportError, r"\[pipecat\]"):
            load()


async def check(runtime, model, *expected):
    async with asyncio.timeout(10):
        for reader in (True, False):
            with VadPool(
                runtime_path=runtime, model_path=model, use_reader=reader
            ) as pool:
                check_missing_extra(pool)
                a, b = pool.stream(), pool.stream()
                quiet = bytes(1024)
                loud = b"\xff\x7f" * 512
                first, other = await asyncio.gather(a.score(quiet), b.score(loud))
                second = await a.score(quiet)
                for score, native in zip((first, other, second), expected, strict=True):
                    if not math.isclose(score, float(native), abs_tol=1e-6):
                        raise AssertionError(f"Rust {native} vs wheel {score}")
                new = pool.stream()
                if not 0 <= first <= 1 or not math.isclose(
                    first, await new.score(quiet), abs_tol=1e-6
                ):
                    raise AssertionError("A new stream did not start with fresh state")
                if not math.isclose(second, await new.score(quiet), abs_tol=1e-6):
                    raise AssertionError("A neighboring call changed model state")
                try:
                    await a.score(quiet[:-1])
                except ValueError:
                    pass
                else:
                    raise AssertionError("A partial window reached inference")
                if pool.windows != 5:
                    raise AssertionError("Unexpected window count")
                stats = pool.stats()
                if not isinstance(stats, PoolStats) or stats.succeeded != 5 or stats.inflight:
                    raise AssertionError(f"Unexpected pool counters: {stats}")
                print(f"reader={reader}, first={first}, second={second}")


if __name__ == "__main__":
    check_cli(*sys.argv[1:3])
    asyncio.run(check(*sys.argv[1:]))
