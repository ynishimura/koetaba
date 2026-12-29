"""Replace calls against a server that is slow, silent or gone.

The replay's client must charge every delay to the new call's first reply, on
the deadline that the old call left behind. The server here answers by script,
so that each delay has one known cause.
"""

import asyncio
import json
import logging
import time
import unittest
from argparse import Namespace

from capacity import FPS, client, segments
from websockets.asyncio.server import serve

logging.getLogger("websockets.server").setLevel(logging.CRITICAL)
DELAY = 0.12
DELAY_US = 120_000
PERIOD_US = 1_000_000 // FPS


class Pipe:
    """The parent's end of a client process."""

    def __init__(self):
        self.sent = []

    def send(self, value):
        self.sent.append(value)

    def recv(self):
        self.epoch = time.monotonic_ns() + 50_000_000
        return self.epoch


class Reconnect(unittest.IsolatedAsyncioTestCase):
    calls, seconds, turnover = 3, 3, 1

    async def replay(self, ready=None, answer=None, during=None):
        """Return first replies by session, the reconnect times and all replies."""
        self.frames = {}

        async def handler(ws):
            session = int(ws.request.path[1:])
            seen = self.frames.setdefault(session, [])
            if ready and session >= self.calls:
                await ready(ws, session)
            await ws.send("ready")
            async for message in ws:
                seen.append(json.loads(message)["streamSid"])
                if answer:
                    await answer(session, len(seen))
                await ws.send('{"media": {"payload": "AA=="}}')

        args = Namespace(
            calls=self.calls, clients=1, seconds=self.seconds, turnover=self.turnover
        )
        frames = self.seconds * FPS
        sends, replies = ([0] * (self.calls * frames) for _ in range(2))
        pipe = Pipe()
        async with serve(handler, "127.0.0.1", 0, compression=None) as server:
            port = server.sockets[0].getsockname()[1]
            replaying = asyncio.ensure_future(
                client(pipe, args, [port], 0, sends, replies)
            )
            if during:
                await during(pipe)
            await replaying
        self.assertEqual(pipe.sent[0], "ready")
        self.assertTrue(all(replies), "a frame has no reply")
        first = {}
        for slot in range(self.calls):
            spans = segments(slot, self.seconds, self.turnover)
            for generation, (start, end) in enumerate(spans):
                session = slot + generation * self.calls
                # No frame of the old call may reach the new one.
                got = self.frames[session][-(end - start) :]
                self.assertEqual(got, [str(session)] * (end - start))
                if generation:
                    at = slot * frames + start
                    first[session] = (sends[at], replies[at])
        times = {session: rest for session, *rest in pipe.sent[1]}
        self.assertEqual(times.keys(), first.keys())
        return first, times, replies

    async def test_calls_that_change_together_or_in_turn(self):
        for turnover, replaced in ((1, 6), (2, 3)):
            self.turnover = turnover
            with self.subTest(turnover=turnover):
                first, times, _ = await self.replay()
                self.assertEqual(len(first), replaced)
                for closed, connected, ready in times.values():
                    self.assertLessEqual(closed, connected)
                    self.assertLessEqual(connected, ready)

    async def test_a_slow_setup_is_charged_to_the_first_reply(self):
        async def ready(ws, session):
            if session == 4:
                await asyncio.sleep(DELAY)

        first, times, replies = await self.replay(ready)
        # The call could start at most one frame before its deadline.
        self.assertGreater(times[4][2], DELAY_US - PERIOD_US)
        self.assertGreaterEqual(first[4][0], times[4][2])
        self.assertGreaterEqual(first[4][1], first[4][0])
        # It catches up, and the overdue frames are late as well.
        start = 1 * self.seconds * FPS + FPS
        self.assertGreater(replies[start + 1], DELAY_US - 2 * PERIOD_US)
        self.assertLess(replies[start + FPS - 1], DELAY_US - PERIOD_US)

    async def test_a_late_answer_to_the_old_call_delays_the_new_one(self):
        async def answer(session, count):
            if session == 3 and count == FPS:
                await asyncio.sleep(DELAY)

        first, times, _ = await self.replay(answer=answer)
        self.assertGreater(times[6][0], DELAY_US - PERIOD_US)  # Closed late.
        self.assertGreater(first[6][1], DELAY_US - PERIOD_US)

    async def test_a_late_sender_is_charged_to_the_first_reply(self):
        async def during(pipe):
            while not hasattr(pipe, "epoch"):
                await asyncio.sleep(0.001)
            # Hold up the event loop across the first replacement.
            due = pipe.epoch / 1e9 + 1 - time.monotonic()
            await asyncio.sleep(due - 0.02)
            time.sleep(DELAY)  # noqa: ASYNC251

        first, _, _ = await self.replay(during=during)
        for session in (3, 4, 5):
            sent, replied = first[session]
            self.assertGreater(sent, DELAY_US - 3 * PERIOD_US)
            self.assertGreaterEqual(replied, sent)

    async def test_a_call_lost_before_it_starts_fails_the_replay(self):
        async def ready(ws, session):
            if session == 5:
                await ws.close()

        with self.assertRaises(Exception) as lost:
            await self.replay(ready)
        self.assertIn("ConnectionClosed", type(lost.exception).__name__)


if __name__ == "__main__":
    unittest.main()
