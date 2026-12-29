"""Long replays must not dilute a short stall or mix unrelated percentiles."""

import unittest

from latency import client_report, tail_breakdown


class Latency(unittest.TestCase):
    def test_stall_is_visible_in_one_second_and_matched_to_its_call(self):
        # Two calls, 200 frames each. One frame stalls in the second second.
        # The previous frame on that stream finished 29 ms past this deadline.
        data = [([1.0] * 200, [3.0] * 200) for _ in range(2)]
        data[1][1][60] = 55
        data[1][1][59] = 52
        data[0][1][61] = 42
        data[0][1][62] = 41
        data[0][0][62] = 20
        report = client_report(data, 10.0, 0.02)
        self.assertEqual(report["round_trip_p99_ms"], 3)
        self.assertEqual(report["worst_second_p99_ms"], 52)
        self.assertEqual(report["frames_over_20ms"], 4)
        observed = report.pop("tail")
        self.assertEqual(len(observed), 4)
        arrival = [[0] * 200 for _ in range(2)]
        finished = [[0] * 200 for _ in range(2)]
        pipeline = [[2_000_000] * 200 for _ in range(2)]
        for call, frame, due, lag, rtt in observed:
            arrival[call][frame] = due + 30_000_000
            finished[call][frame] = due + int((rtt - 3) * 1e6)
        # Call 1 is offset by half a frame.
        self.assertEqual(arrival[1][60], 11_240_000_000)
        result = tail_breakdown(observed, arrival, finished, pipeline)
        self.assertAlmostEqual(result["send_ms"], 5.75)
        self.assertAlmostEqual(result["ingress_ms"], 24.25)
        self.assertAlmostEqual(result["pipeline_ms"], 2)
        self.assertAlmostEqual(result["return_ms"], 3)
        self.assertAlmostEqual(result["total_ms"], 47.5)
        self.assertAlmostEqual(result["previous_busy_ms"], 7)

    def test_partial_second_and_initial_frame_have_no_prior_backlog(self):
        report = client_report([([2.0], [25.0])], 0, 0.02)
        self.assertEqual(report["round_trip_p999_ms"], 25)
        self.assertEqual(report["seconds_over_20ms"], 1)
        result = tail_breakdown(
            report["tail"], [[3_000_000]], [[24_000_000]], [[20_000_000]]
        )
        self.assertEqual(result["previous_busy_ms"], 0)
        self.assertEqual(result["other_handler_ms"], 1)
        self.assertEqual(result["ingress_ms"], 1)

    def test_two_servers_share_one_timeline_and_ordered_state_trace(self):
        from hashlib import sha256

        from latency import merge_servers

        def server(start, level, state):
            return {
                "started_ns": start,
                "elapsed_ns": 50,
                "cpu_ns": 40,
                "windows": 1,
                "batches": 1,
                "states": bytes([state]),
                "delivery": "reader",
                "burst_threads": [{"elapsed_ns": 50, "cpu_ns": 20}],
                "arrival": [[1]],
                "finished": [[level + 1]],
                "delays": [[level]],
            }

        client = {"tail": [(1, 0, 0, 0, 12)]}
        result = merge_servers(client, [server(40, 1, 1), server(50, 10_000_000, 2)], 1)
        self.assertEqual(len(result["burst_threads"]), 2)
        self.assertEqual(result["cpu_ns"], 80)
        self.assertEqual(result["elapsed_ns"], 60)
        self.assertEqual(result["states_sha256"], sha256(bytes([1, 2])).hexdigest())
        self.assertEqual(result["pipeline_p99_ms"], 10)
        self.assertEqual(result["slowest_1pct"]["pipeline_ms"], 10)
