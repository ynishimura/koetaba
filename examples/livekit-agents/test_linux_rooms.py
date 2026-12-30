"""Check what counts as a complete run of the room trial."""

import asyncio
import io
import json
import os
import sys
import unittest
from contextlib import redirect_stderr
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import linux_burst as burst
import linux_rooms as rooms

PLAN = {"arm": "S", "calls": 2, "seconds": 120, "turnover": 60, "begin": 100.0}
SPEECH = (0.25, 2.0)  # The first sound and its length.


def run():
    """Two callers for two minutes. The second one is replaced halfway."""
    calls, jobs = {}, {}
    for name, start, end in (("0-0", 90, 225), ("1-0", 90, 160), ("1-1", 160.5, 225)):
        ready = start + 1.0
        calls[name] = {"dispatched": start, "start": start, "end": end}
        due = [ready + 0.032 * i for i in range(1, int((end - ready) / 0.032))]
        states, at = [], start + SPEECH[0]
        while at < end:
            if at > ready:
                states += [(at + 0.2, "speaking"), (at + 2.4, "listening")]
            at += rooms.PERIOD
        jobs[name] = {
            "ready": ready,
            "errors": [],
            "states": states,
            "due": due,
            "late": [4.0] * len(due),
        }
    return calls, jobs


def judged(calls, jobs, **changes):
    report = {
        "plan": PLAN,
        "detectors": ["livekit.plugins.koetaba.vad"],
        "behind_s": 0.0,
        "left_over": 0,
        "worker": {"pool": {"queue_full": 0, "inference_errors": 0, "inflight": 0}},
        **rooms.reconcile(PLAN, calls, jobs, SPEECH),
        **changes,
    }
    return report | {"verdict": rooms.verdict(report)}


class Burst(unittest.TestCase):
    def test_burst_warms_every_detector_before_scoring_in_both_orders(self):
        self.assertEqual(
            list(burst.orders(8, 2)), [(-1, "DTM"), (0, "DTM"), (1, "MTD")]
        )
        self.assertEqual(list(burst.orders(1, 1)), [(-1, "DT"), (0, "DT")])

    def test_burst_shards_verify_actual_worker_counts_and_inline_has_no_socket(self):
        self.assertEqual(next(burst.orders(8, 1, inline=True)), (-1, "DTMI"))
        cpus = [1, 3, 5, 7]
        hashes = ["a", "b", "c", "d"]
        jobs = [{"hash": tag, "ms": [0.5] * 650} for tag in hashes]
        workers = [
            {"succeeded": 650, "paired": 234, "errors": 0, "cpus": [cpu]}
            for cpu in cpus
        ]
        burst.verify("M", cpus, hashes, jobs, workers, worker_threads=4)
        burst.verify("I", cpus, hashes, jobs, [])
        with self.assertRaises(ValueError):
            burst.verify("M", cpus, hashes, jobs, workers[:2], worker_threads=4)

    def test_rejects_changed_or_missing_work_and_wrong_thread_placement(self):
        jobs = [{"hash": tag, "ms": [0.5] * 650} for tag in ("a", "b")]
        worker = {"succeeded": 650, "paired": 234, "errors": 0}
        counters = [worker | {"cpus": [cpu]} for cpu in (4, 7)]

        def check(rows=jobs, threads=counters):
            burst.verify("M", [4, 7], ["a", "b"], rows, threads)

        check()
        burst.verify("D", [4, 7], ["a", "b"], jobs, [])
        for rows in (jobs[::-1], jobs[:1], [jobs[0], jobs[1] | {"ms": [0.5]}]):
            with self.assertRaises(ValueError):
                check(rows=rows)
        for wrong in (
            {"cpus": [4]},
            {"errors": 1},
            {"paired": 233},
            {"succeeded": 649},
        ):
            with self.assertRaises(ValueError):
                check(threads=[counters[0], counters[1] | wrong])
        with self.assertRaises(ValueError):
            check(threads=counters[:1])


