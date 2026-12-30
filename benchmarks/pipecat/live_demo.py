"""Check the calls, numbers and web server of examples/demo without a browser."""

import asyncio
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from koetaba import QueueFull
from koetaba._benchmark import report

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "examples/demo"))
import demo

SPEED = 40
FIRST = [
    (700, 0, "start"),
    (700, 1, "start"),
    (1100, 1, "stop"),
    (2160, 0, "stop"),
    (2460, 3, "start"),
    (3320, 3, "stop"),
    (3540, 2, "start"),
    (4340, 2, "stop"),
]


async def play(calls, mode="ready", seconds=16, during=None, speed=SPEED):
    """Play to the end and return the demo before it stops."""
    show = demo.Demo(calls, mode, speed=speed, seconds=seconds)
    await show.start()
    if during is not None:
        await during(show)
    await asyncio.gather(*show.tasks.values())
    return show


def of(show, *calls):
    return [event for event in sorted(show.events) if event[1] in calls]


class Calls(unittest.IsolatedAsyncioTestCase):
    async def test_every_detector_hears_the_same_events(self):
        for mode in demo.MODES:
            with self.subTest(mode):
                show = await play(4, mode)
                self.assertIsNone(show.failure)
                self.assertEqual(sorted(show.events)[: len(FIRST)], FIRST)
                self.assertEqual(show.snapshot()["wait_us"] is None, mode == "stock")
                self.assertEqual(bool(show.batches), mode != "stock")
                await show.stop()

    async def test_other_calls_keep_their_state(self):
        alone = await play(4)
        expected = of(alone, 0, 1, 3)
        await alone.stop()

        def heard(show):
            return [event for event in show.events if event[1] == 2]

        async def disturb(show):
            await show.clock.until(3000)
            await show.control({"calls": 9})
            # A slow machine falls behind the clock, so wait for the event. It
            # takes 40 more packets until the call stops speaking.
            async with asyncio.timeout(60):
                while (3540, 2, "start") not in show.events:
                    await asyncio.sleep(0)
            await show.control({"reset": 2})
            self.assertEqual([kind for *_, kind in heard(show)], ["start", "stop"])
            await show.clock.until(6000)
            await show.control({"calls": 4})

        show = await play(4, during=disturb)
        self.assertEqual(of(show, 0, 1, 3), expected)
        self.assertEqual([c.resets for c in show.calls.values()], [0, 0, 1, 0])
        # The reset noted the stop, at the time of the clock. The call forgot the
        # phrase that it was in, so it starts again with the next one.
        first, _, following = heard(show)[:3]
        self.assertEqual(first, (3540, 2, "start"))
        self.assertEqual(following[2], "start")
        self.assertGreater(following[0], 6000)
        self.assertEqual(show.pool.stats().active_streams, 4)
        await show.stop()

    async def test_a_pause_stops_the_audio(self):
        show = demo.Demo(4)
        await show.start()
        await asyncio.sleep(0.2)
        await show.control({"pause": True})
        await asyncio.sleep(0.1)  # The last windows finish.
        now, windows = show.clock.now(), show.pool.windows
        await asyncio.sleep(0.3)
        self.assertEqual((show.clock.now(), show.pool.windows), (now, windows))
        await show.control({"pause": False})
        await asyncio.sleep(0.2)
        self.assertGreater(show.pool.windows, windows)
        self.assertLess(show.clock.now(), now + 1000)
        await show.stop()

    async def test_replay_repeats_the_same_events(self):
        show = await play(4)
        before = sorted(show.events)
        await show.control({"replay": True})
        await asyncio.gather(*show.tasks.values())
        self.assertEqual(sorted(show.events), before)
        await show.stop()

    async def test_a_long_run_keeps_a_bounded_history(self):
        sizes = []
        for seconds in (60, 240):
            show = await play(8, seconds=seconds, speed=1000)
            self.assertFalse(show.pool.owners)
            for kept in (show.events, show.batches, show.history, show.tried):
                self.assertLessEqual(len(kept), kept.maxlen)
            sizes.append(len(json.dumps(show.snapshot())))
            await show.stop()
        self.assertLess(max(sizes), 20_000)

    async def test_refused_windows_and_a_stopped_worker_are_shown(self):
        show = demo.Demo(2)
        await show.start()
        with patch.object(demo.Named, "submit", side_effect=QueueFull("full")):
            await asyncio.sleep(0.2)
        self.assertGreater(show.second["dropped"], 0)
        self.assertIsNone(show.snapshot()["failure"])
        show.pool._native.close(5)
        await asyncio.sleep(0.2)
        self.assertTrue(show.snapshot()["failure"])
        await show.control({"replay": True})
        await asyncio.sleep(0.2)
        self.assertIsNone(show.snapshot()["failure"])
        await show.stop()

    async def test_unknown_changes_are_refused(self):
        show = demo.Demo(1)
        await show.start()
        for change in (
            None, [], {}, {"calls": 0}, {"calls": 65}, {"calls": True}, {"calls": "8"},
            {"reset": 1}, {"mode": "wait0us"}, {"pause": 1}, {"replay": False},
            {"calls": 2, "pause": True},
        ):  # fmt: skip
            with self.subTest(change), self.assertRaises(ValueError):
                await show.control(change)
        self.assertEqual(len(show.calls), 1)
        await show.stop()


