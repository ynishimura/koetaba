"""One local Unix socket per stream. Only the server opens the Silero model."""

import argparse
import asyncio
import math
import os
import signal
import stat
import struct
from contextlib import asynccontextmanager
from pathlib import Path

from koetaba import InferenceError, QueueFull, StreamClosed, VadPool

# Each request is exactly 512 mono PCM16LE samples. One response per request.
_WINDOW = 1024
_REPLY = struct.Struct("!Bf")
_OK, _FULL, _FAILED = range(3)
_MAX_CLIENTS = 64
_READ_TIMEOUT = 30.0
_REPLY_TIMEOUT = 5.0


def _check_directory(path):
    folder = path.parent.lstat()
    if (
        not stat.S_ISDIR(folder.st_mode)
        or folder.st_uid != os.getuid()
        or folder.st_mode & 0o077
    ):
        raise PermissionError("Use a private, non-symlink socket directory (mode 0700)")


def _check_timeout(seconds):
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("Timeouts must be positive finite seconds")


async def _handle(pool, reader, writer, read_timeout, reply_timeout):
    try:
        # A blocked peer should stop us at the first buffered reply.
        writer.transport.set_write_buffer_limits(high=0)
        stream = pool.stream()
        while True:
            async with asyncio.timeout(read_timeout):
                pcm = await reader.readexactly(_WINDOW)
            async with asyncio.timeout(reply_timeout):
                try:
                    response = _REPLY.pack(_OK, await stream.score(pcm))
                except QueueFull:
                    response = _REPLY.pack(_FULL, 0)
                except InferenceError:
                    response = _REPLY.pack(_FAILED, 0)
                writer.write(response)
                await writer.drain()
    except (asyncio.IncompleteReadError, ConnectionError, TimeoutError):
        pass  # Discard this connection's history and partial input.
    finally:
        writer.transport.abort()


@asynccontextmanager
async def serve(
    path,
    pool,
    *,
    max_clients=_MAX_CLIENTS,
    read_timeout=_READ_TIMEOUT,
    reply_timeout=_REPLY_TIMEOUT,
):
    """Serve one pool inside a private directory owned by the current user."""
    path = Path(path)
    if not isinstance(max_clients, int) or max_clients < 1:
        raise ValueError("max_clients must be a positive integer")
    _check_timeout(read_timeout)
    _check_timeout(reply_timeout)
    _check_directory(path)
    if path.exists(follow_symlinks=False):
        raise FileExistsError(path)
    active = set()
    async with asyncio.TaskGroup() as clients:

        def connect(reader, writer):
            if len(active) >= max_clients:
                writer.transport.abort()
                return
            task = clients.create_task(
                _handle(pool, reader, writer, read_timeout, reply_timeout)
            )
            active.add(task)
            task.add_done_callback(active.discard)

        server = await asyncio.start_unix_server(connect, path=path, limit=_WINDOW)
        try:
            yield
        finally:
            server.close()
            server.abort_clients()
            for task in active:
                task.cancel()
            await server.wait_closed()


class RemotePool:
    """A client-side stream factory, suitable for KoetabaVAD."""

    def __init__(self, path, *, timeout=_REPLY_TIMEOUT):
        _check_timeout(timeout)
        self.path = Path(path)
        self.timeout = timeout

    def stream(self):
        return RemoteStream(self.path, self.timeout)


class RemoteStream:
    def __init__(self, path, timeout=_REPLY_TIMEOUT):
        self._path = Path(path)
        self._timeout = timeout
        self._lock = asyncio.Lock()
        self._writer = None
        self._closed = False

    async def score(self, pcm):
        pcm = memoryview(pcm).cast("B")
        if len(pcm) != _WINDOW:
            raise ValueError("Expected 512 PCM16LE samples")
        async with self._lock:
            if self._closed:
                raise StreamClosed(
                    "Open a fresh stream after disconnect or cancellation"
                )
            try:
                async with asyncio.timeout(self._timeout):
                    if self._writer is None:
                        _check_directory(self._path)
                        if self._path.is_symlink():
                            raise PermissionError("Refusing a symlinked socket")
                        self._reader, self._writer = await asyncio.open_unix_connection(
                            self._path
                        )
                    self._writer.write(pcm)
                    await self._writer.drain()
                    reply = await self._reader.readexactly(_REPLY.size)
            except asyncio.CancelledError:
                self._close()
                raise
            except (OSError, asyncio.IncompleteReadError) as exc:
                # Never retry a window automatically. The worker may have scored it.
                self._close()
                raise StreamClosed(
                    f"Shared worker unavailable at {self._path}"
                ) from exc
            status, score = _REPLY.unpack(reply)
            if status == _FULL:
                raise QueueFull("Shared worker queue full")
            if status == _FAILED:
                raise InferenceError("Shared worker inference failed")
            if status != _OK or not 0 <= score <= 1:
                self._close()
                raise StreamClosed("Invalid worker response")
            return score

    def _close(self):
        self._closed = True
        if self._writer is not None:
            self._writer.transport.abort()

    async def aclose(self):
        async with self._lock:
            self._close()
            if self._writer is not None:
                try:
                    await self._writer.wait_closed()
                except ConnectionError:
                    pass


async def main(socket, **limits):
    stop = asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
    with VadPool(
        runtime_path=os.environ["ORT_LIBRARY"], model_path=os.environ["SILERO_MODEL"]
    ) as pool:
        async with serve(socket, pool, **limits):
            print(f"Listening on {socket}", flush=True)
            await stop.wait()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("socket", type=Path)
    parser.add_argument("--max-clients", type=int, default=_MAX_CLIENTS)
    parser.add_argument("--read-timeout", type=float, default=_READ_TIMEOUT)
    parser.add_argument("--reply-timeout", type=float, default=_REPLY_TIMEOUT)
    try:
        asyncio.run(main(**vars(parser.parse_args())))
    except KeyboardInterrupt:
        pass