class Rooms(unittest.TestCase):
    def test_worker_cpu_selects_one_agent_cpu_for_t_only(self):
        args = ["--server", "server", "--output", "out.json", "--cpus", "2"]
        self.assertIsNone(rooms.arguments(args).worker_cpu)
        valid = ["--arms", "D", "T", "--worker-cpu", "0"]
        index = rooms.arguments(args + valid).worker_cpu
        self.assertEqual(rooms.worker_cpu({7, 4}, "T", index), 4)
        self.assertIsNone(rooms.worker_cpu({7, 4}, "D", index))
        self.assertIsNone(rooms.worker_cpu({7, 4}, "T", None))
        for flags in (["--worker-cpu", "0"], valid[:-1] + ["-1"], valid[:-1] + ["2"]):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                rooms.arguments(args + flags)

    def test_two_threads_share_the_agent_budget_and_keep_the_same_slot(self):
        args = ["--server", "server", "--output", "out", "--cpus", "2", "--arms", "M"]
        rooms.arguments(args + ["--worker-cpu", "0"])
        for flags in (["--worker-cpu", "1"], ["--calls", "1"], ["--cpus", "1"]):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                rooms.arguments(args + flags)
        plan = PLAN | {"arm": "M", "socket": "vad.sock", "worker_cpus": [4, 7]}
        self.assertEqual(rooms.worker_socket(plan, 0), rooms.worker_socket(plan, 2))
        self.assertNotEqual(rooms.worker_socket(plan, 0), rooms.worker_socket(plan, 1))
        report = judged(*run()) | {"plan": plan, "jobs": 3}
        one = {
            "connections": 2,
            "errors": 0,
            "paired": 200,
            "succeeded": report["windows"],
            "active_streams": 0,
            "resets": 0,
            "model_cpu_ns": 40,
            "cpus": [4],
        }
        for change in (
            {},
            {"cpus": [4]},
            {"active_streams": 1},
            {"connections": 0},
            {"paired": 0},
            {"errors": 1},
            {"succeeded": 0},
        ):
            two = one | {"cpus": [7]} | change
            total = rooms.worker_totals([one, two])
            self.assertEqual(total["model_cpu_ns"], 80)
            self.assertEqual(
                rooms.verdict(report | {"worker": total})["complete"], not change
            )
        self.assertFalse(rooms.verdict(report | {"worker": one})["complete"])

    def test_worker_threads_use_the_selected_budget_and_cover_all_slots(self):
        args = [
            "--server",
            "server",
            "--output",
            "out",
            "--calls",
            "8",
            "--cpus",
            "8",
            "--arms",
            "D",
            "I",
            "M",
            "--worker-threads",
            "4",
        ]
        opts = rooms.arguments(args + ["--worker-cpu", "4"])
        self.assertEqual(opts.worker_threads, 4)
        for flags in (
            ["--worker-cpu", "5"],
            ["--calls", "3"],
            ["--cpus", "3"],
            ["--worker-threads", "1"],
            ["--arms", "D", "T"],
        ):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                rooms.arguments(args + flags)
        plan = PLAN | {
            "calls": 8,
            "arm": "M",
            "socket": "vad.sock",
            "worker_cpus": [4, 5, 6, 7],
        }
        self.assertEqual(
            [rooms.worker_socket(plan, slot) for slot in range(8)],
            [f"vad.sock.{i}" for i in range(4)] * 2,
        )
        report = judged(*run()) | {"plan": plan, "jobs": 8}
        rows = [
            {
                "connections": 2,
                "errors": 0,
                "paired": 200,
                "succeeded": report["windows"],
                "cpus": [i],
                "active_streams": 0,
                "resets": 0,
                "model_cpu_ns": 1,
            }
            for i in plan["worker_cpus"]
        ]
        self.assertTrue(
            rooms.verdict(report | {"worker": rooms.worker_totals(rows)})["complete"]
        )
        rows[3]["cpus"] = [6]
        self.assertFalse(
            rooms.verdict(report | {"worker": rooms.worker_totals(rows)})["complete"]
        )

    def test_shared_thread_must_drain_and_keep_its_cpu(self):
        report = judged(*run()) | {
            "plan": PLAN | {"arm": "T", "worker_cpu": 4},
            "jobs": 3,
        }
        counters = {
            "connections": 3,
            "errors": 0,
            "paired": 200,
            "succeeded": report["windows"] + 80,
            "cpus": [4],
            "active_streams": 0,
        }
        for cpus, active in (([4], 0), ([7], 0), ([4, 7], 0), (None, 0), ([4], 1)):
            worker = counters | {"cpus": cpus, "active_streams": active}
            self.assertEqual(
                rooms.verdict(report | {"worker": worker})["complete"],
                cpus == [4] and not active,
            )

    def test_job_groups_use_only_the_agent_cpus_and_survive_turnover(self):
        cpus = [0, 2, 3, 5, 8, 9, 11, 15]
        singles = rooms.job_groups(cpus, 8, 1)
        self.assertEqual(singles, [[i] for i in cpus])
        groups = rooms.job_groups(cpus, 8, 2)
        self.assertEqual(groups, [[0, 2], [3, 5], [8, 9], [11, 15]] * 2)
        self.assertEqual(rooms.job_groups(cpus, 8, None), [])
        self.assertEqual(rooms.job_groups(cpus[:3], 3, 2), [[0, 2], [3, 0], [2, 3]])
        calls, jobs = run()
        plan = PLAN | {"job_groups": groups[:2]}
        for name, job in jobs.items():
            job["cpus"] = groups[int(name.split("-")[0])]
        self.assertFalse(rooms.reconcile(plan, calls, jobs, SPEECH)["problems"])
        jobs["1-1"]["cpus"] = groups[0]
        self.assertTrue(rooms.reconcile(plan, calls, jobs, SPEECH)["problems"])

    def test_job_group_cannot_exceed_the_cpu_budget(self):
        args = ["--server", "server", "--output", "out.json", "--cpus", "8"]
        self.assertIsNone(rooms.arguments(args).job_cpus)
        self.assertEqual(rooms.arguments([*args, "--job-cpus", "2"]).job_cpus, 2)
        for value in ("0", "9"):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                rooms.arguments([*args, "--job-cpus", value])

    def test_only_the_requested_sdk_preload_setting_reaches_agents(self):
        key = "LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE"
        options = ["--server", "server", "--output", "out.json"]
        with patch.dict(os.environ, {"LIVEKIT_URL": "unrelated"}, clear=True):
            for setting in (None, "0", "1"):
                if setting is not None:
                    os.environ[key] = setting
                plan = {"preload": rooms.arguments(options).preload}
                self.assertEqual(plan["preload"], setting or "unset")
                env = rooms.agent_environment(plan)
                self.assertEqual(json.loads(env.pop("ROOMS_PLAN")), plan)
                self.assertEqual(env, {} if setting is None else {key: setting})
            os.environ[key] = "typo"
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                rooms.arguments(options)

    def test_quick_abandons_a_stalled_caller(self):
        async def stalled():
            publishing = SimpleNamespace(stdout=asyncio.StreamReader())
            calls = asyncio.create_task(rooms.read_calls(publishing))
            with self.assertRaisesRegex(TimeoutError, "WebRTC"):
                await rooms.finished_calls(calls, timeout=0)

        asyncio.run(stalled())

    def test_callers_never_wait_for_the_end_of_the_measurement(self):
        # An hour of 32 calls prints more than a pipe and its reader hold.
        code = "for n in range(4000): print('{\"call\": \"%d\"%s}' % (n, ' ' * 100))"

        async def hour():
            publishing = await asyncio.create_subprocess_exec(
                sys.executable, "-c", code, stdout=asyncio.subprocess.PIPE
            )
            calls = asyncio.create_task(rooms.read_calls(publishing))
            await asyncio.wait_for(publishing.wait(), 10)
            self.assertEqual(len(await rooms.finished_calls(calls, timeout=1)), 4000)

        asyncio.run(hour())

    def test_a_job_report_is_whole_when_the_driver_finds_it(self):
        found, write = [], Path.write_text

        def slowly(path, text):
            write(path, "")
            found.extend(folder.glob("job-*.json"))
            write(path, text)

        with TemporaryDirectory() as name, patch.object(Path, "write_text", slowly):
            folder = Path(name)
            rooms.save_job(folder, "3-1", {"pid": 1})
            self.assertEqual(found, [])
            self.assertEqual(json.loads((folder / "job-3-1.json").read_text())["pid"], 1)

    def test_quick_is_a_separate_short_screen(self):
        options = ["--server", "server", "--output", "out.json"]
        normal = rooms.arguments(options)
        self.assertEqual(
            (normal.arms, normal.seconds, normal.turnover), (["D", "S"], 120, 60)
        )
        quick = rooms.arguments([*options, "--quick"])
        self.assertEqual(quick.arms, ["D", "L"])
        self.assertFalse(quick.job_uvloop)
        self.assertTrue(
            rooms.arguments([*options, "--quick", "--job-uvloop"]).job_uvloop
        )
        self.assertEqual(quick.seconds, 3 * rooms.PERIOD)
        self.assertIsNone(quick.turnover)
        regular = rooms.schedule(normal, 8, 100.0)
        self.assertEqual(
            regular, {"ramp": 0.5, "start": 103, "begin": 117, "finish": 242}
        )
        fast = rooms.schedule(quick, 8, 100.0)
        self.assertLess(fast["finish"] - 100.0, 20.0)
        self.assertAlmostEqual(
            fast["begin"] - fast["start"] - fast["ramp"] * 8, rooms.PERIOD
        )
        self.assertAlmostEqual(fast["finish"] - fast["begin"], quick.seconds + 1)
        one = rooms.arguments([*options, "--quick", "--arms", "L"])
        self.assertEqual(one.arms, ["L"])
        brief = rooms.arguments([*options, "--quick", "--seconds", "5"])
        self.assertEqual(brief.seconds, 5)
        self.assertIsNone(brief.turnover)
        for flag, value in (
            ("--seconds", "0"),
            ("--turnover", "60"),
            ("--rounds", "0"),
            ("--cpus", "0"),
            ("--calls", "0"),
        ):
            with (
                self.subTest(flag=flag),
                redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit),
            ):
                rooms.arguments([*options, "--quick", flag, value])

    def test_quick_needs_all_jobs_for_the_whole_interval(self):
        plan = PLAN | {"seconds": 3 * rooms.PERIOD, "turnover": None, "quick": True}
        calls, jobs = run()
        del calls["1-1"], jobs["1-1"]
        self.assertEqual(rooms.reconcile(plan, calls, jobs, SPEECH)["problems"], [])
        # Losing the first half second still clears the normal 90% gate.
        jobs["1-0"]["ready"] = plan["begin"] + 0.5
        self.assertTrue(rooms.reconcile(plan, calls, jobs, SPEECH)["problems"])

    def test_a_complete_run(self):
        report = judged(*run())
        self.assertEqual(report["verdict"]["problems"], [])
        self.assertTrue(report["verdict"]["within_limit"])
        self.assertEqual([row["mean_calls"] for row in report["minutes"]], [2, 1.98])
        self.assertAlmostEqual(report["windows"], 2 * 120 / 0.032, delta=60)
        self.assertAlmostEqual(report["speech_start_ms"]["p50"], 200, places=3)
        self.assertGreater(report["utterances"], 50)

    def test_missing_work_is_never_complete(self):
        def no_job(calls, jobs):
            del jobs["1-1"]

        def replacement_without_audio(calls, jobs):
            # A connected replacement can lose the entire track. Comparing
            # only the number of pending and returned windows would miss it.
            jobs["1-1"].update(due=[], late=[], states=[])

        def lost_windows(calls, jobs):
            del jobs["0-0"]["late"][-10:]

        def deaf(calls, jobs):
            for key in ("due", "late"):
                del jobs["0-0"][key][-200:]

        def refused(calls, jobs):
            calls["1-1"] = {"call": "1-1", "failed": "ConnectError"}

        def split_utterance(calls, jobs):
            at, _ = jobs["0-0"]["states"][4]
            jobs["0-0"]["states"][5:5] = [(at + 1, "listening"), (at + 1.1, "speaking")]

        def silent(calls, jobs):
            jobs["1-0"]["states"] = []

        def failed(calls, jobs):
            jobs["1-0"]["errors"] = ["StreamClosed"]

        def unknown_job(calls, jobs):
            jobs["7-7"] = jobs["0-0"]

        for change in (
            no_job, refused, replacement_without_audio, lost_windows, deaf,
            split_utterance, silent, failed, unknown_job,
        ):  # fmt: skip
            with self.subTest(change=change.__name__):
                calls, jobs = deepcopy(run())
                change(calls, jobs)
                report = judged(calls, jobs)
                self.assertFalse(report["verdict"]["complete"])
                self.assertFalse(report["verdict"]["within_limit"])

    def test_a_run_that_did_not_stop_keeps_its_report(self):
        async def ends(report):
            async with rooms.stopping(lambda: report):
                raise RuntimeError("python exited with status -9")

        report = judged(*run())
        asyncio.run(ends(report))
        self.assertFalse(rooms.verdict(report)["complete"])
        with self.assertRaises(RuntimeError):
            asyncio.run(ends(None))

    def test_wrong_conditions_are_never_complete(self):
        busy = {"queue_full": 3, "inference_errors": 0, "inflight": 0}
        for changes in (
            {"detectors": ["livekit.agents.inference.vad"]},
            {"behind_s": 0.6},
            {"left_over": 1},
            {"worker": {"pool": busy}},
            {"minutes": judged(*run())["minutes"][:1]},
        ):
            with self.subTest(changes=changes):
                self.assertFalse(judged(*run(), **changes)["verdict"]["complete"])

    def test_use_between_two_marks(self):
        pool = SimpleNamespace(batches=10, succeeded=10, queued=0)
        later = SimpleNamespace(batches=30, succeeded=60, queued=2)
        self.assertEqual(
            rooms.spent(
                (1.0, 2.0, 3.0, 4.0, 0.3, pool), (4.5, 2.25, 3.5, 4.0, 1.0, later)
            ),
            {
                "agents_cpu_s": 3.5,
                "worker_cpu_s": 0.25,
                "callers_cpu_s": 0.5,
                "server_cpu_s": 0.0,
                "parent_cpu_s": 0.7,
                "children_cpu_s": 2.8,
                "windows_per_batch": 2.5,
                "waiting": 2,
            },
        )
        self.assertNotIn(
            "waiting", rooms.spent((1, 0, 0, 0, 0, None), (2, 0, 0, 0, 0, None))
        )
        self.assertEqual(
            rooms.peaks([(819201, 90, 12), (819200, 95, 11)]),
            {"pss_mib": 800, "pss_kib": 819201, "open_files": 95, "processes": 12},
        )

    def test_one_slow_minute_misses_the_limit_and_stays_complete(self):
        calls, jobs = run()
        for i in range(200):
            jobs["1-1"]["late"][1000 + i] = 90.0
        report = judged(calls, jobs)
        self.assertTrue(report["verdict"]["complete"])
        self.assertFalse(report["verdict"]["within_limit"])
        self.assertEqual(report["verdict"]["minutes_over_limit"], [2])

    def test_loop_worker_must_account_for_the_jobs_and_windows(self):
        report = judged(*run()) | {"plan": PLAN | {"arm": "L"}, "jobs": 3}
        counters = {"connections": 3, "errors": 0, "succeeded": report["windows"] + 80}
        self.assertTrue(rooms.verdict(report | {"worker": counters})["complete"])
        for worker in (
            None,
            counters | {"connections": 2},
            counters | {"errors": 1},
            counters | {"succeeded": report["windows"] - 1},
        ):
            with self.subTest(worker=worker):
                self.assertFalse(rooms.verdict(report | {"worker": worker})["complete"])

    def test_paired_workers_must_actually_combine_requests(self):
        options = rooms.arguments(
            ["--server", "server", "--arms", "D", "L", "P", "T", "--output", "out"]
        )
        for arm in options.arms[2:]:
            report = judged(*run()) | {"plan": PLAN | {"arm": arm}, "jobs": 3}
            windows = report["windows"] + 80
            worker = {"connections": 3, "errors": 0, "succeeded": windows}
            for pairs, expected in [(0, False), (1, True), (windows // 2 + 1, False)]:
                result = rooms.verdict(report | {"worker": worker | {"paired": pairs}})
                self.assertEqual(result["complete"], expected)

    def test_summary_rejects_mixed_trials_and_preserves_sub_mib_deltas(self):
        with TemporaryDirectory() as folder:
            one, two = (Path(folder, name) for name in ("quick.json", "other.json"))

            def write(path, **changes):
                rows = [
                    {
                        "round": 0,
                        "plan": PLAN | {"arm": arm, **changes},
                        "usage": {
                            "agents_cpu_s": 1,
                            "worker_cpu_s": 0,
                            "pss_mib": 100,
                            "pss_kib": 102400 + extra,
                        },
                        "events_ms": {"p99": 1, "over_20": 0},
                        "verdict": {"complete": True},
                    }
                    for arm, extra in (("D", 512), ("M", 0))
                ]
                path.write_text(json.dumps({"runs": rows}))

            write(one)
            for changes in (
                {"seconds": 60},
                {"turnover": None},
                {"cpus": 4},
                {"job_uvloop": True},
                {"preload": "0"},
            ):
                write(two, **changes)
                table, enough = rooms.summary([one, two])
                self.assertFalse(enough)
                self.assertIn("separately", table)
            self.assertIn("-0.5%", rooms.summary([one])[0])

    def test_summary_leaves_out_pairs_with_an_incomplete_run(self):
        def ran(number, arm, cpu, complete=True):
            return {
                "round": number,
                "plan": {"arm": arm, "calls": 4},
                "usage": {"agents_cpu_s": cpu, "worker_cpu_s": 0.0, "pss_mib": 100},
                "events_ms": {"p99": cpu / 10, "over_20": number + 1},
                "verdict": {"complete": complete},
            }

        with TemporaryDirectory() as folder:
            one, two = Path(folder, "1.json"), Path(folder, "2.json")
            self.assertEqual(
                rooms.arguments(["--summarize", str(one), str(two)]).summarize,
                [one, two],
            )
            runs = [
                ran(0, "D", 10),
                ran(0, "S", 12),
                ran(1, "D", 10, False),
                ran(1, "S", 99),
            ]
            one.write_text(json.dumps({"runs": runs}))
            two.write_text(json.dumps({"runs": [ran(0, "D", 20), ran(0, "S", 20)]}))
            table, enough = rooms.summary([one, two])
            self.assertTrue(enough)
            *_, bundled, shared = table.splitlines()
            self.assertIn(
                "| 2/3 | 15.0 s | | 100 MiB | | 1.500 ms | | 2.000 ms | 2 |", bundled
            )
            self.assertIn("| 2/3 | 16.0 s | +10.0% (+0.0 to +20.0) |", shared)
            self.assertIn(
                "| 1.600 ms | +10.0% (+0.0 to +20.0) | 2.000 ms | 2 |", shared
            )
            two.write_text(
                json.dumps({"runs": [ran(0, "D", 1), ran(0, "S", 1, False)]})
            )
            self.assertFalse(rooms.summary([two])[1])


if __name__ == "__main__":
    unittest.main()
