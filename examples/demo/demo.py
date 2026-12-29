"""Watch several calls share one worker, in a page on this computer.

    python examples/demo/demo.py

Every call plays the same generated speech at its own offset. Nothing is
recorded, no audio leaves the process, and the page loads no other site.
"""

import argparse
import asyncio
import contextlib
import json
import signal
import sys
import time
from array import array
from collections import deque
from pathlib import Path

from koetaba import QueueFull, VadPool
from koetaba._benchmark import policy, report
from koetaba._benchmark.audio import little_endian, speech
from koetaba._benchmark.server import peak_rss
from pipecat.audio.vad.vad_analyzer import VADState

PAGE = Path(__file__).with_name("index.html")
RATE = 8000
PACKET_MS = 20
PACKET = RATE * PACKET_MS // 1000 * 2
MAX_CALLS = 64
MODES = "ready", "wait1000us", "wait3000us", "budget10ms", "stock"
SPEECH_SECONDS = 10  # shown in the timeline
BATCH_MS = 500  # shown in the batch view
HISTORY = 60  # seconds
BIN_MS = 0.1
BINS = 1000  # The last one also holds everything slower.


def script():
    """Return the packets that every call repeats: speech, then a pause."""
    voice = little_endian(speech())
    voice += bytes(-len(voice) % PACKET)
    audio = voice + bytes(PACKET * 170) + voice[: PACKET * 48] + bytes(PACKET * 90)
    return [audio[i : i + PACKET] for i in range(0, len(audio), PACKET)]


def offset(index):
    """Spread the calls over the script and over the time between packets."""
    return index * 53, index * 0.618 % 1 * PACKET_MS


def percentile(bins, share=0.99):
    """Return milliseconds, or None before there are 100 packets."""
    total = sum(bins)
    if total < 100:
        return None
    left = total * (1 - share)
    for i in range(BINS - 1, -1, -1):
        left -= bins[i]
        if left < 0:
            return round((i + 1) * BIN_MS, 1)
    return None


class Clock:
    """Audio time in milliseconds. It stands still during a pause."""

    def __init__(self, speed=1.0):
        self.speed = speed
        self.base = 0.0
        self.since = time.monotonic()
        self.running = asyncio.Event()
        self.running.set()

    def now(self):
        if not self.running.is_set():
            return self.base
        return self.base + (time.monotonic() - self.since) * 1000 * self.speed

    def pause(self, paused):
        self.base, self.since = self.now(), time.monotonic()
        self.running.clear() if paused else self.running.set()

    async def until(self, at):
        await self.running.wait()
        while (left := at - self.now()) > 0:
            await asyncio.sleep(left / 1000 / self.speed)
            await self.running.wait()


class Named:
    """A native stream that notes which call each window came from."""

    def __init__(self, pool, call):
        self.pool, self.call = pool, call
        self.native = pool._native.open()

    def submit(self, token, pcm):
        self.native.submit(token, pcm)
        self.pool.owners[token] = self.call


class ObservedPool(VadPool):
    """Report the calls in each inference. This uses private parts of VadPool."""

    def __init__(self, finished, **options):
        super().__init__(**options)
        self.owners = {}
        self.finished = finished
        self.opening = None

    def _open(self):
        return Named(self, self.opening)

    def _reset(self, stream):
        self._resets += 1
        return Named(self, stream.call)

    def _complete(self, tokens, scores, error):
        super()._complete(tokens, scores, error)
        self.finished([self.owners.pop(token) for token in tokens])

    def analyzer_for(self, call):
        self.opening = call
        return self.analyzer()


class Call:
    def __init__(self, index, analyzer, joined):
        self.index = index
        self.analyzer = analyzer
        self.joined = joined
        self.state = VADState.QUIET
        self.starts = self.resets = 0
        self.speech = deque(maxlen=16)  # [start, end or None] in audio time


