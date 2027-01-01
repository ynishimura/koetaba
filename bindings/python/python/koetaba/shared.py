"""Share one Silero worker between processes on one Linux or macOS host.

The protocol is described in docs/shared-worker.md. See _wire for framing.
"""

import asyncio
import errno
import json
import math
import os
import signal
import socket
import struct
import sys
import threading
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from os import PathLike
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

import koetaba

from . import InferenceError, StreamClosed, _check_window, _window_bytes
from ._wire import (
    _FAILED,
    _FRESH,
    _FULL,
    _HELLO,
    _MAGIC,
    _OK,
    _PAIR_VERSION,
    _REPLY,
    _REQUEST,
    _UNSUPPORTED,
    _VERSION,
    _WELCOME,
    _WINDOW,
    _listen,
    _private,
)

if TYPE_CHECKING:
    from pipecat.audio.vad.vad_analyzer import VADParams

    from .pipecat import SharedVADAnalyzer

__all__ = ["IncompatibleWorker", "RemotePool", "RemoteStream", "WorkerStats", "serve"]

_SIZE = struct.Struct("!H")  # size of the statistics that follow
_PCM_TYPES = (bytes, bytearray)
_SINGLE = object()
_SINGLE_REQUESTS = {
    size: struct.Struct(f"{_REQUEST.format}{size}s") for size in (_WINDOW // 2, _WINDOW)
}
_PAIR_REQUEST = struct.Struct(f"{_REQUEST.format}{_WINDOW}s{_WINDOW}s")
_PAIR_REPLY = struct.Struct("!IBfIBf")  # Two consecutive _REPLY records.
_READ_LIMIT = _PAIR_REPLY.size + 1
_TIMEOUT = 5.0
_LOST = "lost the connection to the shared worker"


def __getattr__(name):
    if name == "VadPool":
        return koetaba.VadPool
    raise AttributeError(name)


class WorkerStats(NamedTuple):
    """Load of a shared worker, and why connections ended since it started.

    Refused connections found the worker full. Idle ones sent no audio in time.
    Stalled ones stopped in the middle of a message, waited too long for a
    score or did not read it. Rejected ones sent a request that the worker does
    not support. Clients that disconnect by themselves are not counted.
    """

    clients: int
    max_clients: int
    refused: int
    idle: int
    stalled: int
    rejected: int
    pool: "koetaba.PoolStats"


class IncompatibleWorker(RuntimeError):
    """The peer speaks another protocol version or does not serve Koetaba."""


def _check_seconds(**limits):
    for name, seconds in limits.items():
        if not math.isfinite(seconds) or seconds <= 0:
            raise ValueError(f"{name} must be a positive number of seconds")


class _Server:
    def __init__(self, pool, max_clients, idle_timeout, timeout):
        self.pool = pool
        self.window = _window_bytes(pool.sample_rate)
        self.max_clients = max_clients
        self.idle_timeout = idle_timeout
        self.timeout = timeout
        self.writers = {}  # by task, including connections without a place
        self.admitted = set()
        self.busy = set()
        self.stopping = False
        self.refused = self.idle = self.stalled = self.rejected = 0

    def stats(self):
        """Read a snapshot on the event loop that serves the clients."""
        return WorkerStats(
            clients=len(self.admitted),
            max_clients=self.max_clients,
            refused=self.refused,
            idle=self.idle,
            stalled=self.stalled,
            rejected=self.rejected,
            pool=self.pool.stats(),
        )

    def connect(self, group, reader, writer):
        # Tell some excess clients why, and drop the rest without any work.
        if self.stopping or len(self.writers) >= 2 * self.max_clients:
            self.refused += not self.stopping
            writer.transport.abort()
            return
        task = group.create_task(self.handle(reader, writer))
        self.writers[task] = writer
        task.add_done_callback(self.disconnect)

    def disconnect(self, task):
        writer = self.writers.pop(task)
        writer.transport.abort()
        self.admitted.discard(task)

    def admit(self, hello):
        """Give a new call a place, or say why not."""
        if hello != (_MAGIC, _VERSION, self.pool.sample_rate, self.window // 2):
            self.rejected += 1
            return _UNSUPPORTED
        if len(self.admitted) >= self.max_clients:
            self.refused += 1
            return _FULL
        self.admitted.add(asyncio.current_task())
        return _OK

    async def handle(self, reader, writer):
        # Stop at the first reply that the client does not read.
        writer.transport.set_write_buffer_limits(high=0)
        try:
            async with asyncio.timeout(self.timeout):
                hello = _HELLO.unpack(await reader.readexactly(_HELLO.size))
                if hello == (_MAGIC, _VERSION, 0, 0):
                    writer.write(_WELCOME.pack(_MAGIC, _VERSION, _OK))
                    writer.write(_encode(self.stats()))
                    await writer.drain()
                    return
                status = self.admit(hello)
                writer.write(_WELCOME.pack(_MAGIC, _VERSION, status))
                await writer.drain()
            if status == _OK:
                await self.score(reader, writer)
        except TimeoutError:
            self.stalled += 1
        except (asyncio.IncompleteReadError, ConnectionError):
            pass  # The client left. Drop its history and partial input.

    async def score(self, reader, writer):
        task, stream, expected = asyncio.current_task(), None, 0
        try:
            while not self.stopping:
                try:
                    async with asyncio.timeout(self.idle_timeout):
                        header = await reader.readexactly(_REQUEST.size)
                except TimeoutError:
                    self.idle += 1
                    return
                sequence, flags, size = _REQUEST.unpack(header)
                async with asyncio.timeout(self.timeout):
                    if flags == _FRESH:
                        stream = self.pool.stream()
                    valid = stream is not None and flags in (0, _FRESH)
                    if not valid or (sequence, size) != (expected, self.window):
                        self.rejected += 1
                        writer.write(_REPLY.pack(sequence, _UNSUPPORTED, 0))
                        await writer.drain()
                        return
                    pcm = await reader.readexactly(self.window)
                    self.busy.add(task)
                    status, score = await self.infer(stream, pcm)
                    writer.write(_REPLY.pack(sequence, status, score))
                    await writer.drain()
                    self.busy.discard(task)
                expected = (expected + 1) % 2**32
        finally:
            self.busy.discard(task)
            stream = None  # A traceback can keep this frame until the next GC.

    async def infer(self, stream, pcm):
        try:
            return _OK, await stream.score(pcm)
        except koetaba.QueueFull:
            return _FULL, 0
        except InferenceError:
            return _FAILED, 0

    def stop(self):
        """Let accepted windows finish within the timeout and drop the rest."""
        self.stopping = True
        for task, writer in self.writers.items():
            if task not in self.busy:
                writer.transport.abort()
                task.cancel()


def _encode(stats):
    data = json.dumps(stats._replace(pool=stats.pool._asdict())._asdict()).encode()
    return _SIZE.pack(len(data)) + data


@asynccontextmanager
async def serve(
    path: str | PathLike[str],
    pool: "koetaba.VadPool",
    *,
    max_clients: int = 64,
    idle_timeout: float = 300.0,
    timeout: float = _TIMEOUT,
) -> AsyncGenerator[_Server, None]:
    """Accept clients of one pool on a Unix socket until the block ends.

    The block receives an object whose stats() returns WorkerStats.

    The socket's directory must belong to this user and have mode 0700. If the
    pool stops working, the block is cancelled and an ExceptionGroup with
    PoolClosed leaves it. Restart the process then.
    """
    path = Path(path)
    if not isinstance(max_clients, int) or max_clients < 1:
        raise ValueError("max_clients must be a positive integer")
    _check_seconds(idle_timeout=idle_timeout, timeout=timeout)
    state = _Server(pool, max_clients, idle_timeout, timeout)
    listener = _listen(path)
    async with asyncio.TaskGroup() as group:

        def connect(reader, writer):
            state.connect(group, reader, writer)

        server = await asyncio.start_unix_server(
            connect, sock=listener, limit=_REQUEST.size + state.window
        )
        try:
            yield state
        finally:
            with _private(path.parent, lock=True):
                server.close()
                path.unlink(missing_ok=True)
            state.stop()


async def _read_exactly(loop, sock, size):
    data = bytearray()
    while len(data) < size:
        part = await loop.sock_recv(sock, size - len(data))
        if not part:
            raise ConnectionError("incomplete worker response")
        data.extend(part)
    return data


async def _connect(pool, rate, samples):
    """Use the same handshake for audio streams and status requests."""
    path = pool.path
    loop = asyncio.get_running_loop()
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.setblocking(False)
    try:
        async with asyncio.timeout(pool.timeout):
            with _private(path.parent, lock=False):
                if path.is_symlink():
                    raise PermissionError(errno.EPERM, "Refused a symbolic link")
            await loop.sock_connect(sock, os.fspath(path))
            await loop.sock_sendall(
                sock, _HELLO.pack(_MAGIC, pool._version, rate, samples)
            )
            welcome = await _read_exactly(loop, sock, _WELCOME.size)
        magic, version, status = _WELCOME.unpack(welcome)
        if magic != _MAGIC:
            raise IncompatibleWorker(f"{path} is not a Koetaba worker")
        if version != pool._version:
            raise IncompatibleWorker(
                f"the worker speaks protocol {version}, this client {pool._version}. "
                "Use the same Koetaba version and pairing mode for both"
            )
        if status == _FULL:
            raise koetaba.QueueFull("the shared worker has no room for another client")
        if status != _OK:
            raise IncompatibleWorker(
                f"the worker's pool does not score audio at {rate} Hz"
            )
    except OSError as exc:
        sock.close()
        reason = getattr(exc, "strerror", None) or "it did not answer"
        raise koetaba.PoolClosed(f"no shared worker at {path}: {reason}") from exc
    except BaseException:
        sock.close()
        raise
    return sock


class RemotePool:
    """Open streams on the worker that listens at a Unix socket path."""

    def __init__(
        self,
        path: str | PathLike[str],
        *,
        sample_rate: int = 16000,
        timeout: float = _TIMEOUT,
        paired: bool = False,
    ):
        _check_seconds(timeout=timeout)
        if paired and sample_rate != 16000:
            raise ValueError("paired SDK requests require 16000 Hz")
        self._version = _PAIR_VERSION if paired else _VERSION
        self._window = _window_bytes(sample_rate)
        self.sample_rate = sample_rate
        self.path = Path(path)
        self.timeout = timeout

    def stream(self) -> "RemoteStream":
        """Create an independent stream for one call. It connects on first use."""
        return RemoteStream(self)

    async def stats(self) -> WorkerStats:
        """Ask the worker how loaded it is. This works when it is full, too."""
        loop = asyncio.get_running_loop()
        sock = await _connect(self, 0, 0)
        try:
            async with asyncio.timeout(self.timeout):
                size = _SIZE.unpack(await _read_exactly(loop, sock, _SIZE.size))[0]
                fields = json.loads(await _read_exactly(loop, sock, size))
        except OSError as exc:
            raise koetaba.PoolClosed(
                f"no answer from the worker at {self.path}"
            ) from exc
        finally:
            sock.close()
        return WorkerStats(**fields | {"pool": koetaba.PoolStats(**fields["pool"])})

    def analyzer(self, *, params: "VADParams | None" = None) -> "SharedVADAnalyzer":
        """Create a Pipecat analyzer for one call. Requires the pipecat extra."""
        from .pipecat import SharedVADAnalyzer

        return SharedVADAnalyzer(_AnalyzerPool(self), params=params)


class _AnalyzerPool:
    """The part of VadPool that SharedVADAnalyzer uses, over a connection."""

    _closed = _failure = _inline = False
    _check_loop = koetaba._check_loop

    def __init__(self, pool):
        self._open = pool.stream
        self.sample_rate, self._window = pool.sample_rate, pool._window
        self.loop = asyncio.get_running_loop()
        self._loop_thread = threading.get_ident()

    def _check_open(self):
        pass  # A score tells whether the worker still runs.

    def _reset(self, stream):
        stream._fresh = True
        return stream

    def _discard(self, stream):
        stream._close()

    async def _score(self, stream, pcm):
        return await stream.score(pcm)


def _pack_views(sequence, flags, size, pcm, second):
    # Struct's 's' cannot pack a view. Join typed inputs directly instead
    # of first copying each window into a temporary bytes object.
    pcm = memoryview(pcm).cast("B")
    _check_window(pcm, size)
    if second is _SINGLE:
        return _REQUEST.pack(sequence, flags, size) + pcm
    second = memoryview(second).cast("B")
    _check_window(second, size)
    return b"".join((_REQUEST.pack(sequence, flags, 2 * size), pcm, second))


class RemoteStream:
    """One Silero history in the shared worker, on a connection of its own."""

    def __init__(self, pool: RemotePool):
        self._pool = pool
        self._lock = asyncio.Lock()
        self._socket = self._pending = self._timer = None
        self._partial = b""
        self._sequence = 0
        self._fresh = True
        self._closed = ""  # or the reason

    async def score(self, pcm: bytes) -> float:
        """Return a speech probability for exactly 32 ms of mono PCM16LE.

        That is 1024 bytes at 16 kHz and 512 bytes at 8 kHz.

        QueueFull, InferenceError and PoolClosed leave the stream as it was.
        After StreamClosed the worker may have scored the window. Open a new
        stream and continue with the next audio.
        """
        return await self._score(pcm)

    async def score_pair(self, first: bytes, second: bytes) -> tuple[float, float]:
        """Score two consecutive 16 kHz windows already available to a paired SDK client."""
        if self._pool._version != _PAIR_VERSION:
            raise ValueError("score_pair requires RemotePool(paired=True)")
        return await self._score(first, second)

    async def _score(self, pcm, second=_SINGLE):
        # Keep cancellation while waiting for a turn outside the active request.
        await self._lock.acquire()
        try:
            if self._closed:
                raise StreamClosed(self._closed)
            # Validate after waiting and pack before yielding again. A queued
            # bytearray can resize, and struct's 's' silently pads or truncates.
            sequence, flags = self._sequence, _FRESH if self._fresh else 0
            size = self._pool._window
            single = second is _SINGLE
            self._reply_size = _REPLY.size if single else _PAIR_REPLY.size
            if not isinstance(pcm, _PCM_TYPES) or (
                not single and not isinstance(second, _PCM_TYPES)
            ):
                packet = _pack_views(sequence, flags, size, pcm, second)
            elif single:
                _check_window(pcm, size)
                packet = _SINGLE_REQUESTS[size].pack(sequence, flags, size, pcm)
            else:
                _check_window(pcm, size)
                _check_window(second, size)
                packet = _PAIR_REQUEST.pack(sequence, flags, 2 * size, pcm, second)
            del pcm, second
            try:
                if self._socket is None:
                    await self._connect()
                self._pending = self._loop.create_future()
                self._deadline = self._loop.time() + self._pool.timeout
                try:
                    sent = self._socket.send(packet)
                except BlockingIOError:
                    sent = 0
                if sent < len(packet):
                    reply = await self._finish_write(packet[sent:])
                else:
                    # Drop the encoded packet while waiting for inference.
                    del packet
                    if self._timer is None:
                        self._timer = self._loop.call_at(self._deadline, self._expire)
                    reply = await self._pending
            except asyncio.CancelledError:
                self._close()
                raise
            except OSError as exc:
                if self._pending is None:
                    raise  # Opening the socket failed before sending a request.
                # Never send the window again. The worker may have scored it.
                self._close(_LOST)
                raise StreamClosed(_LOST) from exc
            finally:
                self._pending = None
            if not single:
                # Validate both replies before committing either window.
                a, status, first, b, next_status, second = _PAIR_REPLY.unpack(reply)
                if (
                    a != sequence
                    or b != (sequence + 1) % 2**32
                    or status != _OK
                    or next_status != _OK
                    or not 0 <= first <= 1
                    or not 0 <= second <= 1
                ):
                    self._close()
                    raise StreamClosed("the shared worker rejected the pair")
                self._sequence = (b + 1) % 2**32
                self._fresh = False
                return first, second

            answered, status, score = _REPLY.unpack(reply)
            if (
                answered != sequence
                or status > _FAILED
                or (status != _OK and self._pool._version == _PAIR_VERSION)
                or not 0 <= score <= 1
            ):
                self._close()
                raise StreamClosed("the shared worker rejected the request")
            self._sequence = (answered + 1) % 2**32
            if status == _FULL:
                raise koetaba.QueueFull("the shared worker's queue is full")
            if status == _FAILED:
                raise InferenceError("the model failed in the shared worker")
            self._fresh = False
            return score
        finally:
            self._lock.release()

    async def reset(self) -> None:
        """Start a fresh history on the next window, keeping the connection."""
        async with self._lock:
            if self._closed:
                raise StreamClosed(self._closed)
            self._fresh = True

    async def _connect(self):
        self._loop = asyncio.get_running_loop()
        sock = await _connect(
            self._pool, self._pool.sample_rate, self._pool._window // 2
        )
        try:
            self._loop.add_reader(sock, self._receive)
        except BaseException:
            sock.close()
            raise
        self._socket = sock

    def _receive(self):
        # Only one request is outstanding. Read up to one byte beyond the
        # largest reply so trailing data cannot become the next score.
        pending = self._pending
        if pending is None or pending.done():
            self._close(_LOST)
            return
        try:
            part = self._socket.recv(_READ_LIMIT)
        except BlockingIOError:
            return
        except OSError:
            part = b""
        if self._partial and part:
            part = self._partial + part
            self._partial = b""
        if len(part) == self._reply_size:
            pending.set_result(part)
        elif 0 < len(part) < self._reply_size:
            self._partial = part
        else:
            self._close(_LOST)
            pending.set_exception(StreamClosed(_LOST))

    def _expire(self):
        # Keep at most one timer. A later request may have replaced the one
        # that armed it. Idle connections need no client-side wakeups.
        self._timer = None
        pending = self._pending
        if pending is None or pending.done():
            return
        if self._loop.time() < self._deadline:
            self._timer = self._loop.call_at(self._deadline, self._expire)
        else:
            pending.set_exception(TimeoutError())

    async def _finish_write(self, remaining):
        # A partial write needs a deadline while waiting for writability.
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        async with asyncio.timeout_at(self._deadline):
            await self._loop.sock_sendall(self._socket, remaining)
            return await self._pending

    def _close(self, reason="stream closed"):
        self._closed = self._closed or reason
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if self._socket is not None:
            self._loop.remove_reader(self._socket)
            self._socket.close()
            self._socket = None

    async def aclose(self) -> None:
        """Disconnect. The worker forgets this call."""
        async with self._lock:
            self._close()


async def _run(
    path,
    runtime,
    model,
    sample_rate,
    max_batch_size,
    max_wait_us,
    latency_budget_ms=None,
    backend="onnxruntime",
    **limits,
):
    stop = asyncio.Event()
    for number in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(number, stop.set)
    with koetaba.shared.VadPool(
        runtime_path=runtime,
        model_path=model,
        sample_rate=sample_rate,
        max_batch_size=max_batch_size,
        max_wait_us=max_wait_us,
        latency_budget_ms=latency_budget_ms,
        backend=backend,
    ) as pool:
        # Do not listen before a window has gone through the model.
        await pool.stream().score(bytes(pool._window))
        async with serve(path, pool, **limits):
            print(f"Listening on {path}", flush=True)
            await stop.wait()
    print("Stopped", flush=True)


def status(path, as_json):
    """Print the load of a worker. Return 1 unless it can score windows."""
    try:
        stats = asyncio.run(RemotePool(path).stats())
    except (ValueError, RuntimeError) as failed:
        print(failed, file=sys.stderr)
        return 1
    if as_json:
        print(_encode(stats)[_SIZE.size :].decode())
    else:
        state = "ready" if stats.pool.running else "stopped"
        print(
            f"{state}  {stats.clients} of {stats.max_clients} calls, "
            f"{stats.pool.queued} windows waiting"
        )
        print(
            f"since the start  {stats.pool.succeeded} windows scored, "
            f"{stats.pool.queue_full} refused by a full queue. "
            f"Connections: {stats.refused} refused, {stats.idle} idle, "
            f"{stats.stalled} stalled, {stats.rejected} rejected"
        )
    return int(not stats.pool.running)


def main(path, *, use_uvloop=False, **options):
    status = 0
    try:
        run = asyncio.run
        if use_uvloop:
            try:
                import uvloop
            except ModuleNotFoundError:
                raise RuntimeError("Install uvloop to use --uvloop") from None
            run = uvloop.run
        run(_run(path, **options))
    except* (ImportError, OSError, RuntimeError, ValueError) as failed:
        errors = failed.exceptions
        while isinstance(errors[0], BaseExceptionGroup):
            errors = errors[0].exceptions
        print(f"Koetaba worker failed: {errors[0]}", file=sys.stderr)
        status = 1
    return status
