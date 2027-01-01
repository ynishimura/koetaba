"""Check a local Koetaba installation using generated audio."""

import argparse
import asyncio
import os
import sys
from importlib.metadata import PackageNotFoundError, distribution
from importlib.util import find_spec
from pathlib import Path

from . import VadPool, __version__, _benchmark


async def check(runtime, model):
    if model is not None and not model.is_file():
        raise ValueError(f"--model needs a Silero ONNX file: {model}")
    # Bare runtime names can resolve through the system's library search path.
    if runtime is not None and runtime.is_dir():
        raise ValueError(f"--runtime needs a shared library file: {runtime}")
    missing_model = model is None and find_spec("pipecat") is None
    missing = []
    if missing_model:
        missing.append("--model SILERO_ONNX")
    if runtime is None and find_spec("onnxruntime") is None:
        missing.append("--runtime ONNX_RUNTIME_LIBRARY")
    if missing:
        package = "koetaba[pipecat]" if missing_model else "onnxruntime"
        raise RuntimeError(f"Supply {' '.join(missing)} or install {package}")
    with VadPool(runtime_path=runtime, model_path=model) as pool:
        scores = await asyncio.gather(
            *(pool.stream().score(bytes(1024)) for _ in range(2))
        )
        if not all(0 <= score <= 1 for score in scores):
            raise RuntimeError("Silero returned an invalid probability")
        print(
            f"OK  {pool.windows} windows on two streams, silence score {scores[0]:.6f}"
        )


def main():
    parser = argparse.ArgumentParser(prog="koetaba", description=__doc__)
    parser.add_argument("--version", action="version", version=f"koetaba {__version__}")
    parser.add_argument(
        "--runtime", type=Path, help="trusted ONNX Runtime shared library"
    )
    parser.add_argument("--model", type=Path, help="trusted Silero ONNX model")
    commands = parser.add_subparsers(dest="command")
    doctor = commands.add_parser(
        "doctor",
        help="explain what is missing or does not fit",
        # Accept the paths on either side of the command.
        argument_default=argparse.SUPPRESS,
    )
    doctor.add_argument("--runtime", type=Path, help="ONNX Runtime to check")
    doctor.add_argument("--model", type=Path, help="Silero model to check")
    doctor.add_argument(
        "--json", action="store_true", default=False, help="print the checks as JSON"
    )
    server = commands.add_parser(
        "serve",
        help="share one worker with other processes on this host",
        argument_default=argparse.SUPPRESS,
    )
    server.add_argument("socket", type=Path, help="path in a directory with mode 0700")
    server.add_argument("--runtime", type=Path, help="ONNX Runtime shared library")
    server.add_argument("--model", type=Path, help="Silero ONNX model")
    server.add_argument(
        "--uvloop",
        action="store_true",
        default=False,
        help="run the shared worker on the optional uvloop event loop",
    )
    server.add_argument(
        "--livekit",
        action="store_true",
        default=False,
        help="use the model installed with livekit-plugins-silero",
    )
    for option, kind, value, text in (
        ("--sample-rate", int, 16000, "rate of the audio, 8000 or 16000"),
        ("--max-batch-size", int, 8, "windows scored together, 1 to 8"),
        ("--max-wait-us", int, 0, "time to wait for more windows"),
        ("--max-clients", int, 64, "calls connected at the same time"),
        ("--idle-timeout", float, 300.0, "seconds before a silent call is dropped"),
        ("--timeout", float, 5.0, "seconds to score a window or to stop"),
    ):
        server.add_argument(
            option, type=kind, default=value, help=f"{text} (default: {value})"
        )
    server.add_argument(
        "--latency-budget-ms",
        type=float,
        default=None,
        help="let the worker choose the wait within this time, up to 32",
    )
    server.add_argument(
        "--backend",
        choices=["onnxruntime", "native"],
        default="onnxruntime",
        help="what computes the scores. native needs no ONNX Runtime and is experimental",
    )
    load = commands.add_parser(
        "status", help="show the load of a worker started with koetaba serve"
    )
    load.add_argument("socket", type=Path, help="path given to koetaba serve")
    load.add_argument("--json", action="store_true", help="print JSON")
    benchmark = commands.add_parser(
        "benchmark", help="compare Koetaba with stock Pipecat on this machine"
    )
    _benchmark.add_arguments(benchmark)
    args = parser.parse_args()
    # Official ONNX Runtime builds send an event before a library can object.
    os.environ.setdefault("ORT_DISABLE_TELEMETRY", "1")
    if args.command == "benchmark":
        return _benchmark.main(args)
    if args.command == "doctor":
        from ._doctor import main as diagnose

        return diagnose(args.runtime, args.model, args.json)
    try:
        if args.command == "status":
            from .shared import status

            return status(args.socket, args.json)
        if args.command == "serve":
            from .shared import main as serve

            if args.livekit:
                if args.model is not None:
                    parser.error("choose either --livekit or --model")
                # Only the worker needs the model. Avoid importing the plugin
                # and loading a second copy of ONNX Runtime in this process.
                try:
                    args.model = distribution("livekit-plugins-silero").locate_file(
                        "livekit/plugins/silero/resources/silero_vad.onnx"
                    )
                except PackageNotFoundError:
                    parser.error("--livekit needs livekit-plugins-silero on the worker")
                if not args.model.is_file():
                    parser.error("the LiveKit Silero wheel lacks silero_vad.onnx")
            return serve(
                args.socket,
                use_uvloop=args.uvloop,
                runtime=args.runtime,
                model=args.model,
                sample_rate=args.sample_rate,
                max_batch_size=args.max_batch_size,
                max_wait_us=args.max_wait_us,
                latency_budget_ms=args.latency_budget_ms,
                backend=args.backend,
                max_clients=args.max_clients,
                idle_timeout=args.idle_timeout,
                timeout=args.timeout,
            )
        asyncio.run(check(args.runtime, args.model))
    except (ImportError, OSError, RuntimeError, ValueError) as exc:
        print(f"Koetaba check failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
