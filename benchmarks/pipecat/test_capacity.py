"""A reconnect cannot reset deadlines or silently drop a partial model window."""

import sys
import unittest
from unittest.mock import patch

from capacity import segments, verify


class Pacing(unittest.IsolatedAsyncioTestCase):
    async def test_early_wakeup_never_advances_a_send(self):
        from capacity import wait_until

        with (
            patch("capacity.time.monotonic_ns", side_effect=[0, 1_800_000, 2_200_000]),
            patch("capacity.asyncio.sleep") as sleep,
        ):
            await wait_until(2_000_000)
        self.assertEqual([c.args[0] for c in sleep.await_args_list], [0.002, 0.001])

    async def test_backlogged_sender_yields_to_receiver(self):
        from capacity import wait_until

        with patch("capacity.asyncio.sleep") as sleep:
            await wait_until(0)
        sleep.assert_awaited_once_with(0)


class Schedule(unittest.TestCase):
    def test_join_breakdown_follows_one_reply_instead_of_adding_tails(self):
        from capacity import join_sample

        # Two calls, each replaced once. Client and server finish out of order.
        # Times are relative to the replacement's original first deadline.
        clients = [(3, -2300, -1700, 5300), (2, -8000, 9000, 18000)]
        servers = [(2, 50, 31, "a", 9100), (3, 50, 31, "b", 7200)]
        sample = join_sample(
            clients, servers, [2, 3], [11000, 16600], [19000, 5400], [19700, 21800]
        )
        self.assertEqual(
            sample,
            {
                "session": 3,
                "previous_reply_us": -3400,
                "closed_us": -2300,
                "connected_us": -1700,
                "ready_us": 5300,
                "send_us": 5400,
                "reply_us": 21800,
                "server_setup_duration_us": 7200,
            },
        )

    def test_join_breakdown_uses_nearest_rank_and_rejects_missing_times(self):
        from capacity import join_sample

        clients = [(i, -100, 10, 20) for i in range(100, 200)]
        servers = [(i, 50, 31, "a", 42) for i in range(100, 200)]
        latency = list(range(1000, 1100))
        ids = range(100, 200)
        sample = join_sample(clients, servers, ids, latency, latency, latency)
        self.assertEqual(sample["session"], 198)
        self.assertEqual(sample["reply_us"], 1098)
        with self.assertRaises(ValueError):
            join_sample(clients[:-1], servers, ids, latency, latency, latency)

    def test_fingerprint_binds_both_legs_of_the_synthetic_fixture(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from capacity import fixture_hashes

        with TemporaryDirectory() as directory:
            audio = Path(directory)
            (audio / "in.raw").write_bytes(b"voice")
            (audio / "out.raw").write_bytes(b"reply")
            original = fixture_hashes(audio)
            for name in ("in.raw", "out.raw"):
                path = audio / name
                old = path.read_bytes()
                path.write_bytes(b"changed")
                self.assertNotEqual(original, fixture_hashes(audio))
                path.write_bytes(old)

    def test_worker_affinity_preserves_disjoint_client_cpus(self):
        from capacity import server_masks

        servers = [0, 1, 2, 3, 4]
        self.assertEqual(server_masks(servers, 2, "shared"), [servers, servers])
        self.assertEqual(server_masks(servers, 2, "pinned"), [[0, 2, 4], [1, 3]])
        self.assertEqual(server_masks(servers, 5, "pinned"), [[i] for i in servers])

    def test_media_matches_the_original_wire_bytes_after_each_reconnect(self):
        from capacity import prepare_media

        # The standard-library CI job has neither the extension nor websockets.
        from test_benchmark import ABSENT, PACKAGE

        with (
            patch.dict("sys.modules", ABSENT),
            patch.object(sys, "path", [str(PACKAGE), *sys.path]),
        ):
            from koetaba._benchmark.traffic import media

        cycle = [bytes([value]) * 160 for value in (0, 1, 2, 127, 254, 255)]
        messages = prepare_media(cycle)
        for identifier in (0, 1, 128, 257, 15359):
            audio = messages(identifier)
            self.assertEqual(len(audio), len(cycle))
            for i in range(2 * len(cycle)):
                expected = media(identifier, cycle[(i + 17 * identifier) % len(cycle)])
                self.assertEqual(audio[i % len(audio)].encode(), expected.encode())

    def test_late_poll_still_counts_replies_after_the_checkpoint_deadline(self):
        from capacity import missing_by_slot

        # With three slots the final frame is due 20000, 13333.334 or
        # 6666.667 us before the checkpoint. Latencies are truncated to us.
        at_limit = [[1, 5_020_000], [1, 5_013_333], [1, 5_006_666]]
        self.assertEqual(missing_by_slot(at_limit), [0, 0, 0])
        after_limit = [[1, 5_020_001], [1, 5_013_334], [1, 5_006_667]]
        self.assertEqual(missing_by_slot(after_limit), [1, 1, 1])

    def test_backlog_is_unchanged_as_overdue_replies_arrive(self):
        from capacity import missing_by_slot

        waiting = [[1, 0, 0], [0, 0, 0]]
        draining = [[1, 5_040_001, 0], [5_050_001, 5_030_002, 5_010_003]]
        self.assertEqual(missing_by_slot(waiting), [2, 3])
        self.assertEqual(missing_by_slot(draining), [2, 3])

    def test_cpu_percentages_follow_elapsed_sample_time(self):
        from capacity import cpu_usage

        # One process uses a full core, the other half a core. Waiting
        # for replies extends the first sample and shortens the next.
        before = [(0, 100), (0, 200)]
        delayed = [(64_000_000_000, 6500), (64_000_000_000, 3400)]
        final = [(120_000_000_000, 12100), (120_000_000_000, 6200)]
        self.assertEqual(cpu_usage(before, delayed, 100), [100, 50])
        self.assertEqual(cpu_usage(delayed, final, 100), [100, 50])

    def test_load_split_uses_the_same_slot_assignment_as_the_clients(self):
        from capacity import by_process

        # Before the first repeated turnover cohort, routing is round-robin.
        late = [1, 0, 2, 0, 3, 1, 2, 0]
        self.assertEqual(by_process(late, 4), [4, 1, 4, 0])
        self.assertEqual(by_process(late, 2), [8, 1])
        self.assertEqual(by_process(late, 3), [3, 3, 3])

    def test_turnover_spreads_reconnections_without_changing_deadlines(self):
        from capacity import by_process, owner

        for n in (2, 4, 8):
            for calls in (128, 256, 320):
                assignments = [owner(i, n, 60) for i in range(calls)]
                self.assertEqual(
                    [assignments.count(i) for i in range(n)], [calls // n] * n
                )
                for second in range(1, 61):
                    cohort = [
                        int(next(segments(i, 61, 60))[1] == second * 50)
                        for i in range(calls)
                    ]
                    totals = by_process(cohort, n, 60)
                    self.assertEqual(sum(totals), sum(cohort))
                    self.assertLessEqual(max(totals) - min(totals), 1)
                    for i, assigned in enumerate(assignments):
                        if cohort[i]:
                            self.assertGreater(totals[assigned], 0)
        self.assertEqual(owner(60, 4, 0), 0)

    def test_staggered_turnover_and_fixed_calls(self):
        self.assertEqual(list(segments(2, 20, 0)), [(0, 1000)])
        self.assertEqual(
            list(segments(0, 20, 8)), [(0, 50), (50, 450), (450, 850), (850, 1000)]
        )
        self.assertEqual(list(segments(7, 16, 8)), [(0, 400), (400, 800)])

    def test_missing_or_miscounted_calls_fail(self):
        # 50 frames per connection. 31 windows each, with a fresh model.
        rows = [(i, 50, 31, "digest") for i in range(4)]
        verify(rows, 1, 4, 1)
        for bad in (rows[:-1], rows + rows[:1], rows[1:] + [(0, 50, 32, "bad")]):
            with self.assertRaises(ValueError):
                verify(bad, 1, 4, 1)

    def test_overload_does_not_count_as_completed_work(self):
        from capacity import evaluate

        start = {
            "event": "start",
            "calls": 1,
            "workers": 1,
            "seconds": 60,
            "turnover": 60,
            "server_cpus": [0],
            "client_cpus": [1],
        }
        interval = {
            "event": "interval",
            "end": 60,
            "frames": 3000,
            "p99_ms": 13,
            "send_p99_ms": 1,
        }
        complete = {
            "event": "complete",
            "calls": 1,
            "frames": 3000,
            "replacements": 1,
            "sessions": 2,
            "windows": 1874,
            "p99_ms": 13,
            "send_p99_ms": 1,
            "first_after_join_p99_ms": 17,
        }
        self.assertTrue(evaluate([start, interval, complete])["pass"])
        for value, passed in ((None, False), (0, False), (20.0, True), (20.001, False)):
            event = dict(complete, first_after_join_p99_ms=value)
            with self.subTest(first_reply=value):
                self.assertEqual(evaluate([start, interval, event])["pass"], passed)
        for rows in (
            [start],
            [start, interval],
            [start, {**interval, "p99_ms": 21}, complete],
            [start, interval, {**complete, "replacements": 0}],
            [{**start, "server_cpus": [1]}, interval, complete],
        ):
            with self.subTest(rows=rows):
                self.assertFalse(evaluate(rows)["pass"])