class Demo:
    """The calls, their pool and bounded measurements. It knows no web server."""

    def __init__(self, calls=8, mode="ready", *, speed=1.0, seconds=None):
        self.packets = script()
        self.speed, self.end = speed, seconds and seconds * 1000
        self.wanted, self.mode = calls, mode
        self.tried = deque(maxlen=12)
        self.pool = None
        self.tasks = {}

    async def start(self):
        """Play from the beginning, with a new pool and new calls."""
        self.pool = None
        if self.mode != "stock":
            self.pool = ObservedPool(self.batch, sample_rate=RATE, **policy(self.mode))
        self.clock = Clock(self.speed)
        self.calls, self.tasks = {}, {}
        self.events = deque(maxlen=200)
        self.batches = deque(maxlen=2000)
        self.history = deque(maxlen=HISTORY)
        self.recent = deque(maxlen=5)
        self.failure = None
        self.begin_setting()
        await self.resize(self.wanted)
        self.sampler = asyncio.create_task(self.sample())

    async def stop(self):
        self.keep_setting()
        tasks = [self.sampler, *self.tasks.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for call in self.calls.values():
            await call.analyzer.cleanup()
        if self.pool is not None:
            with contextlib.suppress(RuntimeError):  # The worker has crashed.
                self.pool.close()

    def analyzer(self, index):
        if self.pool is not None:
            return self.pool.analyzer_for(index)
        from pipecat.audio.vad.silero import SileroVADAnalyzer

        analyzer = SileroVADAnalyzer(sample_rate=RATE)
        analyzer.set_sample_rate(RATE)
        return analyzer

    async def resize(self, count):
        """Add or hang up the last calls. The others do not notice."""
        self.wanted = count
        for index in [i for i in self.calls if i >= count]:
            task, call = self.tasks.pop(index), self.calls.pop(index)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await call.analyzer.cleanup()
        # Join at a whole packet so that the audio time of an event is exact.
        packet = int(self.clock.now() // PACKET_MS) + 1 if self.calls else 0
        for index in range(count):
            if index not in self.calls:
                call = Call(index, self.analyzer(index), packet * PACKET_MS)
                self.calls[index] = call
                self.tasks[index] = asyncio.create_task(self.play(call, packet))

    async def reset(self, index):
        """Hang up one call and let it join again without any history."""
        call = self.calls[index]
        old, call.analyzer = call.analyzer, self.analyzer(index)
        call.resets += 1
        if call.state in (VADState.SPEAKING, VADState.STOPPING):
            self.note(call, "stop", self.clock.now() // PACKET_MS * PACKET_MS)
        call.state = VADState.QUIET
        await old.cleanup()

    async def play(self, call, packet):
        shift, phase = offset(call.index)
        try:
            while self.end is None or packet * PACKET_MS < self.end:
                at = packet * PACKET_MS
                await self.clock.until(at + phase)
                pcm = self.packets[(packet + shift) % len(self.packets)]
                analyzer = call.analyzer
                try:
                    state = await analyzer.analyze_audio(pcm)
                except QueueFull:
                    self.second["dropped"] += 1
                else:
                    if analyzer is call.analyzer:
                        self.change(call, state, at)
                    self.measure(self.clock.now() - at - phase)
                packet += 1
        except Exception as failed:  # noqa: BLE001 - the page shows it
            self.failure = str(failed) or type(failed).__name__

    def change(self, call, state, at):
        was, call.state = call.state, state
        speaking = VADState.SPEAKING, VADState.STOPPING
        if state == VADState.SPEAKING and was not in speaking:
            self.note(call, "start", at)
        elif state == VADState.QUIET and was in speaking:
            self.note(call, "stop", at)

    def note(self, call, kind, at):
        if kind == "start":
            call.starts += 1
            call.speech.append([at, None])
        elif call.speech:
            call.speech[-1][1] = at
        self.events.append((round(at), call.index, kind))

    def batch(self, calls):
        self.batches.append((round(self.clock.now(), 1), calls))
        self.second["batches"] += 1
        self.second["windows"] += len(calls)

    def measure(self, delay):
        delay /= self.speed
        self.second["bins"][min(BINS - 1, int(max(0, delay) / BIN_MS))] += 1
        self.second["late"] += delay > PACKET_MS

    def begin_setting(self):
        """Count from here, because the load or the mode has changed."""
        self.begin_second()
        self.recent.clear()
        self.setting = {
            "mode": self.mode, "calls": self.wanted, "seconds": 0, "cpu": 0.0,
            "batches": 0, "windows": 0, "late": 0, "dropped": 0,
            "bins": array("Q", bytes(8 * BINS)),
        }  # fmt: skip

    def begin_second(self):
        self.second = {
            "batches": 0, "windows": 0, "late": 0, "dropped": 0, "queued": 0,
            "bins": array("Q", bytes(8 * BINS)),
        }  # fmt: skip
        self.at = time.monotonic(), time.process_time()

    def keep_setting(self):
        """Keep the last result of each combination that ran long enough."""
        if (row := self.summary())["seconds"] >= 5:
            same = [r for r in self.tried if (r["mode"], r["calls"]) == self.key(row)]
            for old in same:
                self.tried.remove(old)
            self.tried.append(row)

    @staticmethod
    def key(row):
        return row["mode"], row["calls"]

    def summary(self):
        found = self.setting
        seconds = found["seconds"]
        return {
            "mode": found["mode"],
            "calls": found["calls"],
            "seconds": seconds,
            "cores": round(found["cpu"] / seconds, 3) if seconds else None,
            "fill": round(found["windows"] / found["batches"], 2)
            if found["batches"]
            else None,
            "p99": percentile(found["bins"]),
            "late": found["late"],
            "dropped": found["dropped"],
        }

    async def sample(self):
        """Close one second after another. Pauses do not count."""
        first = True
        while True:
            for _ in range(10):
                await self.clock.running.wait()
                await asyncio.sleep(0.1)
                if self.pool is not None:
                    queued = self.pool.stats().queued
                    self.second["queued"] = max(self.second["queued"], queued)
            if self.pool is not None and not self.pool.stats().running:
                self.failure = self.failure or "the inference worker stopped"
            wall, cpu = self.at
            second, elapsed = self.second, time.monotonic() - wall
            cores = (time.process_time() - cpu) / elapsed
            self.begin_second()
            if first:  # Loading the model is not part of the load.
                first = False
                continue
            self.recent.append(second["bins"])
            bins = [sum(values) for values in zip(*self.recent, strict=True)]
            batches = second["batches"]
            self.history.append(
                {
                    "p99": percentile(bins),
                    "cores": round(cores, 3),
                    "fill": round(second["windows"] / batches, 2) if batches else None,
                    "queued": second["queued"] if self.pool else None,
                    "late": second["late"],
                    "dropped": second["dropped"],
                }
            )
            total = self.setting
            total["seconds"] += 1
            total["cpu"] += cores
            for key in ("batches", "windows", "late", "dropped"):
                total[key] += second[key]
            for i, count in enumerate(second["bins"]):
                if count:
                    total["bins"][i] += count

    async def control(self, request):
        """Apply one change from the page."""
        if not isinstance(request, dict) or len(request) != 1:
            raise ValueError("expected one change")
        ((name, value),) = request.items()
        number = isinstance(value, int) and not isinstance(value, bool)
        if name == "pause" and isinstance(value, bool):
            self.clock.pause(value)
            self.at = time.monotonic(), time.process_time()
        elif name == "calls" and number and 1 <= value <= MAX_CALLS:
            self.keep_setting()
            await self.resize(value)
            self.begin_setting()
        elif name == "reset" and value in self.calls and number:
            await self.reset(value)
        elif name == "mode" and value in MODES:
            await self.stop()
            self.mode = value
            await self.start()
        elif name == "replay" and value is True:
            await self.stop()
            await self.start()
        else:
            raise ValueError("unknown change")

    def snapshot(self):
        """Everything the page shows. Its size does not grow with time."""
        now = self.clock.now()
        since = now - SPEECH_SECONDS * 1000
        stats = self.pool.stats() if self.pool else None
        rss = peak_rss()
        return {
            "now": round(now),
            "paused": not self.clock.running.is_set(),
            "failure": self.failure,
            "mode": self.mode,
            "wanted": self.wanted,
            "wait_us": stats and stats.batch_wait_us,
            "rss_mib": rss and round(rss / 2**20),
            "history": list(self.history),
            "tried": [*self.tried, self.summary()],
            "calls": [
                {
                    "state": call.state.name.lower(),
                    "starts": call.starts,
                    "resets": call.resets,
                    "joined": call.joined,
                    "speech": [s for s in call.speech if s[1] is None or s[1] > since],
                }
                for call in self.calls.values()
            ],
            "events": list(self.events)[-12:],
            "batches": [b for b in self.batches if b[0] > now - BATCH_MS],
        }


class Server:
    """A small HTTP server for this page. It listens on this computer only."""

    HEADERS = (
        "Cache-Control: no-store\r\nX-Content-Type-Options: nosniff\r\n"
        "Referrer-Policy: no-referrer\r\nConnection: close\r\n"
        "Content-Security-Policy: default-src 'none'; connect-src 'self'; "
        "script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'\r\n"
    )

    def __init__(self, demo, recorded=None, updates=4):
        self.demo, self.recorded = demo, recorded
        self.interval = 1 / updates
        self.busy = asyncio.Lock()
        self.tasks = set()

    async def handle(self, reader, writer):
        task = asyncio.current_task()
        self.tasks.add(task)
        try:
            async with asyncio.timeout(5):
                head = await reader.readuntil(b"\r\n\r\n")
                request, *lines = head.decode("latin-1").split("\r\n")
                headers = {
                    key.strip().lower(): value.strip()
                    for key, _, value in (line.partition(":") for line in lines)
                }
                size = int(headers.get("content-length", 0))
                body = await reader.readexactly(size) if 0 < size <= 1000 else b""
            method, path, _ = request.split(" ")
            await self.answer(writer, method, path, headers, body)
        except (ValueError, OSError, EOFError, TimeoutError, asyncio.LimitOverrunError):
            pass  # The page went away, or this was no request from it.
        finally:
            self.tasks.discard(task)
            writer.close()

    async def answer(self, writer, method, path, headers, body):
        host = headers.get("host", "")
        # Another site must not reach this server through a name of its own.
        local = host.rsplit(":", 1)[0] in ("127.0.0.1", "localhost")
        if not local or headers.get("origin", f"http://{host}") != f"http://{host}":
            await self.send(writer, "403 Forbidden", "text/plain", "Not from here")
        elif (method, path) == ("GET", "/"):
            page = PAGE.read_text(encoding="utf-8")
            page = page.replace("RECORDED", "" if self.recorded else "hidden")
            await self.send(writer, "200 OK", "text/html", page)
        elif (method, path) == ("GET", "/report") and self.recorded:
            await self.send(writer, "200 OK", "text/html", report.html(self.recorded))
        elif (method, path) == ("GET", "/events"):
            await self.stream(writer)
        elif (method, path) == ("POST", "/control"):
            if headers.get("content-type") != "application/json":
                raise ValueError("expected JSON")
            try:
                async with self.busy:
                    await self.demo.control(json.loads(body))
            except ValueError as wrong:
                await self.send(writer, "400 Bad Request", "text/plain", str(wrong))
            else:
                await self.send(writer, "204 No Content", "text/plain", "")
        else:
            await self.send(writer, "404 Not Found", "text/plain", "No such page")

    async def send(self, writer, status, kind, text):
        data = text.encode()
        writer.write(
            f"HTTP/1.1 {status}\r\nContent-Type: {kind}; charset=utf-8\r\n"
            f"Content-Length: {len(data)}\r\n{self.HEADERS}\r\n".encode()
            + data
        )
        await writer.drain()

    async def stream(self, writer):
        writer.write(
            f"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n{self.HEADERS}\r\n".encode()
        )
        while True:
            if not self.busy.locked():
                data = json.dumps(self.demo.snapshot(), separators=(",", ":"))
                writer.write(f"data: {data}\n\n".encode())
            # A page that reads slowly gets fewer updates, not a longer queue.
            await writer.drain()
            await asyncio.sleep(self.interval)

    async def close(self):
        for task in list(self.tasks):
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)


async def run(args):
    recorded = args.report and report.read(args.report)
    stopping = asyncio.Event()
    for name in (signal.SIGINT, signal.SIGTERM):
        try:
            asyncio.get_running_loop().add_signal_handler(name, stopping.set)
        except NotImplementedError:  # Windows
            signal.signal(name, lambda *_: stopping.set())
    demo = Demo(args.calls, args.mode)
    await demo.start()
    page = Server(demo, recorded)
    listener = await asyncio.start_server(page.handle, "127.0.0.1", args.port)
    port = listener.sockets[0].getsockname()[1]
    print(f"Open http://127.0.0.1:{port}  Press Ctrl+C to stop.", flush=True)
    try:
        while not stopping.is_set():  # Windows wakes up for a signal this way.
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stopping.wait(), 0.5)
    finally:
        listener.close()
        await page.close()
        await demo.stop()
    print("Stopped", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=8321, help="0 picks a free one")
    parser.add_argument("--calls", type=int, default=8, choices=range(1, MAX_CALLS + 1),
                        metavar=f"1-{MAX_CALLS}")  # fmt: skip
    parser.add_argument("--mode", default="ready", choices=MODES)
    parser.add_argument(
        "--report", type=Path, help="also show a file from koetaba benchmark --json"
    )
    args = parser.parse_args()
    try:
        asyncio.run(run(args))
    except (OSError, ValueError, RuntimeError) as failed:
        sys.exit(f"{type(failed).__name__}: {failed}")


if __name__ == "__main__":
    main()
