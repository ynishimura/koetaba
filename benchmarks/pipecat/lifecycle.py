"""Lifecycle checks use the native runtime in isolation from Python ONNX."""

import asyncio
import gc
import os
import socket
import sys
import time
import unittest
import weakref
from array import array
from contextlib import asynccontextmanager
from random import Random
from unittest.mock import Mock, patch

import koetaba
import numpy as np
from koetaba import (
    BatchReason,
    InferenceError,
    PoolClosed,
    QueueFull,
    StreamClosed,
    VadPool,
)
from koetaba._benchmark.audio import little_endian


class Lifecycle(unittest.IsolatedAsyncioTestCase):
    async def test_metrics_isolate_recorder_errors_and_track_pipecat_resets(self):
        for options in (
            {"use_reader": True},
            {"use_reader": False},
            {"backend": "native"},
        ):
            with (
                self.subTest(**options),
                VadPool(telemetry=True, **options) as pool,
            ):
                call = pool.analyzer()
                self.assertEqual(pool.stats().active_streams, 1)
                errors = []
                previous = pool.loop.get_exception_handler()

                def handle(loop, context, errors=errors):
                    # A traceback would keep the first stream alive.
                    errors.append(type(context["exception"]))

                pool.loop.set_exception_handler(handle)

                def fail(*samples):
                    raise RuntimeError("exporter failed")

                try:
                    pool._register_latency(fail)
                    for _ in range(64):
                        await call.analyze_audio(bytes(1024))
                    stats = pool.stats()
                    self.assertEqual(stats.active_streams, 1)
                    self.assertEqual(stats.resets, 1)
                    self.assertEqual(stats.succeeded, 64)
                    self.assertEqual(stats.accepted, stats.succeeded)
                    self.assertEqual(errors, [RuntimeError])
                finally:
                    pool.loop.set_exception_handler(previous)
                    await call.cleanup()
                self.assertEqual(pool.stats().active_streams, 0)

    async def test_invalid_batch_settings_raise_value_error(self):
        for option, values in (
            ("max_batch_size", (-1, 0, 9, 2**64)),
            ("max_wait_us", (-1, 2**64)),
            ("latency_budget_ms", (-1, 0, 33, float("nan"))),
            ("backend", ("ort", None)),
        ):
            for value in values:
                with (
                    self.subTest(option=option, value=value),
                    self.assertRaises(ValueError),
                ):
                    VadPool(**{option: value})

    async def test_the_native_backend_needs_no_runtime(self):
        with self.assertRaisesRegex(ValueError, "runtime_path"):
            VadPool(backend="native", runtime_path="libonnxruntime.so")
        with (
            patch("koetaba._pool._runtime", side_effect=AssertionError),
            VadPool(backend="native") as pool,
        ):
            self.assertTrue(0 <= await pool.stream().score(bytes(1024)) <= 1)

    async def test_the_native_backend_scores_on_the_calling_thread(self):
        audio = [os.urandom(1024) for _ in range(20)]
        # A wait for other calls needs the worker thread.
        with VadPool(backend="native", max_wait_us=1) as pool:
            stream = pool.stream()
            expected = [await stream.score(pcm) for pcm in audio]
        with (
            VadPool(backend="native") as pool,
            patch.object(pool, "_deliver", side_effect=AssertionError),
        ):
            stream, call = pool.stream(), pool.analyzer()
            self.assertEqual([await stream.score(pcm) for pcm in audio], expected)
            # Blocking the event loop is no risk without a worker to wait for.
            scores = [call.voice_confidence(pcm) for pcm in audio]
            self.assertEqual(scores, [np.float32(score) for score in expected])
            stats = pool.stats()
            self.assertEqual((stats.accepted, stats.succeeded), (40, 40))
            self.assertEqual((stats.batches, stats.windows, stats.inflight), (40, 40, 0))
            await call.cleanup()

    async def test_a_native_backlog_lets_other_calls_run(self):
        with VadPool(backend="native") as pool:
            order = []

            async def call(name):
                stream = pool.stream()
                for _ in range(20):
                    await stream.score(bytes(1024))
                    order.append(name)

            await asyncio.gather(call("a"), call("b"))
            self.assertIn("b", order[:10])

    async def test_a_latency_budget_waits_only_for_expected_windows(self):
        with self.assertRaisesRegex(ValueError, "either"):
            VadPool(latency_budget_ms=10, max_wait_us=1000)
        for reader in (True, False):
            with (
                self.subTest(reader=reader),
                VadPool(use_reader=reader, latency_budget_ms=20) as pool,
            ):

                async def talk(calls, windows, pool=pool):
                    # A busy host makes single windows late, so keep the wait
                    # behind every reason instead of the last one.
                    waits = {}

                    async def call(index):
                        stream = pool.stream()
                        await asyncio.sleep(index * 0.032 / calls)
                        for _ in range(windows):
                            await stream.score(bytes(1024))
                            stats = pool.stats()
                            waits[stats.batch_reason] = stats.batch_wait_us
                            await asyncio.sleep(0.032)

                    before = pool.stats()
                    await asyncio.gather(*map(call, range(calls)))
                    after = pool.stats()
                    scored = after.windows - before.windows
                    return waits, scored / (after.batches - before.batches)

                waits, _ = await talk(1, 20)
                self.assertEqual(waits[BatchReason.SPARSE], 0)
                self.assertNotIn(BatchReason.COLLECTING, waits)
                waits, size = await talk(24, 30)
                self.assertTrue(0 < waits[BatchReason.COLLECTING] < 20_000)
                self.assertGreater(size, 2)
                last = pool.stats()
                self.assertEqual(last.succeeded, 20 + 24 * 30)
            self.assertEqual(pool.stats().batch_reason, last.batch_reason)

    async def test_pool_stats_track_success_cancellation_and_close(self):
        for reader in (True, False):
            with self.subTest(reader=reader), VadPool(
                use_reader=reader, max_wait_us=10000
            ) as pool:
                start = pool.stats()
                self.assertTrue(start.running)
                self.assertFalse(start.closed)
                self.assertEqual((start.inflight, start.queued, start.queue_full), (0, 0, 0))
                task = asyncio.create_task(pool.stream().score(bytes(1024)))
                await asyncio.sleep(0)
                self.assertEqual(pool.stats().inflight, 1)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                await pool.stream().score(bytes(1024))
                done = pool.stats()
                self.assertEqual((done.succeeded, done.cancelled, done.inflight), (1, 1, 0))
                self.assertEqual((done.batches, done.windows), (pool.batches, 2))
                self.assertEqual(start.windows, 0)

                task = asyncio.create_task(pool.stream().score(bytes(1024)))
                await asyncio.sleep(0)
                pool.close()
                closed = pool.stats()
                with self.assertRaises(PoolClosed):
                    await task
                await asyncio.sleep(0)  # Deliver any callback posted during shutdown.
                self.assertEqual(pool.stats(), closed)
                self.assertTrue(closed.closed)
                self.assertFalse(closed.running)
                self.assertEqual((closed.inflight, closed.queued, closed.cancelled), (0, 0, 2))
                self.assertEqual((closed.succeeded, closed.windows), (1, 2))

    async def test_failed_native_close_releases_pending_scores(self):
        with VadPool(max_wait_us=10000) as pool:
            task = asyncio.create_task(pool.stream().score(bytes(1024)))
            await asyncio.sleep(0)
            self.assertEqual(pool.stats().inflight, 1)
            close = pool._native.close

            def failed_join(limit):
                close(limit)
                raise RuntimeError("inference worker panicked")

            with patch.object(pool, "_native") as native:
                native.close.side_effect = failed_join
                with self.assertRaisesRegex(RuntimeError, "worker panicked"):
                    pool.close()
            stats = pool.stats()
            self.assertTrue(stats.closed)
            self.assertEqual((stats.inflight, stats.cancelled), (0, 1))
            with self.assertRaises(PoolClosed):
                await asyncio.wait_for(task, 1)

    async def test_crashed_worker_fails_the_calls_waiting_for_it(self):
        with VadPool() as pool, self.assertRaisesRegex(RuntimeError, "panicked"):
            if pool._reader is None:
                self.skipTest("Only the Unix reader can break its wakeup")
            # Close the worker's peer, so that its next wakeup panics.
            for end in socket.socketpair():
                self.addCleanup(end.close)
            os.dup2(end.fileno(), pool._reader)
            analyzer = pool.analyzer()
            with self.assertRaisesRegex(PoolClosed, "stopped"):
                await asyncio.wait_for(analyzer.analyze_audio(bytes(1024)), 5)
            stats = pool.stats()
            self.assertFalse(stats.running)
            self.assertFalse(stats.closed)
            self.assertEqual((stats.inflight, stats.cancelled), (0, 1))
            self.assertEqual((stats.accepted, stats.active_streams), (1, 0))
            from koetaba.metrics import PoolMonitor

            self.assertEqual(PoolMonitor(pool)._values()["aborted"], 1)
            self.assertTrue(analyzer.closed)
            with self.assertRaisesRegex(PoolClosed, "stopped"):
                await pool.stream().score(bytes(1024))
            pool.close()

    async def test_stalled_inference_fails_its_calls_and_the_pool(self):
        with VadPool() as pool:
            native = pool._native
            self.addCleanup(native.close, 5)
            stalled = Mock(wraps=native)
            stalled.stats.return_value = (0, 0, True, 5.0)
            stalled.close = Mock(side_effect=RuntimeError("did not stop in time"))
            with patch.object(pool, "_native", stalled):
                stream = pool.stream()
                stream._stream = Mock()  # Accepts a window and never answers.
                with self.assertRaisesRegex(PoolClosed, "5 seconds"):
                    await asyncio.wait_for(stream.score(bytes(1024)), 5)
                self.assertFalse(pool.stats().running)
                with self.assertRaisesRegex(PoolClosed, "5 seconds"):
                    await pool.stream().score(bytes(1024))
                with self.assertRaisesRegex(RuntimeError, "did not stop"):
                    pool.close()
                stalled.close.assert_called_once_with(0)
                self.assertTrue(pool.stats().closed)

    async def test_slow_loop_is_not_mistaken_for_a_stalled_worker(self):
        with VadPool() as pool, patch("koetaba._CHECK_SECONDS", 0.01):
            task = asyncio.create_task(pool.stream().score(bytes(1024)))
            await asyncio.sleep(0)
            time.sleep(0.1)  # noqa: ASYNC251 - the result and the check are now both due
            self.assertGreaterEqual(await task, 0)
            await pool.stream().score(bytes(1024))
            await asyncio.sleep(0.05)
            self.assertIsNone(pool._watchdog)
            self.assertTrue(pool.stats().running)

    async def test_pool_stats_count_inference_errors_per_window(self):
        complete = VadPool._complete

        def fail(pool, tokens, scores, error):
            deliveries.append(pool.stats())
            complete(pool, tokens, [], "test model failure")

        for reader in (True, False):
            with (
                self.subTest(reader=reader),
                patch.object(VadPool, "_complete", fail),
                VadPool(use_reader=reader, max_wait_us=10000) as pool,
            ):
                deliveries = []
                cancelled = asyncio.create_task(pool.stream().score(bytes(1024)))
                await asyncio.sleep(0)
                cancelled.cancel()
                results = await asyncio.gather(
                    cancelled,
                    *(pool.stream().score(bytes(1024)) for _ in range(2)),
                    return_exceptions=True,
                )
                self.assertIsInstance(results[0], asyncio.CancelledError)
                for result in results[1:]:
                    self.assertIsInstance(result, InferenceError)
                for pending in deliveries:
                    self.assertGreater(pending.inflight, pending.queued)
                stats = pool.stats()
                self.assertEqual((stats.inference_errors, stats.windows), (2, 3))
                self.assertEqual((stats.inflight, stats.succeeded, stats.cancelled), (0, 0, 1))

    async def test_volume_matches_pipecat(self):
        from pipecat.audio.vad.vad_analyzer import VADAnalyzer

        noise = Random(1)
        for rate in (16000, 8000):
            samples = rate * 32 // 1000
            # Steps between levels, with silence, an offset and full scale. The
            # 400 ms meter spans 12.5 of these windows.
            levels = (8000, 0, 300, 32767, 30, 0, 3, 2000)
            audio = [
                array("h", (noise.randint(-level, level) for _ in range(samples)))
                for level in levels
                for _ in range(20)
            ]
            audio += [array("h", [12000, 12001] * (samples // 2))] * 20
            with self.subTest(rate=rate), VadPool(sample_rate=rate) as pool:
                expected, call = pool.analyzer(), pool.analyzer()
                seen = set()
                for i, pcm in enumerate(audio):
                    pcm = little_endian(pcm)
                    expected._prev_volume = VADAnalyzer._get_smoothed_volume(
                        expected, pcm
                    )
                    await call.analyze_audio(pcm)
                    self.assertAlmostEqual(
                        call._prev_volume, expected._prev_volume, 12, i
                    )
                    seen.add(round(call._prev_volume, 1))
                self.assertGreater(len(seen), 5)
                await call.cleanup()
                await expected.cleanup()

    async def test_direct_analyzer_defaults_to_16khz(self):
        with VadPool() as pool:
            call = pool.analyzer()
            await call.analyze_audio(bytes(1024))
            self.assertEqual((call.sample_rate, pool.windows), (16000, 1))
            await call.cleanup()

    async def test_closed_pool_rejects_even_a_partial_frame(self):
        with VadPool() as pool:
            call = pool.analyzer()
            call.set_sample_rate(16000)
        with self.assertRaises(PoolClosed):
            await call.analyze_audio(bytes(320))
        self.assertFalse(call._vad_buffer)
        await call.cleanup()

    async def test_analyzer_rejects_foreign_loop_before_buffering_or_scoring(self):
        with VadPool() as pool:
            call = pool.analyzer()
            await call.analyze_audio(bytes(320))
            for size in (320, 1024, 2048):
                with (
                    self.subTest(size=size),
                    self.assertRaisesRegex(RuntimeError, "event loop"),
                ):
                    await asyncio.to_thread(asyncio.run, call.analyze_audio(bytes(size)))
            self.assertEqual(call._vad_buffer, bytes(320))
            self.assertEqual(pool.windows, 0)
            await call.analyze_audio(bytes(704))
            self.assertEqual(pool.windows, 1)
            await call.cleanup()

    async def test_stream_rejects_foreign_loop_before_submitting(self):
        with VadPool() as pool:
            stream = pool.stream()
            async with stream._lock:
                with self.assertRaisesRegex(RuntimeError, "event loop"):
                    await asyncio.to_thread(
                        asyncio.run, asyncio.wait_for(stream.score(bytes(1024)), 1)
                    )
            self.assertFalse(pool._pending)
            await stream.score(bytes(1024))
            self.assertEqual(pool.windows, 1)

    async def test_foreign_close_leaves_the_owner_and_notifications_intact(self):
        async def close_in_loop(pool):
            pool.close()

        for reader in (True, False):
            with self.subTest(reader=reader), VadPool(use_reader=reader) as pool:
                stream = pool.stream()
                with self.assertRaisesRegex(RuntimeError, "owns this pool"):
                    await asyncio.to_thread(pool.close)
                with self.assertRaisesRegex(RuntimeError, "owns this pool"):
                    await asyncio.to_thread(asyncio.run, close_in_loop(pool))
                async with asyncio.timeout(5):
                    await stream.score(bytes(1024))
                self.assertEqual(pool.windows, 1)
                self.assertFalse(pool._pending)
            pool.close()

    async def test_foreign_cleanup_leaves_a_partial_call_available(self):
        with VadPool() as pool:
            call = pool.analyzer()
            await call.analyze_audio(bytes(320))
            with self.assertRaisesRegex(RuntimeError, "owns this pool"):
                await asyncio.to_thread(asyncio.run, call.cleanup())
            await call.analyze_audio(bytes(704))
            self.assertEqual(pool.windows, 1)
            await call.cleanup()

    async def test_closed_pool_reports_the_same_error_for_existing_and_new_calls(self):
        with VadPool() as pool:
            stream = pool.stream()
            call = pool.analyzer()
        for factory in (pool.stream, pool.analyzer):
            with self.assertRaises(PoolClosed):
                factory()
        with self.assertRaises(PoolClosed):
            await stream.score(bytes(1024))
        with self.assertRaises(PoolClosed):
            await asyncio.to_thread(call.voice_confidence, bytes(1024))
        await call.cleanup()

    async def test_confidence_after_cleanup_reports_a_closed_call(self):
        with VadPool() as pool:
            call = pool.analyzer()
            await call.cleanup()
            with self.assertRaisesRegex(StreamClosed, "analyzer closed"):
                await asyncio.to_thread(call.voice_confidence, bytes(1024))
            self.assertFalse(pool._pending)

    async def test_blocking_call_on_the_event_loop_is_rejected(self):
        with VadPool() as pool:
            call = pool.analyzer()
            self.assertIsInstance(call, koetaba.SharedVADAnalyzer)
            # Waiting here for a score would block the loop that delivers it.
            with self.assertRaisesRegex(RuntimeError, "analyze_audio"):
                call.voice_confidence(bytes(1024))
            await call.cleanup()

    async def test_wrong_window_size_leaves_the_stream_usable(self):
        with VadPool() as pool:
            call, reference = pool.stream(), pool.stream()
            for size in (0, 1023, 1025):
                with self.assertRaises(ValueError):
                    await call.score(bytes(size))
            self.assertEqual(
                await call.score(bytes(1024)), await reference.score(bytes(1024))
            )

    async def test_cancelling_one_stream_leaves_siblings_available(self):
        with VadPool(max_wait_us=10000) as pool:
            cancelled, sibling = pool.stream(), pool.stream()
            task = asyncio.create_task(cancelled.score(bytes(1024)))
            await asyncio.sleep(0)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            with self.assertRaisesRegex(StreamClosed, "stream closed"):
                await cancelled.score(bytes(1024))
            score = await sibling.score(bytes(1024))
            self.assertAlmostEqual(
                score, await pool.stream().score(bytes(1024)), places=6
            )
            self.assertFalse(pool._pending)

    async def test_queue_full_before_a_single_window_allows_retry(self):
        with VadPool() as pool:
            call = pool.analyzer()
            call.set_sample_rate(16000)
            await call.analyze_audio(bytes(640))
            with (
                patch.object(call, "_stream") as stream,
                patch.object(pool, "_native") as native,
            ):
                stream.submit.side_effect = QueueFull("inference queue full")
                native.stats.return_value = (0, 1, True, 0.0)
                native.batching.return_value = (8, 0, 0)
                with self.assertRaises(QueueFull):
                    await call.analyze_audio(bytes(384))
                stats = pool.stats()
                self.assertEqual((stats.queued, stats.queue_full), (0, 1))
                self.assertEqual((stats.inflight, stats.windows, stats.inference_errors), (0, 0, 0))
            self.assertFalse(pool._pending)
            await call.analyze_audio(bytes(384))
            self.assertEqual(pool.windows, 1)
            await call.cleanup()

    async def test_native_queue_reports_overload_and_shutdown_as_distinct_errors(self):
        with VadPool() as pool:
            # One stream cannot be batched with itself, so submitting without
            # yielding outruns inference. These tokens have no waiting future.
            native = pool.stream()._stream
            with self.assertRaises(QueueFull):
                for token in range(1 << 32, (1 << 32) + 100_000):
                    native.submit(token, bytes(1024))
        with self.assertRaises(PoolClosed):
            native.submit(0, bytes(1024))

    async def test_failure_halfway_through_a_chunk_retires_only_that_call(self):
        with VadPool() as pool:
            call = pool.analyzer()
            call.set_sample_rate(16000)
            original = pool._score

            async def fail_second(stream, pcm):
                if pool.windows == 1:
                    raise QueueFull("inference queue full")
                return await original(stream, pcm)

            with (
                patch.object(pool, "_score", fail_second),
                self.assertRaises(QueueFull),
            ):
                await call.analyze_audio(bytes(3072))
            with self.assertRaisesRegex(StreamClosed, "analyzer closed"):
                await call.analyze_audio(bytes(1024))
            await call.cleanup()
            replacement = pool.analyzer()
            replacement.set_sample_rate(16000)
            await replacement.analyze_audio(bytes(1024))
            self.assertEqual(pool.windows, 2)
            await replacement.cleanup()

    @asynccontextmanager
    async def cancel_running_chunk(self, pool, call):
        """Keep the executor on its first window while the call hangs up."""
        started, release = asyncio.Event(), asyncio.Event()
        old_stream, score = call._stream, pool._score

        async def pause(stream, pcm):
            if stream is old_stream:
                started.set()
                await release.wait()
            return await score(stream, pcm)

        async with asyncio.timeout(5):
            with patch.object(pool, "_score", pause):
                task = asyncio.create_task(call.analyze_audio(bytes(2048)))
                await started.wait()
                task.cancel()
                await asyncio.sleep(0)
                try:
                    yield task
                finally:
                    release.set()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
        self.assertFalse(pool._pending)

    async def test_cancel_during_executor_inference(self):
        with VadPool() as pool:
            call = pool.analyzer()
            async with self.cancel_running_chunk(pool, call) as task:
                self.assertFalse(task.done())
            with self.assertRaisesRegex(StreamClosed, "analyzer closed"):
                await call.analyze_audio(bytes(1024))
            await call.cleanup()

    async def test_repeated_hangup_waits_for_the_running_executor(self):
        with VadPool() as pool:
            call = pool.analyzer()
            async with self.cancel_running_chunk(pool, call) as task:
                task.cancel()
                cleanup = asyncio.create_task(call.cleanup())
                replacement = pool.analyzer()
                await replacement.analyze_audio(bytes(1024))
                self.assertFalse(cleanup.done())
            await cleanup
            self.assertEqual(pool.windows, 3)
            await replacement.cleanup()

    async def test_pool_shutdown_during_hangup_preserves_cancellation(self):
        with VadPool() as pool:
            call = pool.analyzer()
            async with self.cancel_running_chunk(pool, call):
                pool.close()
            await call.cleanup()

    @unittest.skipUnless(os.name == "posix", "Unix selector")
    async def test_coalesced_completions_and_reader_cleanup(self):
        loop = asyncio.get_running_loop()
        with patch.object(loop, "remove_reader", wraps=loop.remove_reader) as remove:
            with VadPool(max_batch_size=1) as pool:
                fd = pool._native.fileno()
                calls = [pool.analyzer() for _ in range(64)]
                for call in calls:
                    call.set_sample_rate(16000)
                for _ in range(3):
                    async with asyncio.timeout(5):
                        await asyncio.gather(
                            *(c.analyze_audio(bytes(1024)) for c in calls)
                        )
                self.assertEqual((pool.batches, pool.windows), (192, 192))
                self.assertFalse(pool._pending)
            pool.close()
            remove.assert_called_once_with(fd)
            with self.assertRaises(OSError):
                os.fstat(fd)

    async def test_failed_notification_interrupts_pending_scores(self):
        loop = asyncio.get_running_loop()
        original = loop.call_soon_threadsafe
        errors = []

        def reject_delivery(callback, *args, **kwargs):
            if getattr(callback, "__func__", None) is VadPool._deliver:
                raise RuntimeError("delivery rejected")
            return original(callback, *args, **kwargs)

        def capture(unraisable):
            errors.append(str(unraisable.exc_value))

        with (
            patch.object(sys, "unraisablehook", capture),
            patch.object(koetaba, "_CHECK_SECONDS", 0.02),
            patch.object(loop, "call_soon_threadsafe", reject_delivery),
            VadPool(use_reader=False) as pool,
        ):
            scores = [pool.stream().score(bytes(1024)) for _ in range(2)]
            results = await asyncio.wait_for(
                asyncio.gather(*scores, return_exceptions=True), 3
            )
            self.assertTrue(all(isinstance(e, PoolClosed) for e in results))
            self.assertFalse(pool.stats().running)
            self.assertEqual((pool.stats().inflight, pool.stats().cancelled), (0, 2))
            with self.assertRaisesRegex(PoolClosed, "callback"):
                await pool.stream().score(bytes(1024))
        self.assertEqual(errors, ["delivery rejected"])

    async def test_loop_without_readers(self):
        loop = asyncio.get_running_loop()
        with (
            patch.object(loop, "add_reader", side_effect=NotImplementedError),
            VadPool() as pool,
        ):
            call = pool.analyzer()
            call.set_sample_rate(16000)
            async with asyncio.timeout(5):
                await call.analyze_audio(bytes(1024))
            self.assertEqual(pool.windows, 1)

    async def test_close_with_pending_work(self):
        pool = VadPool(max_wait_us=10000)
        call = pool.analyzer()
        call.set_sample_rate(16000)
        task = asyncio.create_task(call.analyze_audio(bytes(1024)))
        await asyncio.sleep(0)
        pool.close()
        with self.assertRaises(PoolClosed):
            await task
        self.assertFalse(pool._pending)

    async def test_task_group_reports_calls_interrupted_by_pool_shutdown(self):
        # A cancelled child would let the group finish as if the call succeeded.
        pool = VadPool(max_wait_us=10000)
        with self.assertRaises(ExceptionGroup) as caught:
            async with asyncio.TaskGroup() as calls:
                calls.create_task(pool.stream().score(bytes(1024)))
                await asyncio.sleep(0)
                pool.close()
        self.assertIsInstance(caught.exception.exceptions[0], PoolClosed)

    async def test_replaced_pipelines_can_be_collected_while_pool_stays_open(self):
        from koetaba._benchmark.server import Call
        from koetaba._benchmark.traffic import media

        async def exercise(index):
            analyzer = pool.analyzer()
            call = Call(index, analyzer, trace_timing=False)
            await call.setup()
            try:
                frame = media(index, b"\xff" * 160)
                for _ in range(3):
                    await call.handle(frame, [bytes(960)], 0)
            finally:
                await call.close()
            return weakref.ref(call), weakref.ref(analyzer)

        # The next call must not wait for cyclic GC to retire a model.
        if gc.isenabled():
            gc.disable()
            self.addCleanup(gc.enable)
        with VadPool(max_wait_us=1000) as pool:
            for _ in range(3):
                # Reuse the connection IDs with fresh state each time.
                refs = await asyncio.gather(*(exercise(i) for i in range(8)))
                await asyncio.sleep(0)
                self.assertFalse(pool._pending)
                self.assertTrue(all(ref() is None for pair in refs for ref in pair))
            self.assertGreaterEqual(pool.windows, 24)

    async def test_close_and_reopen(self):
        for _ in range(2):
            with VadPool() as pool:
                call = pool.analyzer()
                with self.assertRaises(ValueError):
                    call.set_sample_rate(8000)
                call.set_sample_rate(16000)
                await call.analyze_audio(bytes(1024))
                await call.cleanup()
                with self.assertRaises(RuntimeError):
                    await call.analyze_audio(bytes(1024))
            with self.assertRaises(RuntimeError):
                pool.analyzer()

    async def test_cancelled_stream_cannot_receive_late_results(self):
        with VadPool(max_wait_us=10000) as pool:
            call = pool.analyzer()
            call.set_sample_rate(16000)
            pending = asyncio.create_task(call.analyze_audio(bytes(1024)))
            await asyncio.sleep(0)
            pending.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await pending
            with self.assertRaises(RuntimeError):
                await call.analyze_audio(bytes(1024))
            await call.cleanup()
            new = pool.analyzer()
            new.set_sample_rate(16000)
            await new.analyze_audio(bytes(1024))
            self.assertEqual(new._windows_since_reset, 1)
            await new.cleanup()


class CallSetup(unittest.IsolatedAsyncioTestCase):
    async def test_worker_wraps_only_the_stage(self):
        from koetaba._benchmark.server import Call
        from koetaba._benchmark.traffic import media
        from pipecat.pipeline.base_pipeline import BasePipeline

        call = Call(0, None)
        self.assertIsInstance(call.stage, BasePipeline)
        self.assertIs(call.worker.pipeline.processors[1], call.stage)
        await call.setup()
        try:
            self.assertTrue(await call.handle(media(0, b"\xff" * 160), [bytes(960)], 0))
        finally:
            await call.close()

    async def test_replacement_matches_nested_pipeline(self):
        from koetaba import SharedVADAnalyzer
        from koetaba._benchmark.server import Call, PipelineWorker, Trace
        from koetaba._benchmark.traffic import media
        from pipecat.pipeline.pipeline import Pipeline

        class Meter(Trace, SharedVADAnalyzer):
            def voice_confidence(self, buffer):
                self.score = super().voice_confidence(buffer)
                return self.score

        def nested(stage, **options):
            return PipelineWorker(Pipeline([stage]), **options)

        async def exercise(factory, direct):
            meter = Meter(pool)
            with patch("koetaba._benchmark.server.PipelineWorker", factory):
                call = Call(7, meter, direct_vad=direct, turn_tracking=not direct)
            if factory is PipelineWorker:
                self.assertIs(call.worker.pipeline.processors[1], call.stage)
            await call.setup()
            replies = []
            try:
                # A new call needs two 320-sample packets to fill its first window.
                for i, windows in enumerate((0, 1, 1)):
                    frame = media(7, bytes([i * 100]) * 160)
                    replies.append(await call.handle(frame, [bytes(960)], 0))
                    self.assertEqual(len(meter.states), i + 1)
                    self.assertEqual(meter.windows, windows)
            finally:
                await call.close()
            self.assertTrue(call.task.done())
            return replies, meter.states, meter.score

        pending = asyncio.all_tasks()
        with VadPool() as pool:
            for direct in (True, False):
                with self.subTest(direct=direct):
                    previous = await exercise(nested, direct)
                    self.assertEqual(await exercise(PipelineWorker, direct), previous)
        self.assertFalse(asyncio.all_tasks() - pending)


if __name__ == "__main__":
    unittest.main()