class Numbers(unittest.IsolatedAsyncioTestCase):
    def test_a_percentile_needs_a_hundred_packets(self):
        bins = [0] * demo.BINS
        bins[10] = 99
        self.assertIsNone(demo.percentile(bins))
        bins[50] = 1
        self.assertEqual(demo.percentile(bins), 1.1)
        bins[50] = 2
        self.assertEqual(demo.percentile(bins), 5.1)
        bins[-1] = 50
        self.assertEqual(demo.percentile(bins), 100.0)

    async def test_a_setting_is_kept_with_its_own_numbers(self):
        show = demo.Demo(2)
        await show.start()
        self.assertIsNone(show.summary()["p99"])
        self.assertIsNone(show.summary()["cores"])
        show.setting |= {"seconds": 5, "cpu": 1.0, "batches": 4, "windows": 10}
        await show.control({"calls": 3})
        show.setting["seconds"] = 4  # Too short to keep.
        await show.control({"calls": 2})
        (row,) = show.tried
        self.assertEqual((row["calls"], row["cores"], row["fill"]), (2, 0.2, 2.5))
        self.assertEqual(show.summary()["seconds"], 0)
        await show.stop()


class Web(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        trial = {"calls": 2, "processes": 1, "frames": 50, "pair": 1, "order": 1}
        modes = ("stock", {}), ("ready", {"error": "the server process stopped"})
        self.recorded = report.document(
            {"Koetaba": "0.1.1"},
            {"description": "generated", "sha256": "0" * 64},
            {
                "smoke": False, "rounds": 1, "seconds": 1, "sample_rate": 16000,
                "policies": {"ready": {}},
            },
            [
                trial | {"mode": mode, "error": "not run"} | more
                for mode, more in modes
            ],
        )  # fmt: skip
        self.demo = demo.Demo(2)
        await self.demo.start()
        self.web = demo.Server(self.demo, self.recorded)
        self.listener = await asyncio.start_server(self.web.handle, "127.0.0.1", 0)
        self.port = self.listener.sockets[0].getsockname()[1]

    async def asyncTearDown(self):
        self.listener.close()
        await self.web.close()
        await self.demo.stop()
        self.assertFalse(self.web.tasks)

    async def ask(self, request, *headers, body="", host=None):
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        head = [f"{request} HTTP/1.1", f"Host: {host or f'127.0.0.1:{self.port}'}"]
        head += [*headers, f"Content-Length: {len(body)}", "", body]
        writer.write("\r\n".join(head).encode())
        answer = (await reader.read()).decode()
        writer.close()
        return answer

    async def test_the_recorded_report_is_the_same_as_the_saved_page(self):
        answer = await self.ask("GET /report")
        page = answer.partition("\r\n\r\n")[2]
        self.assertEqual(page, report.html(self.recorded))
        self.assertIn("the server process stopped", page)
        self.web.recorded = None
        self.assertIn("404", await self.ask("GET /report"))
        self.assertIn("<section hidden>", await self.ask("GET /"))

    async def test_only_the_page_can_change_the_demo(self):
        kind = "Content-Type: application/json"
        post = "POST /control"
        for headers, options in (
            ([kind, "Origin: http://example.com"], {}),
            ([kind], {"host": "example.com"}),
            (["Content-Type: text/plain"], {}),
        ):
            answer = await self.ask(post, *headers, body='{"calls": 3}', **options)
            self.assertNotIn("204", answer.partition("\r\n")[0])
        self.assertEqual(len(self.demo.calls), 2)
        self.assertIn("400", await self.ask(post, kind, body='{"calls": 99}'))
        self.assertIn("400", await self.ask(post, kind, body="{"))
        self.assertIn("204", await self.ask(post, kind, body='{"calls": 3}'))
        self.assertEqual(len(self.demo.calls), 3)

    async def test_a_page_that_leaves_ends_its_updates(self):
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        writer.write(
            f"GET /events HTTP/1.1\r\nHost: localhost:{self.port}\r\n\r\n".encode()
        )
        await reader.readuntil(b"\r\n\r\n")
        line = await reader.readuntil(b"\n\n")
        self.assertEqual(json.loads(line[6:])["mode"], "ready")
        self.assertEqual(len(self.web.tasks), 1)
        writer.transport.abort()
        async with asyncio.timeout(3):
            while self.web.tasks:
                await asyncio.sleep(0.05)


if __name__ == "__main__":
    unittest.main()
