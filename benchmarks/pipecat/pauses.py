"""Print when the machine ran this process late, one JSON line per pause.

campaign.py starts one per CPU next to a replay. It shares no code, memory or
socket with Koetaba, so a pause that all of them saw came from the machine.
"""

import json
import time

STEP = 0.02
PAUSE = 0.01


def main():
    while True:
        begun = time.monotonic()
        time.sleep(STEP)
        late = time.monotonic() - begun - STEP
        if late > PAUSE:
            row = {"ended": round(time.time(), 3), "late_ms": round(late * 1000, 1)}
            print(json.dumps(row), flush=True)


if __name__ == "__main__":
    main()
