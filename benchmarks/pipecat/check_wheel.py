"""Install one local wheel on each requested Python and compare to Rust."""

import argparse
from pathlib import Path

from quality import BENCH, check_base_install


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheel", type=Path)
    parser.add_argument("pythons", nargs="+", help="installed Python versions or paths")
    args = parser.parse_args()
    if not args.wheel.is_file() or args.wheel.suffix != ".whl":
        parser.error("Expected one local wheel")
    if not (BENCH / ".venv").is_dir():
        parser.error("Run ./scripts/build-python from the repository root first")
    failed = False
    for python in args.pythons:
        try:
            _, _, output = check_base_install(args.wheel.resolve(), python)
        except (OSError, RuntimeError, ValueError) as exc:
            print(f"FAIL {python} {exc}")
            failed = True
        else:
            print(f"PASS {python}\n{output.rstrip()}")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
