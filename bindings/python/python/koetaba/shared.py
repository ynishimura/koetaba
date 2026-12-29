"""Share one Silero worker between processes on one Linux or macOS host.

The protocol is described in docs/shared-worker.md. See _wire for framing.
"""

import asyncio
import errno
import math
import os
import signal
import socket
import sys
import threading
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from os import PathLike
from pathlib import Path
from typing import TYPE_CHECKING

import koetaba

from . import InferenceError, StreamClosed
from ._wire import (
    _FAILED,
    _FRESH,
    _FULL,
    _HELLO,
    _MAGIC,
    _OK,
    _RATE,
    _REPLY,
    _REQUEST,
    _SAMPLES,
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

__all__ = ["IncompatibleWorker", "RemotePool", "RemoteStream", "serve"]

_TIMEOUT = 5.0


def __getattr__(name):
    if name == "VadPool":
        return koetaba.VadPool
    raise AttributeError(name)


class IncompatibleWorker(RuntimeError):
    """The peer speaks another protocol version or does not serve Koetaba."""


def _check_seconds(**limits):
    for name, seconds in limits.items():
        if not math.isfinite(seconds) or seconds <= 0:
            raise ValueError(f"{name} must be a positive number of seconds")


class _Server:
    def __init__(self, pool, max_clients, idle_timeout, timeout):
        self.pool = pool
        self.max_clients = max_clients
        self.idle_timeout = idle_timeout
        self.timeout = timeout
        self.writers = {}  # by task, including connections being turned away
        self.admitted = set()
        self.busy = set()
        self.stopping = False

    def connect(self, group, reader, writer):
        # Tell some excess clients why, and drop the rest without any work.
        if self.stopping or len(self.writers) >= 2 * self.max_clients:
            writer.transport.abort()
            return
        admit = len(self.admitted) < self.max_clients
        task = group.create_task(self.handle(reader, writer, admit))
        self.writers[task] = writer
        if admit:
            self.admitted.add(task)
        task.add_done_callback(self.disconnect)

    def disconnect(self, task):
        writer = self.writers.pop(task)
        writer.transport.abort()
        self.admitted.discard(task)

    async def handle(self, reader, writer, admit):
        # Stop at the first reply that the client does not read.
        writer.transport.set_write_buffer_limits(high=0)
        try:
            async with asyncio.timeout(self.timeout):
                hello = _HELLO.unpack(await reader.readexactly(_HELLO.size))
                status = _OK if admit else _FULL
                if hello != (_MAGIC, _VERSION, _RATE, _SAMPLES):
                    status = _UNSUPPORTED
                writer.write(_WELCOME.pack(_MAGIC, _VERSION, status))
                await writer.drain()
            if status == _OK:
                await self.score(reader, writer)
        except (asyncio.IncompleteReadError, ConnectionError, TimeoutError):
            pass  # Drop this connection with its history and partial input.

    async def score(self, reader, writer):
        task, stream, expected = asyncio.current_task(), None, 0
        try:
            while not self.stopping:
                async with asyncio.timeout(self.idle_timeout):
                    header = await reader.readexactly(_REQUEST.size)
                sequence, flags, size = _REQUEST.unpack(header)
                async with asyncio.timeout(self.timeout):
                    if flags == _FRESH:
                        stream = self.pool.stream()
                    valid = stream is not None and flags in (0, _FRESH)
                    if not valid or (sequence, size) != (expected, _WINDOW):
                        writer.write(_REPLY.pack(sequence, _UNSUPPORTED, 0))
                        await writer.drain()
                        return
                    pcm = await reader.readexactly(_WINDOW)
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


@asynccontextmanager
async def serve(
    path: str | PathLike[str],
    pool: "koetaba.VadPool",
    *,
    max_clients: int = 64,
    idle_timeout: float = 300.0,
    timeout: float = _TIMEOUT,
) -> AsyncGenerator[None, None]:
    """Accept clients of one pool on a Unix socket until the block ends.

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
            connect, sock=listener, limit=_REQUEST.size + _WINDOW
        )
        try:
            yield
        finally:
            with _private(path.parent, lock=True):
                server.close()
                path.unlink(missing_ok=True)
            state.stop()


class RemotePool:
    """Open streams on the worker that listens at a Unix socket path."""

    def __init__(self, path: str | PathLike[str], *, timeout: float = _TIMEOUT):
        _check_seconds(timeout=timeout)
        self.path = Path(path)
        self.timeout = timeout

    def stream(self) -> "RemoteStream":
        """Create an independent stream for one call. It connects on first use."""
        return RemoteStream(self)

    def analyzer(self, *, params: "VADParams | None" = None) -> "SharedVADAnalyzer":
        """Create a Pipecat analyzer for one call. Requires the pipecat extra."""
        from .pipecat import SharedVADAnalyzer

        return SharedVADAnalyzer(_AnalyzerPool(self), params=params)


class _AnalyzerPool:
    """The part of VadPool that SharedVADAnalyzer uses, over a connection."""

    _closed = _failure = False
    _check_loop = koetaba._check_loop

    def __init__(self, pool):
        self._open = pool.stream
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


class RemoteStream:
    """One Silero history in the shared worker, on a connection of its own."""

    def __init__(self, pool: RemotePool):
        self._pool = pool
        self._lock = asyncio.Lock()
        self._socket = self._pending = self._timer = None
        self._partial = b""
        self._sequence = 0
        self._fresh = True
        self._closed = False

    async def score(self, pcm: bytes) -> float:
        """Return a speech probability for exactly 32 ms of mono 16 kHz PCM16LE.

        QueueFull, InferenceError and PoolClosed leave the stream as it was.
        After StreamClosed the worker may have scored the window. Open a new
        stream and continue with the next audio.
        """
        if not isinstance(pcm, (bytes, bytearray)):
            pcm = memoryview(pcm).cast("B")
        if len(pcm) != _WINDOW:
            raise ValueError("expected 512 PCM16LE samples (1024 bytes)")
        async with self._lock:
            if self._closed:
                raise StreamClosed("stream closed")
            try:
                if self._socket is None:
                    await self._connect()
                sequence, flags = self._sequence, _FRESH if self._fresh else 0
                self._pending = self._loop.create_future()
                self._deadline = self._loop.time() + self._pool.timeout
                packet = _REQUEST.pack(sequence, flags, _WINDOW) + pcm
                del pcm
                try:
                    sent = self._socket.send(packet)
                except BlockingIOError:
                    sent = 0
                if sent < len(packet):
                    reply = await self._finish_write(packet[sent:])
                else:
                    # No need to retain the audio while waiting for inference.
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
                self._close()
                raise StreamClosed("lost the connection to the shared worker") from exc
            finally:
                self._pending = None
            answered, status, score = _REPLY.unpack(reply)
            if answered != sequence or status > _FAILED or not 0 <= score <= 1:
                self._close()
                raise StreamClosed("the shared worker rejected the request")
            self._sequence = (sequence + 1) % 2**32
            if status == _FULL:
                raise koetaba.QueueFull("the shared worker's queue is full")
            if status == _FAILED:
                raise InferenceError("the model failed in the shared worker")
            self._fresh = False
            return score

    async def reset(self) -> None:
        """Start a fresh history on the next window, keeping the v1 connection."""
        async with self._lock:
            if self._closed:
                raise StreamClosed("stream closed")
            self._fresh = True

    async def _connect(self):
        path = self._pool.path
        loop = self._loop = asyncio.get_running_loop()
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.setblocking(False)
        try:
            async with asyncio.timeout(self._pool.timeout):
                with _private(path.parent, lock=False):
                    if path.is_symlink():
                        raise PermissionError(errno.EPERM, "Refused a symbolic link")
                await loop.sock_connect(sock, os.fspath(path))
                await loop.sock_sendall(
                    sock, _HELLO.pack(_MAGIC, _VERSION, _RATE, _SAMPLES)
                )
                welcome = b""
                while len(welcome) < _WELCOME.size:
                    part = await loop.sock_recv(sock, _WELCOME.size - len(welcome))
                    if not part:
                        raise ConnectionError("incomplete worker hello")
                    welcome += part
            magic, version, status = _WELCOME.unpack(welcome)
            if magic != _MAGIC:
                raise IncompatibleWorker(f"{path} is not a Koetaba worker")
            if status == _FULL:
                raise koetaba.QueueFull(
                    "the shared worker has no room for another client"
                )
            if status != _OK:
                raise IncompatibleWorker(
                    f"the worker speaks protocol {version}, this client {_VERSION}. "
                    "Use the same Koetaba version for both"
                )
            loop.add_reader(sock, self._receive)
        except OSError as exc:
            sock.close()
            reason = getattr(exc, "strerror", None) or "it did not answer"
            raise koetaba.PoolClosed(f"no shared worker at {path}: {reason}") from exc
        except BaseException:
            sock.close()
            raise
        self._socket = sock

    def _receive(self):
        # The lock permits one outstanding request. Keep a single reader
        # installed across windows, with no stream buffer on the usual path.
        pending = self._pending
        if pending is None or pending.done():
            self._close()
            return
        try:
            part = self._socket.recv(_REPLY.size - len(self._partial))
        except BlockingIOError:
            return
        except OSError:
            part = b""
        if not part:
            self._close()
            pending.set_exception(
                StreamClosed("lost the connection to the shared worker")
            )
            return
        reply = self._partial + part
        if len(reply) == _REPLY.size:
            self._partial = b""
            pending.set_result(reply)
        else:
            self._partial = reply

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

    def _close(self):
        self._closed = True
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


async def _run(path, runtime, model, max_batch_size, max_wait_us, **limits):
    stop = asyncio.Event()
    for number in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(number, stop.set)
    with koetaba.shared.VadPool(
        runtime_path=runtime,
        model_path=model,
        max_batch_size=max_batch_size,
        max_wait_us=max_wait_us,
    ) as pool:
        # Do not listen before a window has gone through the model.
        await pool.stream().score(bytes(_WINDOW))
        async with serve(path, pool, **limits):
            print(f"Listening on {path}", flush=True)
            await stop.wait()
    print("Stopped", flush=True)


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
