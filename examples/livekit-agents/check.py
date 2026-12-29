"""Exercise the real LiveKit Agents pipeline locally, without a room or credentials."""

import asyncio
import os
import unittest
from contextlib import aclosing
from pathlib import Path

from koetaba import StreamClosed, VadPool
from livekit import rtc
from livekit.agents import Agent, AgentSession, Plugin, io
from livekit.agents.vad import VADEventType as Event
from livekit.plugins.koetaba import KoetabaVAD

FIXTURE = Path(__file__).resolve().parents[2] / "benchmarks/pipecat/.audio/out.raw"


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


class Settings(unittest.IsolatedAsyncioTestCase):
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
        self.pool = VadPool(
            runtime_path=os.environ["ORT_LIBRARY"],
            model_path=os.environ["SILERO_MODEL"],
        )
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
