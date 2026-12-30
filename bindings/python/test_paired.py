"""Exercise paired SDK requests against a small independent wire peer."""

import asyncio
import struct
import tempfile
import unittest
from pathlib import Path

from koetaba import StreamClosed
from koetaba.shared import IncompatibleWorker, RemotePool

FIRST = b"a" * 1024
SECOND = bytearray(b"b" * 1024)
REPLY = struct.Struct("!IBf")


class PairedClient(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory(dir="/tmp"))
        self.path = Path(folder) / "worker.sock"
        self.stream = RemotePool(self.path, paired=True).stream()
        self.addAsyncCleanup(self.stream.aclose)

    async def connect(self, version=2):
        incoming = asyncio.get_running_loop().create_future()
        server = await asyncio.start_unix_server(
            lambda r, w: incoming.set_result((r, w)), path=self.path
        )
        await self.enterAsyncContext(server)
        task = asyncio.create_task(self.stream.score_pair(FIRST, SECOND))
        reader, writer = await asyncio.wait_for(incoming, 2)
        self.addAsyncCleanup(writer.wait_closed)
        self.addCleanup(writer.close)
        self.assertEqual(
            await reader.readexactly(16),
            struct.pack("!8sHIH", b"KOETABA", 2, 16000, 512),
        )
        writer.write(struct.pack("!8sHB", b"KOETABA", version, 0))
        return reader, writer, task

    async def first_reply(self, writer, sequence):
        # Wait for the partial read before cancelling or sending the rest.
        # Closing a socket with unread data can reset the peer on Linux.
        first = REPLY.pack(sequence, 0, 0.25)
        writer.write(first)
        async with asyncio.timeout(2):
            while self.stream._partial != first:
                await asyncio.sleep(0)

    async def test_fragmented_pair_then_single(self):
        self.stream._sequence = 0xFFFFFFFF
        reader, writer, task = await self.connect()
        self.assertEqual(
            await reader.readexactly(2055),
            struct.pack("!IBH", 0xFFFFFFFF, 1, 2048) + FIRST + SECOND,
        )
        await self.first_reply(writer, 0xFFFFFFFF)
        self.assertFalse(task.done())
        writer.write(REPLY.pack(0, 0, 0.75))
        self.assertEqual(await task, (0.25, 0.75))
        single = asyncio.create_task(self.stream.score(FIRST))
        self.assertEqual(
            await reader.readexactly(1031), struct.pack("!IBH", 1, 0, 1024) + FIRST
        )
        writer.write(REPLY.pack(1, 0, 0.5))
        self.assertEqual(await single, 0.5)

    async def test_missing_second_reply_closes_stream(self):
        reader, writer, task = await self.connect()
        await reader.readexactly(2055)
        writer.write(REPLY.pack(0, 0, 0.25))
        writer.close()
        with self.assertRaises(StreamClosed):
            await task
        with self.assertRaises(StreamClosed):
            await self.stream.score(FIRST)

    async def test_extra_bytes_after_fragment_reject_entire_pair(self):
        reader, writer, task = await self.connect()
        await reader.readexactly(2055)
        await self.first_reply(writer, 0)
        writer.write(REPLY.pack(1, 0, 0.75) + b"x")
        with self.assertRaises(StreamClosed):
            await task
        self.assertEqual(self.stream._sequence, 0)
        with self.assertRaises(StreamClosed):
            await self.stream.score(FIRST)

    async def test_wrong_second_sequence_closes_stream(self):
        reader, writer, task = await self.connect()
        await reader.readexactly(2055)
        writer.write(REPLY.pack(0, 0, 0.25) + REPLY.pack(2, 0, 0.75))
        with self.assertRaises(StreamClosed):
            await task
        self.assertEqual(self.stream._sequence, 0)
        self.assertEqual(await reader.read(), b"")

    async def test_waiting_cancellation_and_reset_leave_pair_in_order(self):
        reader, writer, pair = await self.connect()
        await reader.readexactly(2055)
        await self.first_reply(writer, 0)
        waiting = asyncio.create_task(self.stream.score(FIRST))
        reset = asyncio.create_task(self.stream.reset())
        await asyncio.sleep(0)
        waiting.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiting
        self.assertFalse(reset.done())
        writer.write(REPLY.pack(1, 0, 0.75))
        self.assertEqual(await pair, (0.25, 0.75))
        await reset
        single = asyncio.create_task(self.stream.score(FIRST))
        self.assertEqual(
            await reader.readexactly(1031), struct.pack("!IBH", 2, 1, 1024) + FIRST
        )
        writer.write(REPLY.pack(2, 0, 0.5))
        self.assertEqual(await single, 0.5)

    async def test_cancelled_pair_cannot_leak_into_next_window(self):
        reader, writer, task = await self.connect()
        await reader.readexactly(2055)
        await self.first_reply(writer, 0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        with self.assertRaises(StreamClosed):
            await self.stream.score(FIRST)

    async def test_queued_pair_checks_sizes_before_packing(self):
        reader, writer, pair = await self.connect()
        await reader.readexactly(2055)
        buffer = SECOND.copy()
        waiting = asyncio.create_task(self.stream.score_pair(FIRST, buffer))
        await asyncio.sleep(0)
        buffer.clear()
        writer.write(REPLY.pack(0, 0, 0.25) + REPLY.pack(1, 0, 0.75))
        self.assertEqual(await pair, (0.25, 0.75))
        with self.assertRaises(ValueError):
            await asyncio.wait_for(waiting, 1)

        first, second = memoryview(FIRST).cast("h"), memoryview(SECOND).cast("h")
        valid = asyncio.create_task(self.stream.score_pair(first, second))
        self.assertEqual(
            await reader.readexactly(2055),
            struct.pack("!IBH", 2, 0, 2048) + FIRST + SECOND,
        )
        writer.write(REPLY.pack(2, 0, 0.5) + REPLY.pack(3, 0, 0.75))
        self.assertEqual(await valid, (0.5, 0.75))

    async def test_failed_second_prediction_never_returns_a_partial_score(self):
        reader, writer, task = await self.connect()
        await reader.readexactly(2055)
        writer.write(REPLY.pack(0, 0, 0.25) + REPLY.pack(1, 2, 0))
        with self.assertRaises(StreamClosed):
            await task
        with self.assertRaises(StreamClosed):
            await self.stream.score(FIRST)

    async def test_no_downgrade(self):
        reader, _, task = await self.connect(version=1)
        with self.assertRaises(IncompatibleWorker):
            await task
        self.assertEqual(await reader.read(), b"")

    async def test_require_opt_in_and_two_complete_windows(self):
        with self.assertRaises(ValueError):
            RemotePool(self.path, paired=True, sample_rate=8000)
        with self.assertRaises(ValueError):
            await RemotePool(self.path).stream().score_pair(FIRST, SECOND)
        with self.assertRaises(ValueError):
            await self.stream.score_pair(FIRST[:-1], SECOND + b"b")
