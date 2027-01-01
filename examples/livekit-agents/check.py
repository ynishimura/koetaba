"""Exercise the real LiveKit Agents pipeline locally, without a room or credentials."""

import asyncio
import os
import unittest
from contextlib import aclosing
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory

from koetaba import StreamClosed, VadPool
from livekit import rtc
from livekit.agents import Agent, AgentSession, Plugin, io
from livekit.agents.vad import VADEventType as Event
from livekit.plugins.koetaba import KoetabaVAD

FIXTURE = Path(__file__).resolve().parents[2] / "benchmarks/pipecat/.audio/out.raw"


def open_pool():
    """Set KOETABA_TEST_BACKEND=native to run these checks without ONNX Runtime."""
    if os.environ.get("KOETABA_TEST_BACKEND") == "native":
        engine = {"backend": "native"}
    else:
        engine = {"runtime_path": os.environ["ORT_LIBRARY"]}
    return VadPool(model_path=os.environ["SILERO_MODEL"], **engine)


def frames(rate):
    data = FIXTURE.read_bytes()
    src = rtc.AudioFrame(data, 24000, 1, len(data) // 2)
    resampler = rtc.AudioResampler(24000, rate)
    chunks = resampler.push(src) + resampler.flush()
    pcm = b"".join(bytes(chunk.data) for chunk in chunks) + bytes(2 * rate)
    size = rate // 50  # 10 ms of mono PCM16LE
    for offset in range(0, len(pcm), size):
        chunk = pcm[offset : offset + size]
        yield rtc.AudioFrame(chunk, rate, 1, len(chunk) // 2)


class Replay(io.AudioInput):
    def __init__(self, rate):
        super().__init__(label="synthetic")
        self.frames = iter(frames(rate))

    async def __anext__(self):
        frame = next(self.frames, None)
        if frame is None:
            raise StopAsyncIteration
        return frame


async def replay_session(pool, rate, *, on_speaking=None):
    failure = None
    closed = asyncio.Event()
    states = []

    def failed(exc):
        nonlocal failure
        failure = exc
        session.shutdown(drain=False)

    session = AgentSession(
        vad=KoetabaVAD(pool, on_error=failed),
        turn_handling={"turn_detection": "manual"},
    )
    session.input.audio = Replay(rate)

    @session.on("close")
    def close(event):
        closed.set()

    @session.on("user_state_changed")
    def changed(event):
        states.append(event.new_state)
        if states == ["speaking"] and on_speaking is not None:
            on_speaking()
        if states[-2:] == ["speaking", "listening"] and failure is None:
            session.shutdown(drain=False)

    try:
        await session.start(agent=Agent(instructions="Listen."), record=False)
        await asyncio.wait_for(closed.wait(), 15)
    finally:
        await session.aclose()

    if failure is not None:
        raise failure
    if states[-2:] != ["speaking", "listening"]:
        raise AssertionError(f"Session closed before speech ended: {states}")


class Silence:
    def stream(self):
        return self

    async def score(self, pcm):
        return 0.0


class Settings(unittest.IsolatedAsyncioTestCase):
    def test_silence_wraps_without_reallocating_and_preserves_all_onsets(self):
        from livekit.plugins.koetaba.vad import _BuiltinHistory

        # 16,000 prefix bytes and 1,024-byte steps realign every 125 windows.
        # Keep a view exported so resizing the silence buffer would fail.
        for length in range(125):
            history = _BuiltinHistory()
            audio = bytearray()
            for i in range(16):
                pcm = bytes([i]) * 1024
                history.silence(pcm)
                audio.extend(pcm)
            with memoryview(history._pcm):
                for i in range(length):
                    pcm = bytearray([16 + i]) * 1024
                    audio.extend(pcm)
                    if i % 2:
                        pcm = memoryview(pcm).cast("h")
                    history.silence(pcm)
            history.append(b"a" * 1024)
            history.append(b"b" * 1024)
            (start,) = history.frames(finished=False)
            self.assertEqual(
                bytes(start.data), audio[-16000:] + b"a" * 1024 + b"b" * 1024
            )

    def test_repeated_turns_reserve_only_after_onset_and_trim_shorter_audio(self):
        from livekit.plugins.koetaba.vad import _BuiltinHistory

        history = _BuiltinHistory()
        held = []
        for i, count in enumerate((80, 80, 15, 180, 60)):
            for _ in range(25):
                history.silence(bytes(1024))
            prefix = bytes(16000)
            self.assertEqual(len(history._pcm), len(prefix))
            window = bytes([i + 1]) * 1024
            history.append(window)
            onset = history._pcm
            (start,) = history.frames(finished=False)
            # The fourth turn is too long to size the fifth turn.
            if i in (0, 4):
                self.assertEqual(len(history._pcm), len(prefix) + len(window))
            else:
                self.assertEqual(len(history._pcm), len(held[-1][1]))
                self.assertIs(start.data.obj, onset)
                self.assertTrue(start.data.readonly)
            reserved = history._pcm
            for _ in range(count - 1):
                history.append(memoryview(window).cast("h"))
            (event,) = history.frames(finished=True)
            self.assertIs(event.data.obj, reserved)
            self.assertTrue(event.data.readonly)
            self.assertEqual(bytes(start.data), prefix + window)
            held.append((event, prefix + window * count))
        for event, expected in held:
            self.assertEqual(bytes(event.data), expected)

    def test_capped_speech_hands_off_pcm_and_keeps_only_the_prefix(self):
        from livekit.plugins.koetaba.vad import _BuiltinHistory

        history = _BuiltinHistory()
        limit = 60500 * 32  # 60.5 s of 16 kHz mono PCM16
        window = memoryview(bytes(range(256)) * 4).cast("h")
        for _ in range(limit // 1024 + 2):
            history.append(window)
        storage = history._pcm
        (event,) = history.frames(finished=True)
        self.assertIs(event.data.obj, storage)
        self.assertEqual(event.data.nbytes, limit)
        self.assertEqual(history._pcm, storage[-16000:])
        history.append(memoryview(bytes(1024)))
        self.assertEqual(
            bytes(event.data), (bytes(window) * (limit // 1024 + 1))[:limit]
        )

    @unittest.skipUnless(find_spec("koetaba.shared"), "needs the shared client")
    async def test_shared_windows_stay_raw_until_scored_and_preserve_stereo_tail(self):
        from unittest.mock import patch

        scored = []

        async def score(_, pcm):
            scored.append(pcm)
            return 0.0

        detector = KoetabaVAD.shared("unused", policy="builtin", on_error=self.fail)
        with patch("koetaba.shared.RemoteStream.score", score):
            async with aclosing(detector.stream()) as stream:
                stream.push_frame(rtc.AudioFrame(b"a" * 1024, 16000, 1, 512))
                stream.push_frame(rtc.AudioFrame(b"b" * 1344, 16000, 1, 672))
                stream.push_frame(rtc.AudioFrame.create(16000, 2, 352))
                stream.flush()
                stream.push_frame(rtc.AudioFrame(b"c" * 1024, 16000, 1, 512))
                stream.end_input()
                events = [e async for e in stream]
        self.assertEqual([e.samples_index for e in events], [512, 1024, 1536, 512])
        self.assertEqual(
            [bytes(pcm) for pcm in scored],
            [b"a" * 1024, b"b" * 1024, b"b" * 320 + bytes(704), b"c" * 1024],
        )
        for i in (0, 1, 3):
            self.assertIs(scored[i], events[i].frames[0].data.obj)

    @unittest.skipUnless(find_spec("koetaba.shared"), "needs the shared client")
    async def test_shared_windows_own_input_and_reuse_scored_pcm(self):
        from unittest.mock import patch

        scored = []

        async def score(_, pcm):
            scored.append(memoryview(pcm))
            return 0.9 if len(scored) % 12 in (1, 2) else 0.0

        detector = KoetabaVAD.shared("unused", policy="builtin", on_error=self.fail)
        pcm = bytes(range(250)) * 100
        with patch("koetaba.shared.RemoteStream.score", score):
            async with aclosing(detector.stream()) as stream:
                for start, stop in ((0, 320), (320, 3072), (3072, len(pcm))):
                    packet = bytearray(pcm[start:stop])
                    stream.push_frame(
                        rtc.AudioFrame(packet, 16000, 1, len(packet) // 2)
                    )
                    packet[:] = bytes(len(packet))  # caller may reuse its packet
                stream.end_input()
                events = [e async for e in stream]
        steps = [e.frames[0] for e in events if e.type == Event.INFERENCE_DONE]
        self.assertEqual(len(scored), 24)
        self.assertEqual(b"".join(scored), pcm[: 24 * 1024])
        for frame, window in zip(steps, scored, strict=True):
            self.assertIs(frame.data.obj, window.obj)
        ends = [e.frames[0] for e in events if e.type == Event.END_OF_SPEECH]
        self.assertEqual(len(ends), 2)
        self.assertEqual(bytes(ends[0].data), pcm[: 10 * 1024])
        self.assertEqual(bytes(ends[1].data), pcm[: 22 * 1024])
        self.assertTrue(all(frame.data.readonly for frame in ends))

    @unittest.skipUnless(find_spec("koetaba.shared"), "needs the shared client")
    async def test_room_packets_preserve_every_window_and_drop_partial_tail(self):
        from unittest.mock import patch

        detector = KoetabaVAD.shared("unused", policy="builtin", on_error=self.fail)
        scored = []

        async def score(_, pcm):
            scored.append(pcm)
            return 0.0

        # Sixteen 50 ms packets give exactly 25 windows. Add a packet before
        # flush, then cross several boundaries in a single oversized packet.
        audio = b"".join(i.to_bytes(2, "little") for i in range(25600))
        with patch("koetaba.shared.RemoteStream.score", score):
            async with aclosing(detector.stream()) as stream:
                for start in range(0, 17 * 1600, 1600):
                    packet = bytearray(audio[start : start + 1600])
                    stream.push_frame(rtc.AudioFrame(packet, 16000, 1, 800))
                    packet[:] = bytes(len(packet))
                stream.flush()
                stream.push_frame(rtc.AudioFrame(audio, 16000, 1, len(audio) // 2))
                stream.end_input()
                events = [e async for e in stream if e.type == Event.INFERENCE_DONE]
        self.assertEqual(b"".join(scored), audio[: 26 * 1024] + audio)
        for pcm, event in zip(scored, events, strict=True):
            self.assertIs(event.frames[0].data.obj, pcm)

    async def test_one_window_wakes_one_reader_and_survives_late_cancellation(self):
        from livekit.plugins.koetaba.vad import _StreamQueue

        queue = _StreamQueue()
        first = asyncio.create_task(queue.recv())
        next_reader = asyncio.create_task(queue.recv())
        await asyncio.sleep(0)
        queue.send_nowait(42)
        # Cancellation between notification and resumption must pass the
        # wakeup to the next reader, without waiting for another window.
        waiting = len(queue._waiters)
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        self.assertEqual(await asyncio.wait_for(next_reader, 2), 42)
        self.assertEqual(waiting, 1)

    @unittest.skipUnless(find_spec("koetaba.shared"), "needs the shared client")
    async def test_shared_stream_drains_after_reader_cancellation_and_input_close(self):
        from unittest.mock import AsyncMock, patch

        detector = KoetabaVAD.shared("unused", policy="builtin", on_error=self.fail)
        scorer = AsyncMock()
        scorer.score.return_value = 0.0
        with patch.object(detector._pool, "stream", return_value=scorer):
            async with aclosing(detector.stream()) as stream:
                cancelled = asyncio.create_task(anext(stream))
                waiting = asyncio.create_task(anext(stream))
                await asyncio.sleep(0)
                cancelled.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await cancelled
                stream.push_frame(rtc.AudioFrame.create(16000, 1, 1536))
                stream.end_input()
                first = await asyncio.wait_for(waiting, 2)
                rest = [event async for event in stream]
                self.assertEqual(
                    [e.samples_index for e in [first, *rest]], [512, 1024, 1536]
                )
                with self.assertRaises(RuntimeError):
                    stream.push_frame(rtc.AudioFrame.create(16000, 1, 512))
        scorer.aclose.assert_awaited_once()

    @unittest.skipUnless(find_spec("koetaba.shared"), "needs the shared client")
    async def test_paired_events_keep_metrics_and_previous_durations_across_flush(self):
        from unittest.mock import AsyncMock, patch

        scorer = AsyncMock()
        scorer.score_pair.return_value = (0.75, 0.75)
        detector = KoetabaVAD.shared(
            "unused", policy="builtin", paired=True, on_error=self.fail
        )
        metrics = []
        detector.on("metrics_collected", metrics.append)
        with patch.object(detector._pool, "stream", return_value=scorer):
            async with aclosing(detector.stream()) as stream:
                for _ in range(2):
                    stream.push_frame(rtc.AudioFrame.create(16000, 1, 16 * 512))
                    stream.flush()
                stream.end_input()
                events = [e async for e in stream if e.type == Event.INFERENCE_DONE]
        self.assertEqual(
            [e.raw_accumulated_speech for e in events],
            [i * 0.032 for i in range(16)] * 2,
        )
        self.assertEqual([m.inference_count for m in metrics], [32])
        self.assertAlmostEqual(
            metrics[0].inference_duration_total,
            sum(e.inference_duration for e in events),
        )

    @unittest.skipUnless(find_spec("koetaba.shared"), "needs the shared client")
    async def test_paired_room_windows_never_wait_for_the_next_packet(self):
        from unittest.mock import AsyncMock, patch

        with self.assertRaisesRegex(ValueError, "builtin"):
            KoetabaVAD.shared("unused", paired=True, on_error=self.fail)

        scorer = AsyncMock()
        scorer.score.return_value = 0.0
        scorer.score_pair.return_value = (0.0, 0.0)
        with (
            patch("koetaba.shared.RemotePool") as pool,
            patch("livekit.plugins.koetaba.vad.time") as clock,
        ):
            clock.perf_counter.side_effect = range(100)
            pool.return_value.stream.return_value = scorer
            KoetabaVAD.shared("unused", policy="builtin", on_error=self.fail)
            pool.assert_called_once_with("unused", timeout=5.0)
            pool.reset_mock()
            detector = KoetabaVAD.shared(
                "unused", policy="builtin", paired=True, on_error=self.fail
            )
            pool.assert_called_once_with("unused", timeout=5.0, paired=True)
            async with aclosing(detector.stream()) as stream:
                for i in range(16):
                    packet = bytearray([i]) * 1600
                    stream.push_frame(rtc.AudioFrame(packet, 16000, 1, 800))
                    packet[:] = bytes(len(packet))
                    if not i:
                        first = await asyncio.wait_for(anext(stream), 2)
                stream.end_input()
                events = [first] + [e async for e in stream]
        self.assertEqual(scorer.score_pair.await_count, 9)
        self.assertEqual(scorer.score.await_count, 7)
        self.assertEqual(len(events), 25)
        self.assertEqual(sum(e.inference_duration for e in events), 16)
        self.assertEqual(sum(e.inference_duration == 0.5 for e in events), 18)
        self.assertEqual(
            b"".join(e.frames[0].data for e in events),
            b"".join(bytes([i]) * 1600 for i in range(16)),
        )

    @unittest.skipUnless(find_spec("koetaba.shared"), "needs the shared client")
    async def test_lost_pair_replays_context_and_emits_each_window_once(self):
        from unittest.mock import AsyncMock, patch

        from livekit.plugins.koetaba import vad as plugin

        scorer = AsyncMock()
        lost = StreamClosed("second reply lost")
        scorer.score_pair.side_effect = [(0.0, 0.0), lost]
        windows = [bytes([i]) * 1024 for i in range(6)]
        with (
            patch("koetaba.shared.RemotePool") as pool,
            patch.object(plugin._InlineStream, "score", return_value=0.0) as local,
        ):
            pool.return_value.stream.return_value = scorer
            detector = KoetabaVAD.shared(
                "unused",
                policy="builtin",
                paired=True,
                fallback=True,
                on_error=self.fail,
            )
            for count in (6, 2):
                async with aclosing(detector.stream()) as stream:
                    audio = b"".join(windows[:count])
                    stream.push_frame(rtc.AudioFrame(audio, 16000, 1, count * 512))
                    stream.end_input()
                    events = [event async for event in stream]
                self.assertEqual(
                    [e.samples_index for e in events],
                    list(range(512, count * 512 + 1, 512)),
                )
            self.assertIs(detector.fallback_reason, lost)
            pool.return_value.stream.assert_called_once()
            self.assertEqual(scorer.score_pair.await_count, 2)
            scorer.aclose.assert_awaited_once()
            self.assertEqual(
                [args.args[0] for args in local.await_args_list], windows + windows[:2]
            )

    @unittest.skipUnless(find_spec("koetaba.shared"), "needs the shared client")
    async def test_shared_builtin_flush_matches_sdk_during_speech(self):
        from livekit.agents import inference
        from livekit.plugins.koetaba.worker import LoopSileroWorker

        pcm = b"".join(bytes(f.data) for f in frames(16000))
        windows = [
            rtc.AudioFrame(pcm[i : i + 1024], 16000, 1, 512)
            for i in range(0, len(pcm) - 1023, 1024)
        ]

        async def collect(detector, cut=None, *, burst=False):
            async with aclosing(detector.stream()) as stream:
                if cut is not None:
                    for frame in windows[:cut]:
                        stream.push_frame(frame)
                    stream.push_frame(rtc.AudioFrame.create(16000, 1, 120))
                    stream.flush()
                    stream.flush()
                if burst:
                    stream.push_frame(rtc.AudioFrame(pcm, 16000, 1, len(pcm) // 2))
                else:
                    for frame in windows:
                        stream.push_frame(frame)
                stream.end_input()
                return [
                    (
                        e.type,
                        e.samples_index,
                        e.speaking,
                        e.probability,
                        round(e.speech_duration, 6),
                        round(e.silence_duration, 6),
                        round(e.raw_accumulated_speech, 6),
                        round(e.raw_accumulated_silence, 6),
                        b"".join(bytes(f.data) for f in e.frames),
                    )
                    async for e in stream
                ]

        reference = inference.VAD()
        full = await collect(reference)
        cut = next(e[1] // 512 for e in full if e[0] == Event.START_OF_SPEECH)
        expected = await collect(reference, cut)
        self.assertEqual(expected[cut + 1 :], full)
        with TemporaryDirectory(dir="/tmp") as tmp:
            path = Path(tmp) / "vad.sock"
            async with aclosing(LoopSileroWorker(path)) as worker:
                await worker.start()
                for count, paired in enumerate((False, True), 1):
                    detector = KoetabaVAD.shared(
                        path, policy="builtin", paired=paired, on_error=self.fail
                    )
                    self.assertTrue(
                        await collect(detector, cut, burst=paired) == expected
                    )
                    self.assertEqual(worker.stats()["connections"], count)
                    self.assertEqual(worker.stats()["resets"], count)

    async def test_inline_reuses_pcm_and_yields_between_backlogged_windows(self):
        from unittest.mock import patch

        detector = KoetabaVAD.inline(on_error=self.fail)
        metrics, scored, turns = [], [], []
        detector.on("metrics_collected", metrics.append)

        def predict(samples):
            scored.append(samples)
            asyncio.get_running_loop().call_soon(lambda: turns.append(len(scored)))
            return 0.9

        with patch("livekit.local_inference.VAD") as model:
            model.return_value.predict.side_effect = predict
            async with aclosing(detector.stream()) as stream:
                for _ in range(2):
                    stream.push_frame(rtc.AudioFrame.create(16000, 1, 16 * 512))
                    stream.flush()
                stream.end_input()
                events = [event async for event in stream]
        self.assertEqual(turns, list(range(1, 33)))
        self.assertEqual(model.call_count, 2)
        self.assertEqual(model.return_value.close.call_count, 2)
        self.assertEqual([m.inference_count for m in metrics], [32])
        ends = [e.samples_index for e in events if e.type == Event.END_OF_SPEECH]
        self.assertEqual(ends, [16 * 512, 32 * 512])
        steps = [e for e in events if e.type == Event.INFERENCE_DONE]
        for event, samples in zip(steps, scored, strict=True):
            self.assertIs(event.frames[0].data.obj, memoryview(samples.base).obj)

    async def test_inline_keeps_bundled_speech_padding_and_audio(self):
        from livekit.agents import inference

        # Resample once so both detectors see byte-identical model input.
        packets = list(frames(16000))

        async def audio(detector):
            async with aclosing(detector.stream()) as stream:
                stream.push_frame(rtc.AudioFrame.create(16000, 1, 16000))
                for _ in range(2):
                    for frame in packets:
                        stream.push_frame(frame)
                stream.end_input()
                return [
                    (e.type, e.samples_index, b"".join(bytes(f.data) for f in e.frames))
                    async for e in stream
                    if e.type != Event.INFERENCE_DONE
                ]

        reference = await audio(inference.VAD())
        self.assertTrue(reference)
        self.assertTrue(await audio(KoetabaVAD.inline(on_error=self.fail)) == reference)

    async def test_inline_has_independent_history_and_flush_resets_it(self):
        import numpy as np
        from livekit.local_inference import VAD

        detector = KoetabaVAD.inline(on_error=self.fail)
        packets = list(frames(16000))
        pcm = b"".join(bytes(f.data) for f in packets)
        with VAD() as model:
            expected = [
                model.predict(np.frombuffer(pcm, dtype=np.int16, count=512, offset=i))
                for i in range(0, len(pcm) - 1023, 1024)
            ]
        async with aclosing(detector.stream()) as a, aclosing(detector.stream()) as b:
            for frame in packets:
                a.push_frame(frame)
                b.push_frame(frame)
            a.flush()
            for frame in packets:
                a.push_frame(frame)
            a.end_input()
            b.end_input()
            for stream, repeats in ((a, 2), (b, 1)):
                self.assertEqual(
                    [
                        e.probability
                        async for e in stream
                        if e.type == Event.INFERENCE_DONE
                    ],
                    expected * repeats,
                )

    async def test_short_frames_wake_the_scorer_only_for_complete_windows(self):
        async with aclosing(KoetabaVAD(Silence()).stream()) as stream:
            for _ in range(3):
                stream.push_frame(rtc.AudioFrame.create(16000, 1, 160))
            self.assertTrue(stream._input_ch.empty())
            stream.push_frame(rtc.AudioFrame(b"x" * 320, 16000, 1, 160))
            self.assertEqual(stream._input_ch.qsize(), 1)
            stream.flush()
            stream.push_frame(rtc.AudioFrame.create(16000, 1, 384))
            stream.end_input()
            with self.assertRaises(RuntimeError):
                stream.push_frame(rtc.AudioFrame.create(16000, 1, 160))
            events = [event async for event in stream]
            self.assertEqual(len(events), 1)
            self.assertEqual(bytes(events[0].frames[0].data), bytes(960) + b"x" * 64)

    async def test_partial_mono_window_survives_switch_to_stereo(self):
        async with aclosing(KoetabaVAD(Silence()).stream()) as stream:
            stream.push_frame(rtc.AudioFrame(b"p" * 320, 16000, 1, 160))
            stream.push_frame(rtc.AudioFrame.create(16000, 2, 352))
            stream.flush()
            stream.push_frame(rtc.AudioFrame.create(16000, 1, 512))
            stream.end_input()
            events = [bytes(e.frames[0].data) async for e in stream]
        self.assertEqual(events, [b"p" * 320 + bytes(704), bytes(1024)])

    async def test_builtin_policy_uses_raw_scores_and_eight_quiet_windows(self):
        class Sequence:
            def stream(self):
                self.scores = iter([0.5, 0.5] + [0.35] * 8)
                return self

            async def score(self, pcm):
                return next(self.scores)

        detector = KoetabaVAD.silero_defaults(Sequence(), policy="builtin")
        async with aclosing(detector.stream()) as stream:
            stream.push_frame(rtc.AudioFrame.create(16000, 1, 10 * 512))
            events = [await asyncio.wait_for(anext(stream), 2) for _ in range(12)]
        self.assertEqual(events[2].type, Event.START_OF_SPEECH)
        self.assertEqual(events[2].samples_index, 1024)
        self.assertEqual(events[3].probability, 0.35)
        self.assertEqual(events[-1].type, Event.END_OF_SPEECH)
        self.assertEqual(events[-1].silence_duration, 0.256)
        with self.assertRaises(ValueError):
            KoetabaVAD.silero_defaults(Sequence(), policy="unknown")

    async def test_trailing_silence_never_extends_speech_duration(self):
        class Sequence:
            def stream(self):
                self.scores = iter([0.9, 0.9, 0.1, 0.1, 0.1])
                return self

            async def score(self, pcm):
                return next(self.scores)

        async with aclosing(KoetabaVAD(Sequence()).stream()) as stream:
            stream.push_frame(rtc.AudioFrame.create(16000, 1, 5 * 512))
            stream.end_input()
            steps = [e async for e in stream if e.type == Event.INFERENCE_DONE]
        self.assertEqual([e.speech_duration for e in steps[1:]], [0.064] * 4)
        self.assertEqual(steps[1].raw_accumulated_speech, 0.064)
        self.assertEqual(steps[2].raw_accumulated_silence, 0.032)
        self.assertEqual(steps[2].silence_duration, 0.032)

    async def test_silero_defaults_reset_score_filter_at_flush(self):
        class Fixed:
            def stream(self):
                self.scores = iter([0.0, 1.0, 1.0])
                return self

            async def score(self, pcm):
                return next(self.scores)

        async with aclosing(KoetabaVAD.silero_defaults(Fixed()).stream()) as stream:
            stream.push_frame(rtc.AudioFrame.create(16000, 1, 3 * 512))
            stream.flush()
            stream.push_frame(rtc.AudioFrame.create(16000, 1, 512))
            stream.end_input()
            events = [e async for e in stream]
        steps = [e for e in events if e.type == Event.INFERENCE_DONE]
        self.assertAlmostEqual(steps[1].probability, 0.65)
        self.assertFalse(steps[2].speaking)
        self.assertEqual(events[3].type, Event.START_OF_SPEECH)
        self.assertEqual(steps[-1].probability, 0)

    async def test_silero_defaults_publish_previous_threshold_durations(self):
        class Sequence:
            def stream(self):
                self.scores = iter([0, 1, 1] + [0] * 19)
                return self

            async def score(self, pcm):
                return next(self.scores)

        async with aclosing(KoetabaVAD.silero_defaults(Sequence()).stream()) as stream:
            stream.push_frame(rtc.AudioFrame.create(16000, 1, 22 * 512))
            stream.end_input()
            events = [event async for event in stream]

        def durations(e):
            return (
                e.speech_duration,
                e.silence_duration,
                e.raw_accumulated_speech,
                e.raw_accumulated_silence,
            )

        # Published silence spans the onset. It resumes when speech ends.
        self.assertEqual(durations(events[1]), (0, 0.064, 0, 0.032))
        self.assertEqual(durations(events[2]), (0, 0.096, 0.032, 0))
        self.assertEqual(events[3].type, Event.START_OF_SPEECH)
        self.assertEqual(durations(events[3]), (0.064, 0, 0, 0))
        self.assertEqual(durations(events[4]), (0.064, 0, 0.064, 0))
        self.assertEqual(durations(events[5]), (0.064, 0, 0, 0.032))
        self.assertEqual(events[-2].type, Event.END_OF_SPEECH)
        self.assertEqual(durations(events[-2]), (0.064, 18 * 0.032, 0, 0))
        self.assertEqual(durations(events[-1]), (0, 0.608, 0, 18 * 0.032))

    def test_plugin_registration(self):
        self.assertIn(
            "livekit.plugins.koetaba", [p.package for p in Plugin.registered_plugins]
        )

    def test_invalid_settings(self):
        for settings in (
            {"min_speech_duration": 0},
            {"min_silence_duration": -1},
            {"min_silence_duration": float("nan")},
            {"min_speech_duration": float("inf")},
            {"activation_threshold": 1.1},
            {"deactivation_threshold": 0},
            {"activation_threshold": 0.2, "deactivation_threshold": 0.3},
        ):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                KoetabaVAD(None, **settings)

    async def test_custom_thresholds_and_durations_round_up_to_windows(self):
        class Sequence:
            def stream(self):
                self.scores = iter(
                    [0.7, 0.81, 0.83, 0.74, 0.82, 0.8, 0.84, 0.3, 0.2, 0.19, 0.18, 0.5]
                )
                return self

            async def score(self, pcm):
                return next(self.scores)

        vad = KoetabaVAD(
            Sequence(),
            activation_threshold=0.8,
            deactivation_threshold=0.2,
            min_speech_duration=0.065,
            min_silence_duration=0.033,
        )
        async with aclosing(vad.stream()) as stream:
            stream.push_frame(rtc.AudioFrame.create(16000, 1, 12 * 512))
            stream.end_input()
            events = [e async for e in stream if e.type != Event.INFERENCE_DONE]
        self.assertEqual(
            [(e.type, e.samples_index) for e in events],
            [(Event.START_OF_SPEECH, 7 * 512), (Event.END_OF_SPEECH, 11 * 512)],
        )
        self.assertAlmostEqual(events[0].speech_duration, 0.096)
        self.assertAlmostEqual(events[1].speech_duration, 0.160)
        self.assertAlmostEqual(events[1].silence_duration, 0.064)


class Agents(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pool = open_pool()
        self.vad = KoetabaVAD(self.pool)

    async def asyncTearDown(self):
        self.pool.close()

    async def test_agent_session(self):
        await replay_session(self.pool, 48000)
        self.assertGreater(self.pool.stats().succeeded, 0)

    async def test_disconnect_during_speech_closes_session_and_fails(self):
        class Broken:
            calls = 0

            def stream(self):
                return self

            async def score(self, pcm):
                self.calls += 1
                if self.calls == 3:
                    raise StreamClosed("disconnected mid-speech")
                return 1.0

        # LiveKit resets speaking to listening on VAD failure too. That
        # transition must never be accepted as a successful end of speech.
        pool = Broken()
        with self.assertRaisesRegex(StreamClosed, "disconnected mid-speech"):
            await asyncio.wait_for(replay_session(pool, 16000), 5)
        self.assertEqual(pool.calls, 3)

    async def test_events_and_independent_streams(self):
        async def run(rate):
            async with aclosing(self.vad.stream()) as stream:
                packets = list(frames(rate))
                for frame in packets:
                    stream.push_frame(frame)
                stream.end_input()
                events = [event async for event in stream]
            steps = [e for e in events if e.type == Event.INFERENCE_DONE]
            transitions = [e for e in events if e.type != Event.INFERENCE_DONE]
            samples = sum(frame.samples_per_channel for frame in packets)
            expected = round(samples * 16000 / rate) // 512
            self.assertEqual(len(steps), expected)
            self.assertTrue(transitions)
            self.assertEqual(transitions[0].type, Event.START_OF_SPEECH)
            self.assertEqual(transitions[-1].type, Event.END_OF_SPEECH)
            self.assertTrue(all(e.frames for e in transitions))
            self.assertGreater(len(transitions[-1].frames), 1)
            for i, event in enumerate(transitions):
                self.assertEqual(event.speaking, i % 2 == 0)
                self.assertGreater(event.speech_duration, 0)
                self.assertEqual(event.speaking, event.type == Event.START_OF_SPEECH)
            if rate == 16000:
                source = b"".join(bytes(packet.data) for packet in packets)
                delivered = b"".join(bytes(step.frames[0].data) for step in steps)
                self.assertEqual(delivered, source[: expected * 1024])
            reference = self.pool.stream()
            for i, event in enumerate(steps, 1):
                self.assertEqual(event.samples_index, i * 512)
                self.assertAlmostEqual(event.timestamp, i * 0.032)
                (frame,) = event.frames
                self.assertEqual((frame.sample_rate, frame.num_channels), (16000, 1))
                self.assertAlmostEqual(
                    event.probability,
                    await reference.score(bytes(frame.data)),
                    delta=1e-6,
                )

        await asyncio.gather(run(16000), run(48000))

    async def test_flush(self):
        async with aclosing(self.vad.stream()) as stream:
            for _ in range(2):
                stream.push_frame(
                    rtc.AudioFrame(bytes(1024) + b"x" * 400, 16000, 1, 712)
                )
                stream.flush()
            stream.end_input()
            events = [e async for e in stream]
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0].probability, events[1].probability)
        self.assertEqual(bytes(events[1].frames[0].data), bytes(1024))

    async def test_active_flush_emits_an_end_before_the_next_segment(self):
        async with aclosing(self.vad.stream()) as stream:
            # Stop the synthetic utterance as soon as the model starts speech.
            for packet in frames(16000):
                stream.push_frame(packet)
            stream.end_input()
            events = [event async for event in stream]
        onset = next(event for event in events if event.type == Event.START_OF_SPEECH)
        async with aclosing(self.vad.stream()) as stream:
            for event in events:
                if event is onset:
                    break
                if event.type == Event.INFERENCE_DONE:
                    stream.push_frame(event.frames[0])
            stream.push_frame(onset.frames[-1])
            stream.flush()
            stream.push_frame(rtc.AudioFrame.create(48000, 1, 1536))
            stream.end_input()
            result = [event async for event in stream]
        self.assertEqual(result[-2].type, Event.END_OF_SPEECH)
        self.assertEqual(result[-2].silence_duration, 0)
        self.assertEqual(result[-1].type, Event.INFERENCE_DONE)
        self.assertFalse(result[-1].speaking)
        self.assertLess(result[-1].probability, 0.1)

    async def test_sample_rate_change_requires_flush(self):
        async with aclosing(self.vad.stream()) as stream:
            stream.push_frame(rtc.AudioFrame.create(16000, 1, 160))
            stream.push_frame(rtc.AudioFrame.create(48000, 1, 480))
            stream.end_input()
            with self.assertRaisesRegex(ValueError, "sample rate"):
                await anext(stream)

    async def test_cancel_during_score(self):
        scoring = asyncio.Event()
        closed = asyncio.Event()

        class Pending:
            def stream(self):
                return self

            async def score(self, pcm):
                scoring.set()
                await asyncio.Event().wait()

            async def aclose(self):
                closed.set()

        errors = []
        stream = KoetabaVAD(Pending(), on_error=errors.append).stream()
        stream.push_frame(rtc.AudioFrame.create(16000, 1, 512))
        await asyncio.wait_for(scoring.wait(), 3)
        await asyncio.wait_for(stream.aclose(), 3)
        self.assertTrue(closed.is_set())
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
