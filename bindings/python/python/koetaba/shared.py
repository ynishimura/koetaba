"""Share one Silero worker between processes on one Linux or macOS host.

The protocol is described in docs/shared-worker.md. Change _VERSION with it.
"""

import asyncio
import errno
import math
import os
import signal
import socket
import stat
import struct
import sys
import threading
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, contextmanager
from os import PathLike
from pathlib import Path
from typing import TYPE_CHECKING

from . import InferenceError, PoolClosed, QueueFull, StreamClosed, VadPool

if sys.platform == "win32":
    raise ImportError("koetaba.shared needs Linux or macOS")

import fcntl

if TYPE_CHECKING:
    from pipecat.audio.vad.vad_analyzer import VADParams

    from .pipecat import SharedVADAnalyzer

__all__ = ["IncompatibleWorker", "RemotePool", "RemoteStream", "serve"]

_MAGIC = b"KOETABA\0"
_VERSION = 1
_RATE, _SAMPLES = 16000, 512
_WINDOW = _SAMPLES * 2
_HELLO = struct.Struct("!8sHIH")  # magic, version, sample rate, samples per window
_WELCOME = struct.Struct("!8sHB")  # magic, version, status
_REQUEST = struct.Struct("!IBH")  # sequence, flags, size of the PCM that follows
_REPLY = struct.Struct("!IBf")  # sequence, status, score
_FRESH = 1  # Forget earlier audio before this window.
_OK, _FULL, _FAILED, _UNSUPPORTED = range(4)
_TIMEOUT = 5.0


class IncompatibleWorker(RuntimeError):
    """The peer speaks another protocol version or does not serve Koetaba."""


@contextmanager
def _private(folder, *, lock):
    """Check that no other user can enter a directory, and lock it if asked."""
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PermissionError(
                errno.EPERM, "Use a socket directory of your own with mode 0700"
            )
        if lock:  # against another worker that starts or stops
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _remove_stale(path):
    """Remove the socket of a worker that did not stop cleanly."""
    try:
        if not stat.S_ISSOCK(path.lstat().st_mode):
            raise FileExistsError(errno.EEXIST, "Not a socket", str(path))
    except FileNotFoundError:
        return
    with socket.socket(socket.AF_UNIX) as probe:
        probe.settimeout(1)
        try:
            probe.connect(str(path))
        except ConnectionRefusedError:
            path.unlink()
            return
        except (BlockingIOError, TimeoutError):
            pass  # It has more connections waiting than it accepts.
    raise FileExistsError(errno.EEXIST, "A worker already listens here", str(path))


def _listen(path):
    with _private(path.parent, lock=True):
        _remove_stale(path)
        server = socket.socket(socket.AF_UNIX)
        try:
            server.bind(str(path))
            server.listen(128)
        except OSError:
            server.close()
            raise
        return server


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
        except QueueFull:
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
    pool: VadPool,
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
    _check_loop = VadPool._check_loop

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
        self._reader = self._writer = None
        self._sequence = 0
        self._fresh = True
        self._closed = False

    async def score(self, pcm: bytes) -> float:
        """Return a speech probability for exactly 32 ms of mono 16 kHz PCM16LE.

        QueueFull, InferenceError and PoolClosed leave the stream as it was.
        After StreamClosed the worker may have scored the window. Open a new
        stream and continue with the next audio.
        """
        pcm = memoryview(pcm).cast("B")
        if len(pcm) != _WINDOW:
            raise ValueError("expected 512 PCM16LE samples (1024 bytes)")
        async with self._lock:
            if self._closed:
                raise StreamClosed("stream closed")
            try:
                if self._writer is None:
                    await self._connect()
                return await self._exchange(pcm)
            except asyncio.CancelledError:
                self._close()
                raise

    async def _connect(self):
        path = self._pool.path
        writer = None
        try:
            async with asyncio.timeout(self._pool.timeout):
                with _private(path.parent, lock=False):
                    if path.is_symlink():
                        raise PermissionError(errno.EPERM, "Refused a symbolic link")
                reader, writer = await asyncio.open_unix_connection(path)
                writer.write(_HELLO.pack(_MAGIC, _VERSION, _RATE, _SAMPLES))
                welcome = await reader.readexactly(_WELCOME.size)
            magic, version, status = _WELCOME.unpack(welcome)
            if magic != _MAGIC:
                raise IncompatibleWorker(f"{path} is not a Koetaba worker")
            if status == _FULL:
                raise QueueFull("the shared worker has no room for another client")
            if status != _OK:
                raise IncompatibleWorker(
                    f"the worker speaks protocol {version}, this client {_VERSION}. "
                    "Use the same Koetaba version for both"
                )
        except (OSError, asyncio.IncompleteReadError) as exc:
            if writer is not None:
                writer.transport.abort()
            reason = getattr(exc, "strerror", None) or "it did not answer"
            raise PoolClosed(f"no shared worker at {path}: {reason}") from exc
        except BaseException:
            if writer is not None:
                writer.transport.abort()
            raise
        self._reader, self._writer = reader, writer

    async def _exchange(self, pcm):
        sequence, flags = self._sequence, _FRESH if self._fresh else 0
        try:
            async with asyncio.timeout(self._pool.timeout):
                self._writer.write(_REQUEST.pack(sequence, flags, len(pcm)))
                self._writer.write(pcm)
                reply = await self._reader.readexactly(_REPLY.size)
        except (OSError, asyncio.IncompleteReadError) as exc:
            # Never send the window again. The worker may have scored it.
            self._close()
            raise StreamClosed("lost the connection to the shared worker") from exc
        answered, status, score = _REPLY.unpack(reply)
        if answered != sequence or status > _FAILED or not 0 <= score <= 1:
            self._close()
            raise StreamClosed("the shared worker rejected the request")
        self._sequence = (sequence + 1) % 2**32
        if status == _FULL:
            raise QueueFull("the shared worker's queue is full")
        if status == _FAILED:
            raise InferenceError("the model failed in the shared worker")
        self._fresh = False
        return score

    def _close(self):
        self._closed = True
        if self._writer is not None:
            self._writer.transport.abort()

    async def aclose(self) -> None:
        """Disconnect. The worker forgets this call."""
        async with self._lock:
            self._close()


async def _run(path, runtime, model, max_batch_size, max_wait_us, **limits):
    stop = asyncio.Event()
    for number in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(number, stop.set)
    with VadPool(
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


def main(path, **options):
    status = 0
    try:
        asyncio.run(_run(path, **options))
    except* (ImportError, OSError, RuntimeError, ValueError) as failed:
        errors = failed.exceptions
        while isinstance(errors[0], BaseExceptionGroup):
            errors = errors[0].exceptions
        print(f"Koetaba worker failed: {errors[0]}", file=sys.stderr)
        status = 1
    return status
