"""Use the demo page like a viewer, in an installed Chrome without a window.

    uv run --no-project --with playwright==1.66.1 python examples/demo/check_page.py

It starts demo.py itself. Set DEMO_PYTHON to a Python that has koetaba[pipecat].
"""

import os
import re
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

DEMO = Path(__file__).with_name("demo.py")
PYTHON = os.environ.get("DEMO_PYTHON", sys.executable)


def cells(page, table):
    """Return the text of each row, also while the table is folded."""
    return page.eval_on_selector_all(
        f"#{table} tr:has(td)",
        "rows => rows.map(row => [...row.cells].map(cell => cell.textContent))",
    )


def fits(page):
    return page.evaluate(
        "document.documentElement.scrollWidth <= document.documentElement.clientWidth"
    )


def status(url, **headers):
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=5) as answer:
            return answer.status
    except urllib.error.HTTPError as refused:
        return refused.code


def check(page, url, shots):
    outside, errors = [], []
    page.on("request", lambda r: r.url.startswith(url) or outside.append(r.url))
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(url)
    page.wait_for_selector("body[data-ready]")
    expect(page.locator("#calls tr")).to_have_count(1 + 8)

    # Speech reaches the page, and several calls share an inference.
    spoken = page.locator("#calls td:nth-child(3)", has_text=re.compile("[1-9]"))
    expect(spoken.first).to_be_attached(timeout=15000)
    page.get_by_role("radio", name="Budget 10 ms").check()
    expect(page.locator("#sharing")).to_contain_text("may wait up to", timeout=15000)

    # More calls join. One call rejoins, and only that one starts again.
    page.locator("input[name=calls][value='4']").focus()
    page.keyboard.press("ArrowRight")
    page.keyboard.press("ArrowRight")
    expect(page.locator("#calls tr")).to_have_count(1 + 16)
    page.wait_for_timeout(6000)
    before = cells(page, "calls")
    page.locator("#call").select_option("2")
    page.locator("#reset").press("Enter")
    expect(page.locator("#calls tr").nth(3).locator("td").nth(3)).to_have_text("1")
    after = cells(page, "calls")
    for index, (old, new) in enumerate(zip(before, after, strict=True)):
        assert new[3] == ("1" if index == 2 else "0"), new
        assert int(new[2]) >= int(old[2]), "speech was forgotten"

    # Both tables and the tiles have numbers. The first row ran before.
    expect(page.locator("#tile-p99 b")).to_have_text(re.compile(r"^[\d.]+ ms$"))
    expect(page.locator("#tried")).to_contain_text("Budget 10 ms (now)")
    page.screenshot(path=shots / "wide.png", full_page=True)

    # A paused page stands still.
    page.get_by_role("button", name="Pause").click()
    expect(page.locator("#pause")).to_have_attribute("aria-pressed", "true")
    page.wait_for_timeout(500)
    still = cells(page, "events")
    page.wait_for_timeout(2500)
    assert cells(page, "events") == still
    page.get_by_role("button", name="Continue").click()

    page.set_viewport_size({"width": 360, "height": 740})
    page.emulate_media(color_scheme="dark", reduced_motion="reduce")
    page.wait_for_timeout(1500)
    assert fits(page), "the page scrolls sideways on a phone"
    page.screenshot(path=shots / "narrow.png", full_page=True)

    # Stock Pipecat hears the same calls and shares nothing.
    page.get_by_role("radio", name="Stock Pipecat").check()
    expect(page.locator("#sharing")).to_contain_text("nothing is shared", timeout=30000)
    expect(page.locator("#tile-fill b")).to_have_text("no data")
    assert not outside, outside
    assert not errors, errors


def main():
    shots = Path(sys.argv[1] if sys.argv[1:] else "target/demo")
    shots.mkdir(parents=True, exist_ok=True)
    demo = subprocess.Popen(
        [PYTHON, str(DEMO), "--port", "0"], stdout=subprocess.PIPE, text=True
    )
    try:
        port = int(re.search(r":(\d+) ", demo.stdout.readline())[1])
        url = f"http://127.0.0.1:{port}/"
        assert status(url) == 200
        assert status(url, Host="example.com") == 403
        assert status(url, Origin="https://example.com") == 403
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome")
            page = browser.new_page(viewport={"width": 1100, "height": 900})
            check(page, url, shots)
            demo.send_signal(signal.SIGTERM)
            assert demo.wait(20) == 0, "the demo did not stop"
            expect(page.locator("#notice")).to_contain_text("No connection")
            browser.close()
        with socket.socket() as probe:
            assert probe.connect_ex(("127.0.0.1", port)), "the port is still open"
    finally:
        demo.kill()
        demo.wait()
    print("OK  the page shows, changes and stops the demo")


if __name__ == "__main__":
    started = time.monotonic()
    main()
    print(f"{time.monotonic() - started:.0f} s")
