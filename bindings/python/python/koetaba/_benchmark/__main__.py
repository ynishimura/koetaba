"""Run one side of a trial. The parent writes nothing and holds stdin open."""

import asyncio
import json
import os
import sys
import threading


def follow_parent():
    # A parent that is killed cannot stop its children, but its pipe closes.
    # sys.stdin would keep a lock that Python needs at exit.
    os.read(0, 1)
    os._exit(1)


def main(role, config):
    threading.Thread(target=follow_parent, daemon=True).start()
    os.environ.setdefault("LOGURU_LEVEL", "WARNING")
    # Only results go to stdout.
    output, sys.stdout = sys.stdout, sys.stderr

    def send(message):
        print(json.dumps(message), file=output, flush=True)

    if role == "traffic":
        from .traffic import run

        send(asyncio.run(run(**config)))
    else:
        from .server import run

        asyncio.run(run(send, **config))


if __name__ == "__main__":
    main(sys.argv[1], json.loads(sys.argv[2]))
