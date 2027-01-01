"""Local Silero inference. Remote clients only need the socket protocol."""

import asyncio
import itertools
import threading
from enum import IntEnum
from functools import partial
from importlib.resources import files
from importlib.util import find_spec
from pathlib import Path
from time import perf_counter, time_ns
from typing import NamedTuple

import koetaba

from . import _STALL_SECONDS, InferenceError, StreamClosed, _check_window, _window_bytes


def _runtime():
    spec = find_spec("onnxruntime")
    if spec is None:
        raise RuntimeError("Supply runtime_path or install the ONNX Runtime wheel")
    capi = Path(spec.origin).parent / "capi"
    for pattern in ("libonnxruntime.*.dylib", "libonnxruntime.so.*", "onnxruntime.dll"):
        path = next(capi.glob(pattern), None)
        if path:
            return path
    raise RuntimeError("Could not locate the ONNX Runtime library in the Python wheel")


class BatchReason(IntEnum):
    """Why the worker used its latest batch size and wait."""

    FIXED = 0  # max_batch_size and max_wait_us apply.
    LEARNING = 1  # Not enough batches measured yet. No wait.
    SPARSE = 2  # No other window is expected in time. No wait.
    COLLECTING = 3  # More windows are expected within the budget.
    LATE = 4  # Queueing and inference need the whole budget. No wait.


class PoolStats(NamedTuple):
    """Pool state and cumulative window counts since startup.

    Inflight windows await Python notification. Queued windows are the
    subset still waiting for native inference, including batch formation.
    Queue-full rejections never enter the pool. Success and inference
    errors count results delivered to callers still awaiting a score.
    Cancelled counts windows abandoned by their caller, when notification
    arrives, and windows interrupted by closing the pool or losing its worker.
    Running turns false when the worker crashes, callback scheduling fails, or
    one inference takes five seconds. Close the failed pool and create another.
    Batches and windows count notifications received before close.
    The batch fields describe the latest batch. Compare batch_reason with
    BatchReason.
    """

    closed: bool
    running: bool
    inflight: int
    queued: int
    queue_full: int
    succeeded: int
    inference_errors: int
    cancelled: int
    batches: int
    windows: int
    active_streams: int = 0
    accepted: int = 0
    resets: int = 0
    batch_target: int = 8
    batch_wait_us: int = 0
    batch_reason: int = BatchReason.FIXED


