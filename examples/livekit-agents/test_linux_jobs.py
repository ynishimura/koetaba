"""Guard the Linux comparison against partial work and misleading wins."""

import sys
import unittest
from copy import deepcopy
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / "src/livekit/plugins/koetaba/_replay"))
import series
from checks import compare, paired_summary, replay_blocks, timing
from series import matched, trials


def trial():
    return {
        "calls": 1,
        "windows": 2,
        "cpu_s": 1,
        "peak_pss_kib": 100,
        "rate": 16000,
        "model": "same",
        "code": {},
        "versions": {},
        "kernel": "linux",
        "python": "same",
        "preload": "unset",
        "script_sha256": "same",
        "cpus": 8,
        "warm_windows_per_call": 40,
        "policy": "plugin",
        "events_ms": timing([1, 2]),
        "publisher_ms": timing([0, 1]),
        "jobs": [
            {
                "input": "a",
                "flags": "01",
                "scores": [0.2, 0.7],
                "transitions": [["START_OF_SPEECH", 1024]],
                "durations": "x",
            }
        ],
    }


class TestComparison(unittest.TestCase):
    def test_long_turn_repeats_the_same_clip_and_leaves_time_for_endpointing(self):
        voice = bytes(range(256)) * 300
        packets = list(replay_blocks(voice, 16000, 0, 8, 6, long_turn=True))
        clip = voice[: 208 * 320]
        self.assertEqual(
            b"".join(packets), bytes(128 * 320) + clip * 11 + bytes(len(clip))
        )
        self.assertIs(packets[1], packets[11])
        with self.assertRaises(ValueError):
            list(replay_blocks(voice[:400], 16000, 0, 8, 6, long_turn=True))

    def test_long_turn_must_match_and_retain_the_same_audio(self):
        a = trial() | {"turn": "handoff", "retained_bytes": 65536}
        with self.assertRaises(ValueError):
            compare(a, a | {"turn": "long"})
        with self.assertRaises(ValueError):
            compare(a, a | {"retained_bytes": 0})

    def test_replay_reuses_one_period_and_preserves_pcm(self):
        for rate in (16000, 48000):
            size = rate // 50
            voice = b"pcm" * 250
            blocks = list(replay_blocks(voice, rate, 3, 2, 6))
            period = (bytes(5 * size) + voice).ljust(416 * size, b"\0")
            tail = bytes(size) if rate == 48000 else b""
            self.assertEqual(b"".join(blocks), bytes(32 * size) + period * 6 + tail)
            for block in blocks[1:7]:
                self.assertIs(block, blocks[1])
            self.assertTrue(all(len(block) % size == 0 for block in blocks))
            with self.assertRaises(ValueError):
                list(replay_blocks(bytes(332 * size), rate, 3, 2, 1))

    def test_flush_boundaries_must_match(self):
        a = trial()
        with self.assertRaises(ValueError):
            compare(a, a | {"flush_windows": [130]})
        with self.assertRaises(ValueError):
            compare(a | {"flush_windows": [130]}, a | {"flush_windows": [130]})

    def test_segmented_pairs_require_single_connection_and_all_resets(self):
        row = trial() | {
            "policy": "builtin",
            "windows": 260,
            "owner": True,
            "processes": 4,
            "batch": 8,
            "wait_us": 0,
            "uvloop": None,
            "job_cpu_s": [1],
            "worker_cpu_s": 0,
            "memory_kib": [[100, 135]],
            "flush_windows": [130],
            "events_ms": timing([1] * 260),
        }
        row["jobs"][0].update(
            scores=[0.2] * 260,
            flags="0" * 260,
            event_audio="pcm",
            flush_windows=[130],
            detector="livekit.agents.inference.vad",
        )
        d = row | {"arm": "D"}
        worker = {
            "active_streams": 1,
            "succeeded": 300,
            "model_cpu_ns": 1,
            "errors": 0,
            "connections": 1,
            "resets": 1,
        }
        h = deepcopy(row) | {
            "arm": "H",
            "batch": 1,
            "worker": worker,
            "job_cpu_s": [0.5],
            "worker_cpu_s": 0.3,
        }
        h["jobs"][0]["detector"] = "livekit.plugins.koetaba.vad"

        def check(candidate):
            return matched({"D": d, "H": candidate}, required="DH")[
                "loop_sdk_vs_builtin"
            ]

        self.assertTrue(check(h)["eligible"])
        for field in ({"connections": 2}, {"resets": 0}, {"resets": 2}):
            with self.assertRaises(ValueError):
                check(h | {"worker": worker | field})
        for change in ({"cpus": 1}, {"trim": "worker"}, {"flush_windows": []}):
            with self.assertRaises(ValueError):
                check(h | change)
        h["jobs"][0]["flush_windows"] = []
        with self.assertRaises(ValueError):
            check(h)

    def test_cpu_tick_tie_is_not_a_win(self):
        a = trial() | {"cpu_s": 0.1 + 0.2}
        b = trial() | {"cpu_s": 0.3, "peak_pss_kib": 91}
        self.assertEqual(compare(a, b)["cpu_saved_pct"], 0)
        self.assertEqual(compare(b, a)["cpu_saved_pct"], 0)

    def test_parent_workers_count_owner_on_both_sides(self):
        plan = {"calls": [2], "rounds": 2, "uvloop": [], "parent_sdk": True}
        self.assertEqual(list(trials(plan)), [(2, 0, "DG"), (2, 1, "GD")])
        d = trial() | {
            "arm": "D",
            "policy": "builtin",
            "uvloop": None,
            "owner": True,
            "processes": 4,
            "batch": 8,
            "wait_us": 0,
            "job_cpu_s": [1.0],
            "worker_cpu_s": 0,
            "memory_kib": [[100, 135]],
        }
        d["jobs"][0].update(detector="livekit.agents.inference.vad", event_audio="pcm")
        g = deepcopy(d) | {
            "arm": "G",
            "batch": 1,
            "job_cpu_s": [0.7],
            "worker_cpu_s": 0.3,
            "worker": {
                "active_streams": 1,
                "succeeded": 42,
                "model_cpu_ns": 1,
                "errors": 0,
            },
        }
        g["jobs"][0]["detector"] = "livekit.plugins.koetaba.vad"

        def check(control, candidate):
            rows = matched({"D": control, "G": candidate}, required="DG")
            return rows["parent_sdk_vs_builtin"]["eligible"]

        self.assertTrue(check(d, g))
        plan.update(parent_sdk=False, loop_sdk=True)
        self.assertEqual(list(trials(plan)), [(2, 0, "DH"), (2, 1, "HD")])
        h = g | {"arm": "H"}
        self.assertTrue(
            matched({"D": d, "H": h}, required="DH")["loop_sdk_vs_builtin"]["eligible"]
        )
        for wrong in (
            {"owner": False},
            {"trim": "worker"},
            {"worker": h["worker"] | {"succeeded": 41}},
            {"worker": h["worker"] | {"active_streams": 0}},
            {"worker_cpu_s": 0},
        ):
            with self.assertRaises(ValueError):
                matched({"D": d, "H": h | wrong}, required="DH")
        altered = deepcopy(h)
        altered["jobs"][0]["scores"][0] += 1e-7
        pair = matched({"D": d, "H": altered}, required="DH")
        self.assertFalse(pair["loop_sdk_vs_builtin"]["eligible"])
        with self.assertRaises(ValueError):
            check(d | {"owner": False, "processes": 3}, g)
        for wrong in ({"owner": False}, {"processes": 5}, {"cpu_s": 0.7}):
            with self.assertRaises(ValueError):
                check(d, g | wrong)
        g["jobs"][0]["scores"][0] += 1e-7
        self.assertFalse(check(d, g))

    def test_shared_sdk_worker_requires_all_calls_and_exact_scores(self):
        plan = {"calls": [64], "rounds": 2, "uvloop": [], "shared_sdk": True}
        self.assertEqual(list(trials(plan)), [(64, 0, "DF"), (64, 1, "FD")])
        d = trial() | {
            "arm": "D",
            "policy": "builtin",
            "uvloop": None,
            "processes": 3,
            "batch": 8,
            "wait_us": 0,
            "job_cpu_s": [1.0],
            "worker_cpu_s": 0,
            "memory_kib": [[98, 132], [100, 135]],
        }
        d["jobs"][0].update(detector="livekit.agents.inference.vad", event_audio="pcm")
        f = deepcopy(d) | {
            "arm": "F",
            "processes": 4,
            "batch": 1,
            "job_cpu_s": [0.8],
            "worker_cpu_s": 0.2,
            "worker": {
                "active_streams": 1,
                "succeeded": 42,
                "model_cpu_ns": 100_000_000,
                "errors": 0,
            },
        }
        f["jobs"][0]["detector"] = "livekit.plugins.koetaba.vad"

        def result(row):
            return matched({"D": d, "F": row}, required="DF")["shared_sdk_vs_builtin"]

        self.assertTrue(result(f)["eligible"])
        for wrong in (
            {"processes": 3},
            {"cpu_s": 0.8},  # Jobs alone would claim a spurious saving.
            {"job_cpu_s": []},
            {"peak_pss_kib": 98},
            {"worker_cpu_s": 0},
            {"worker": f["worker"] | {"model_cpu_ns": 0}},
            {"worker": f["worker"] | {"succeeded": 41}},
            {"worker": f["worker"] | {"errors": 1}},
            {"reserve_worker": True},
        ):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                result(f | wrong)
        with self.assertRaises(ValueError):
            matched({"D": d | {"peak_pss_kib": 135}, "F": f}, required="DF")
        f["jobs"][0]["scores"][0] += 1e-7
        self.assertFalse(result(f)["eligible"])

    def test_paired_medians_keep_losses_and_exclude_failed_pairs(self):
        def group(calls, eligible, cpu, memory):
            return {
                "calls": calls,
                "comparisons": {
                    "inline_vs_builtin": {
                        "eligible": eligible,
                        "cpu_saved_pct": cpu,
                        "pss_saved_pct": memory,
                    }
                },
            }

        result = paired_summary(
            [
                group(64, True, -10, 2),
                group(64, True, 30, 4),
                group(64, False, 99, 99),
                group(1, False, 8, 8),
            ]
        )
        self.assertEqual(result["64"]["pairs"], 3)
        self.assertEqual(result["64"]["eligible"], 2)
        self.assertEqual(result["64"]["median_cpu_saved_pct"], 10)
        self.assertEqual(result["64"]["median_pss_saved_pct"], 3)
        self.assertIsNone(result["1"]["median_cpu_saved_pct"])

    def test_cost_and_latency_gate(self):
        a = trial()
        b = trial() | {"cpu_s": 0.75, "peak_pss_kib": 110}
        row = compare(a, b)
        self.assertTrue(row["eligible"])
        self.assertAlmostEqual(row["cpu_saved_pct"], 25)
        self.assertAlmostEqual(row["pss_saved_pct"], -10)
        for key in ("events_ms", "publisher_ms"):
            slow = b | {key: timing([1, 21])}
            self.assertFalse(compare(a, slow)["eligible"])

    def test_reject_partial_work_or_wrong_input(self):
        a = trial()
        for mismatch in ({"calls": 2}, {"windows": 1}, {"rate": 48000}, {"jobs": []}):
            with self.assertRaises(ValueError):
                compare(a, a | mismatch)
        b = deepcopy(a)
        b["jobs"][0]["input"] = "b"
        with self.assertRaises(ValueError):
            compare(a, b)

    def test_reject_unmatched_runs(self):
        a = trial()
        for key in ("versions", "code", "cpus", "policy", "warm_windows_per_call"):
            with self.assertRaises(ValueError):
                compare(a, a | {key: "different"})

    def test_repeats_with_reversed_order_and_single_window_control(self):
        plan = {"calls": [64], "rounds": 2, "uvloop": [64], "single": [64]}
        self.assertEqual(list(trials(plan)), [(64, 0, "DSABCUVT"), (64, 1, "TVUCBASD")])

    def test_full_replay_rotates_all_plugin_orders_and_preserves_old_plans(self):
        plan = {"calls": [1, 64], "rounds": 6, "uvloop": []}
        legacy = [
            (n, i, "CBASD" if i % 2 else "DSABC")
            for n in plan["calls"]
            for i in range(6)
        ]
        self.assertEqual(list(trials(plan)), legacy)
        cycle = ["DSABC", "ACBSD", "DSBAC", "BCASD", "DSCAB", "CBASD"]
        self.assertEqual(series.order_cycle(plan), cycle)
        self.assertEqual(
            list(trials(plan | {"order_cycle": cycle})),
            [(n, i, order) for n in [1, 64] for i, order in enumerate(cycle)],
        )
        for changes in (
            {"rounds": 2},
            {"parent_sdk": True},
            {"uvloop": [64]},
            {"single": [64]},
        ):
            self.assertIsNone(series.order_cycle(plan | changes))

    def test_worker_placement_control(self):
        plan = {"calls": [64], "rounds": 2, "uvloop": [], "tune_affinity": True}
        self.assertEqual(list(trials(plan)), [(64, 0, "CP"), (64, 1, "PC")])

    def test_exporters_must_agree_with_the_worker(self):
        plan = {"calls": [64], "rounds": 2, "uvloop": [], "exporters": True}
        self.assertEqual(list(trials(plan)), [(64, 0, "CM"), (64, 1, "MC")])
        c = trial() | {
            "arm": "C",
            "uvloop": None,
            "processes": 4,
            "batch": 8,
            "wait_us": 0,
            "worker": {"stats": {"succeeded": 42}},
        }
        c["jobs"][0]["detector"] = "livekit.plugins.koetaba.vad"
        phases = dict.fromkeys(("queue", "inference", "delivery"), 42)

        def check(prometheus, **other):
            exports = {"prometheus": prometheus, "opentelemetry": phases} | other
            m = deepcopy(c) | {"exporters": True, "cpu_s": 1.1}
            m["worker"]["exports"] = exports
            return matched({"C": c, "M": m}, required="CM")["exporters_vs_none"]

        self.assertAlmostEqual(check(phases)["cpu_saved_pct"], -10)
        # Each of two jobs counting the worker's windows would double them.
        for wrong in (phases | {"queue": 84}, phases | {"delivery": 0}, {}):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                check(wrong)
        with self.assertRaises(ValueError):
            check(phases, opentelemetry=phases | {"inference": 41})
        with self.assertRaises(ValueError):
            matched({"C": c, "M": c}, required="CM")

    def test_inline_needs_the_same_scores_and_event_audio(self):
        plan = {"calls": [64], "rounds": 2, "uvloop": [], "inline": True}
        self.assertEqual(list(trials(plan)), [(64, 0, "DE"), (64, 1, "ED")])
        d = trial() | {
            "arm": "D",
            "policy": "builtin",
            "uvloop": None,
            "processes": 3,
            "batch": 8,
            "wait_us": 0,
        }
        d["jobs"][0].update(detector="livekit.agents.inference.vad", event_audio="pcm")
        e = deepcopy(d) | {"arm": "E"}
        e["jobs"][0]["detector"] = "livekit.plugins.koetaba.vad"
        with self.assertRaises(ValueError):
            compare(d, e | {"jobs": [trial()["jobs"][0]]})
        for changes in ({"scores": [0.0001, 0.7]}, {"event_audio": "short"}):
            other = e | {"jobs": [e["jobs"][0] | changes]}
            result = matched({"D": d, "E": other}, required="DE")["inline_vs_builtin"]
            self.assertFalse(result["eligible"])

    def test_bundled_baseline_and_optimized_worker_use_matching_jobs(self):
        plan = {"calls": [64], "rounds": 2, "uvloop": [], "matrix_sha256": "abc"}
        self.assertEqual(list(trials(plan)), [(64, 0, "DX"), (64, 1, "XD")])
        a = trial() | {"job_uvloop": "0.24.0"}
        for field in ("job_uvloop", "preload"):
            with self.assertRaises(ValueError):
                compare(a, a | {field: None})

    def test_native_worker_has_its_own_control_and_cpu_mask(self):
        plan = {
            "calls": [64],
            "rounds": 2,
            "uvloop": [],
            "matrix_sha256": "abc",
            "native_sha256": "binary",
        }
        self.assertEqual(list(trials(plan)), [(64, 0, "DN"), (64, 1, "ND")])
        d = trial() | {
            "arm": "D",
            "policy": "builtin",
            "uvloop": None,
            "processes": 3,
            "batch": 8,
            "wait_us": 0,
        }
        d["jobs"][0].update(detector="livekit.agents.inference.vad", event_audio="pcm")
        n = deepcopy(d) | {
            "arm": "C",
            "processes": 4,
            "wait_us": 1800,
            "matrix_sha256": "abc",
            "native_sha256": "binary",
        }
        n["jobs"][0]["detector"] = "livekit.plugins.koetaba.vad"
        self.assertTrue(
            matched({"D": d, "N": n}, required="DN")["native_vs_builtin"]["eligible"]
        )
        for bad in (
            {"reserve_worker": True},
            {"native_sha256": None},
            {"processes": 3},
        ):
            with self.assertRaises(ValueError):
                matched({"D": d, "N": n | bad}, required="DN")

    def test_wait_experiment_must_keep_both_arms(self):
        plan = {"calls": [64], "rounds": 2, "uvloop": [], "tune_wait": True}
        self.assertEqual(list(trials(plan)), [(64, 0, "CW"), (64, 1, "WC")])
        with self.assertRaises(ValueError):
            matched({"C": trial()}, required="CW")

    def test_deployment_comparison_preserves_control(self):
        a = trial() | {"arm": "D", "policy": "builtin", "job_uvloop": None}
        b = a | {"arm": "C", "preload": "0", "job_uvloop": "0.24.0"}
        for bad in (
            b | {"cpus": 4},
            b | {"preload": "unset"},
            b | {"job_uvloop": None},
            b | {"policy": "plugin"},
        ):
            with self.assertRaises(ValueError):
                compare(a, bad, deployment=True)
        with self.assertRaises(ValueError):
            compare(a, b)
        self.assertTrue(compare(a, b, deployment=True)["eligible"])

    def test_reject_mislabeled_arms(self):
        rows = {}
        for key, detector in zip(
            "DSABC",
            [
                "agents.inference",
                "plugins.koetaba",
                "plugins.silero",
                "plugins.koetaba",
                "plugins.koetaba",
            ],
            strict=True,
        ):
            row = rows[key] = trial() | {
                "arm": "C" if key == "S" else key,
                "policy": "builtin" if key in "DS" else "plugin",
                "uvloop": None,
                "processes": 4 if key in "CS" else 3,
                "batch": 8,
                "wait_us": 0,
            }
            row["jobs"][0]["detector"] = f"livekit.{detector}.vad"
        self.assertTrue(matched(rows)["shared_vs_builtin"]["eligible"])
        for key, bad in (
            ("B", rows["C"]),
            ("D", rows["A"]),
            ("C", rows["C"] | {"processes": 3}),
            ("C", rows["C"] | {"jobs": rows["A"]["jobs"]}),
        ):
            with self.assertRaises(ValueError):
                matched(rows | {key: bad})

    def test_decision_and_score_changes(self):
        a = trial()
        for key, value in (("flags", "00"), ("transitions", []), ("durations", "y")):
            b = deepcopy(a)
            b["jobs"][0][key] = value
            self.assertFalse(compare(a, b)["eligible"])
        b = deepcopy(a)
        b["jobs"][0]["scores"][0] += 1e-4
        self.assertFalse(compare(a, b, same_engine=True)["eligible"])
        self.assertTrue(compare(a, b)["eligible"])

    def test_independent_resampling_is_diagnostic(self):
        a = trial() | {"rate": 48000}
        self.assertFalse(compare(a, a)["eligible"])


if __name__ == "__main__":
    unittest.main()