class VadPool:
    """One worker per pool, used by any number of calls on one event loop."""

    def __init__(
        self,
        *,
        model_path=None,
        runtime_path=None,
        sample_rate=16000,
        max_batch_size=8,
        max_wait_us=0,
        latency_budget_ms=None,
        use_reader=True,
        telemetry=False,
        backend="onnxruntime",
    ):
        from ._native import NativePool

        self.loop = asyncio.get_running_loop()
        self.sample_rate = sample_rate
        self._window = _window_bytes(sample_rate)
        if not 1 <= max_batch_size <= 8:
            raise ValueError("max_batch_size must be between 1 and 8")
        if not 0 <= max_wait_us < 2**64:
            raise ValueError("max_wait_us must be a non-negative 64-bit integer")
        budget_us = None
        if latency_budget_ms is not None:
            if not 0.001 <= latency_budget_ms <= 32:
                raise ValueError("latency_budget_ms must be up to 32")
            if max_wait_us:
                raise ValueError("Set either latency_budget_ms or max_wait_us")
            budget_us = int(latency_budget_ms * 1000)
        if backend not in ("onnxruntime", "native"):
            raise ValueError('backend must be "onnxruntime" or "native"')
        if backend == "native" and runtime_path is not None:
            raise ValueError("The native backend does not use runtime_path")
        # Native code scores a window faster than a worker thread could take it
        # over and answer. Only a wait for other calls needs that thread.
        self._inline = backend == "native" and not max_wait_us and budget_us is None
        self._loop_thread = threading.get_ident()
        self._tokens = itertools.count()
        self._accepted = self._resets = 0
        self._started_ns = time_ns()
        self._telemetry = telemetry
        self._latency_recorder = None
        self._pending = {}
        self._closed = False
        self._failure = self._watchdog = None
        self._abandon_worker = False
        self.batches = self.windows = 0
        self._succeeded = self._inference_errors = self._cancelled = 0
        if model_path is None:
            if find_spec("pipecat") is None:
                raise RuntimeError("Supply model_path or install the pipecat extra")
            model_path = files("pipecat.audio.vad.data") / "silero_vad.onnx"
        runtime = None if backend == "native" else runtime_path or _runtime()
        config = (
            runtime,
            model_path,
            sample_rate,
            max_batch_size,
            max_wait_us,
            budget_us,
        )
        self._reader = None
        if use_reader and hasattr(NativePool, "fileno"):
            self._native = NativePool(config, None, telemetry)
            fd = self._native.fileno()
            try:
                self.loop.add_reader(fd, self._drain)
            except NotImplementedError:
                self._native.close(_STALL_SECONDS)
            else:
                self._reader = fd
                return
        notify = partial(self.loop.call_soon_threadsafe, self._deliver)
        self._native = NativePool(config, notify, telemetry)

    def _drain(self):
        for result in self._native.drain():
            self._deliver(*result)

    def _deliver(self, tokens, scores, error, timing):
        if timing is not None and not self._closed and not self._failure:
            samples = self._native.delivered(
                timing, self._latency_recorder is not None
            )
        else:
            samples = None
        self._complete(tokens, scores, error)
        if samples is not None:
            self._record(*samples)

    def _record(self, *samples):
        try:
            self._latency_recorder(*samples)
        except Exception as exc:  # noqa: BLE001 - isolate third-party SDK failures
            # A broken SDK must never strand a score or the rest of a drain.
            self._latency_recorder = None
            self.loop.call_exception_handler(
                {"message": "Disabled Koetaba latency recorder", "exception": exc}
            )

    def _histograms(self):
        self._check_loop()
        return self._native.histograms()

    def _register_latency(self, recorder):
        self._check_loop()
        if self._latency_recorder is not None:
            raise RuntimeError("Latency recorder already registered for this pool")
        self._latency_recorder = recorder

    def _complete(self, tokens, scores, error):
        if self._closed or self._failure:
            return  # A callback posted before close can run after shutdown.
        self.batches += 1
        self.windows += len(tokens)
        for i, token in enumerate(tokens):
            future = self._pending.pop(token, None)
            if future is None or future.done():
                self._cancelled += 1
                continue
            if error is None:
                self._succeeded += 1
                future.set_result(scores[i])
            else:
                self._inference_errors += 1
                future.set_exception(InferenceError(error))

    _check_loop = koetaba._check_loop

    def _check_open(self):
        if self._closed or self._failure:
            raise koetaba.PoolClosed(self._failure or "pool closed")

    def _check_worker(self):
        self._watchdog = None
        if not self._pending:
            return
        _, _, running, elapsed = self._native.stats()
        if running and elapsed < _STALL_SECONDS:
            if self._reader is None and self._native.notification_failed():
                self._failure = "the inference callback could not schedule delivery"
                self._interrupt(self._failure)
                return
            self._watch()
            return
        self._abandon_worker = True
        self._failure = (
            f"an inference did not finish within {_STALL_SECONDS} seconds"
            if running
            else "the inference worker stopped"
        )
        self._interrupt(self._failure)

    def _watch(self):
        self._watchdog = self.loop.call_later(koetaba._CHECK_SECONDS, self._check_worker)

    def _interrupt(self, reason):
        self._cancelled += len(self._pending)
        for future in self._pending.values():
            # Cancelling would make a TaskGroup treat an interrupted call as done.
            if not future.done():
                future.set_exception(koetaba.PoolClosed(reason))
        self._pending.clear()

    # SharedVADAnalyzer uses these three and _score. shared.py has them too.
    def _open(self):
        return self._native.open()

    def _reset(self, stream):
        self._resets += 1
        return self._native.open()

    def _discard(self, stream):
        pass  # The last reference frees it.

    def _score_now(self, stream, pcm):
        started = perf_counter()
        score = stream.score(pcm)
        if self._latency_recorder is not None:
            self._record([0.0], perf_counter() - started, 0.0)
        self._accepted += 1
        self.batches += 1
        self.windows += 1
        self._succeeded += 1
        return score

    async def _score(self, stream, pcm):
        self._check_open()
        if self._inline:
            return self._score_now(stream, pcm)
        token = next(self._tokens)
        future = self.loop.create_future()
        stream.submit(token, pcm)
        self._accepted += 1
        self._pending[token] = future
        if self._watchdog is None:
            self._watch()
        return await future

    def analyzer(self, *, params=None):
        """Create a Pipecat analyzer. Requires the pipecat extra."""
        from .pipecat import SharedVADAnalyzer

        return SharedVADAnalyzer(self, params=params)

    def stream(self):
        """Create an independent stream for one call without a framework."""
        return VadStream(self)

    def stats(self) -> PoolStats:
        """Read an immutable snapshot on the pool's event loop."""
        self._check_loop()
        queued, queue_full, running, _ = self._native.stats()
        target, wait_us, reason = self._native.batching()
        return PoolStats(
            closed=self._closed,
            running=running and self._failure is None,
            inflight=len(self._pending),
            queued=queued,
            queue_full=queue_full,
            succeeded=self._succeeded,
            inference_errors=self._inference_errors,
            cancelled=self._cancelled,
            batches=self.batches,
            windows=self.windows,
            active_streams=0 if self._failure else self._native.active_streams(),
            accepted=self._accepted,
            resets=self._resets,
            batch_target=target,
            batch_wait_us=wait_us,
            batch_reason=BatchReason(reason),
        )

    def close(self):
        """Close on the owning event loop. Outstanding scores raise PoolClosed.

        Raises RuntimeError if the worker crashed or does not stop within five
        seconds. The pool is closed in either case.
        """
        if self._closed:
            return
        self._check_loop()
        self._closed = True
        if self._reader is not None:
            self.loop.remove_reader(self._reader)
            self._reader = None
        if self._watchdog is not None:
            self._watchdog.cancel()
            self._watchdog = None
        # Release waiters before joining the native thread, which can fail.
        self._interrupt("pool closed")
        self._latency_recorder = None
        # A failed callback still leaves a live worker that can be joined.
        self._native.close(0 if self._abandon_worker else _STALL_SECONDS)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class VadStream:
    """One Silero history. Drop the stream at hangup and create a new one on join."""

    def __init__(self, pool):
        self._pool = pool
        self._stream = pool._native.open()
        self._windows = 0
        self._lock = asyncio.Lock()

    async def score(self, pcm: bytes) -> float:
        """Return a speech probability for exactly 32 ms of mono PCM16LE.

        That is 1024 bytes at 16 kHz and 512 bytes at 8 kHz.
        """
        _check_window(pcm, self._pool._window)
        self._pool._check_loop()
        async with self._lock:
            if self._stream is None:
                raise StreamClosed("stream closed")
            try:
                if self._pool._inline:
                    self._windows += 1
                    if self._windows % 8 == 0:
                        # Let other calls run during a backlog. Doing this for
                        # each window would cost more than its score.
                        await asyncio.sleep(0)
                return await self._pool._score(self._stream, pcm)
            except asyncio.CancelledError:
                # A submitted window may have advanced the recurrent state.
                self._stream = None
                raise


# Keep the public module path for introspection and pickled statistics.
BatchReason.__module__ = PoolStats.__module__ = "koetaba"
VadPool.__module__ = VadStream.__module__ = "koetaba"
