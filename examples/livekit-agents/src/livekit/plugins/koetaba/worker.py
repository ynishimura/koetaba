"""Serve the SDK Silero model to separate Linux AgentServer jobs."""

import asyncio
import multiprocessing as mp
import os
import selectors
import threading
import time
from contextlib import closing
from pathlib import Path

import numpy as np

from koetaba._wire import (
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

_HELLO_BYTES = _HELLO.pack(_MAGIC, _VERSION, _RATE, _SAMPLES)
_SIZE = _REQUEST.size + _WINDOW
_TIMEOUT = 5
_IDLE = 300
_LIMIT = 64


class _Call:
    """One nonblocking connection, one outstanding request, one model history."""

    def __init__(self, sock, now, admitted):
        self.sock = sock
        self.deadline = now + _TIMEOUT
        self.admitted = admitted
        self.hello = True
        self.model = None
        self.seq = 0
        self.used = 0
        # The v1 header is seven bytes. Start it one byte into the allocation
        # so the native model gets aligned int16 samples without a PCM copy.
        self.buf = memoryview(bytearray(_SIZE + 1))[1:]
        self.pcm = np.ndarray(
            _SAMPLES, dtype="<i2", buffer=self.buf, offset=_REQUEST.size
        )
        self.reply = bytearray(_REPLY.size)

    def read(self, now, vad, stats):
        """Return false to retire the socket. Never block the other calls."""
        if self.used:
            size = self.sock.recv_into(self.buf[self.used :])
        else:
            size = self.sock.recv_into(self.buf)
            if size < _SIZE:
                self.deadline = now + _TIMEOUT
        if not size:
            return False
        self.used += size
        if self.hello:
            if self.used < _HELLO.size:
                return True
            status = _OK if self.admitted else _FULL
            if self.buf[: self.used] != _HELLO_BYTES:
                status = _UNSUPPORTED
            welcome = _WELCOME.pack(_MAGIC, _VERSION, status)
            if self.sock.send(welcome) != len(welcome) or status != _OK:
                return False
            stats["connections"] += 1
            self.hello = False
            self.used = 0
            self.deadline = now + _IDLE
            return True

        if self.used < _REQUEST.size:
            return True
        seq, flags, length = _REQUEST.unpack_from(self.buf)
        if (
            seq != self.seq
            or flags not in (0, _FRESH)
            or length != _WINDOW
            or (self.model is None and not flags)
        ):
            self.sock.send(_REPLY.pack(seq, _UNSUPPORTED, 0))
            return False
        if self.used < _SIZE:
            return True
        # Native predict reads the 512 samples directly from the receive buffer.
        # Its state belongs only to this connection. Retire the stream on error
        # because the SDK does not guarantee rollback of a failed prediction.
        try:
            if self.model is None:
                self.model = vad()
            elif flags:
                self.model.reset()
                stats["resets"] += 1
            start = time.thread_time_ns()
            score = self.model.predict(self.pcm)
            stats["model_cpu_ns"] += time.thread_time_ns() - start
        except RuntimeError:
            stats["errors"] += 1
            return False
        _REPLY.pack_into(self.reply, 0, seq, _OK, score)
        if self.sock.send(self.reply) != _REPLY.size:
            return False
        stats["succeeded"] += 1
        self.used = 0
        self.seq = (seq + 1) % 2**32
        self.deadline = now + _IDLE
        return True


class _Connections:
    """The same admission, timeout and history rules for both transports."""

    def __init__(self):
        from livekit.local_inference import VAD

        self.vad = VAD
        self.calls = set()
        self.available = _LIMIT
        self.counters = {
            "succeeded": 0,
            "errors": 0,
            "model_cpu_ns": 0,
            "connections": 0,
            "resets": 0,
        }

    def stats(self):
        active = sum(c.model is not None for c in self.calls)
        return dict(self.counters, active_streams=active)

    def accept(self, server, now):
        try:
            sock, _ = server.accept()
        except BlockingIOError:
            return None
        # Keep excess handshakes bounded while returning FULL.
        if len(self.calls) >= 2 * _LIMIT:
            sock.close()
            return None
        sock.setblocking(False)
        call = _Call(sock, now, self.available > 0)
        if call.admitted:
            self.available -= 1
        self.calls.add(call)
        return call

    def read(self, call, now):
        try:
            return call.read(now, self.vad, self.counters)
        except OSError:
            return False

    def drop(self, call):
        self.calls.remove(call)
        call.sock.close()
        if call.model is not None:
            call.model.close()
        if call.admitted:
            self.available += 1


class LoopSileroWorker:
    """Serve jobs on the AgentServer loop. One native prediction holds that
    loop until it returns. For isolation use SharedSileroWorker instead.
    """

    def __init__(self, path):
        self.path = Path(path)
        self._server = None

    async def start(self):
        """Call from on_request. All operations stay on the same event loop."""
        if self._server is None:
            from livekit.local_inference import init_vad

            init_vad()
            self._loop = asyncio.get_running_loop()
            self._peers = _Connections()
            server = _listen(self.path)
            try:
                server.setblocking(False)
                self._loop.add_reader(server, self._accept)
            except BaseException:
                _close_listener(server, self.path)
                raise
            self._server = server
            self._timer = self._loop.call_later(1, self._sweep)
        return os.getpid()

    def _accept(self):
        call = self._peers.accept(self._server, time.monotonic())
        if call is not None:
            self._loop.add_reader(call.sock, self._read, call)

    def _read(self, call):
        if not self._peers.read(call, time.monotonic()):
            self._drop(call)

    def _drop(self, call):
        self._loop.remove_reader(call.sock)
        self._peers.drop(call)

    def _sweep(self):
        now = time.monotonic()
        for call in self._peers.calls.copy():
            if call.deadline <= now:
                self._drop(call)
        self._timer = self._loop.call_later(1, self._sweep)

    def stats(self):
        return self._peers.stats()

    async def aclose(self):
        if self._server is not None:
            self._timer.cancel()
            self._loop.remove_reader(self._server)
            for call in self._peers.calls.copy():
                self._drop(call)
            _close_listener(self._server, self.path)
            self._server = None


def _close_listener(server, path):
    with _private(path.parent, lock=True):
        server.close()
        path.unlink(missing_ok=True)


def _run(control, path):
    peers = _Connections()

    def drop(call):
        sel.unregister(call.sock)
        peers.drop(call)

    with closing(control), selectors.DefaultSelector() as sel, _listen(path) as server:
        try:
            server.setblocking(False)
            sel.register(server, selectors.EVENT_READ)
            sel.register(control, selectors.EVENT_READ)
            control.send("ready")
            sweep = time.monotonic() + 1
            while True:
                events = sel.select(1)
                now = time.monotonic()
                for key, _ in events:
                    if key.fileobj is control:
                        try:
                            command = control.recv()
                        except EOFError:
                            return
                        if command != "stats":
                            return
                        control.send(peers.stats())
                    elif key.fileobj is server:
                        call = peers.accept(server, now)
                        if call is not None:
                            sel.register(call.sock, selectors.EVENT_READ, call)
                    elif not peers.read(key.data, now):
                        drop(key.data)
                if now >= sweep:
                    for call in peers.calls.copy():
                        if call.deadline <= now:
                            drop(call)
                    sweep = now + 1
        finally:
            for call in peers.calls.copy():
                drop(call)
            _close_listener(server, path)


class SharedSileroWorker:
    """Own one worker in the AgentServer parent. Start it from on_request.

    This lets AgentServer configure its forkserver and preloads first. Concurrent
    requests share startup. With in_process=True a single thread serves all
    jobs in this parent. Use the default child for process fault isolation.
    """

    def __init__(self, path, *, in_process=False):
        self.path = Path(path)
        self._in_process = in_process
        self._lock = asyncio.Lock()
        self._runner = None

    async def start(self):
        """Start once and return the PID hosting the listener."""
        async with self._lock:
            if self._runner is not None:
                if self._runner.is_alive():
                    return os.getpid() if self._in_process else self._runner.pid
                await self._stop()
            ctx = mp.get_context("forkserver")
            self._control, child = ctx.Pipe()
            factory = threading.Thread if self._in_process else ctx.Process
            runner = factory(target=_run, args=(child, self.path), daemon=True)
            try:
                runner.start()
                self._runner = runner
                # A thread owns this very endpoint. Only a child process
                # receives a separate descriptor via multiprocessing.
                if not self._in_process:
                    child.close()
                if (
                    not await asyncio.to_thread(self._control.poll, 15)
                    or self._control.recv() != "ready"
                ):
                    raise RuntimeError("Silero worker did not start")
            except BaseException:
                if self._runner is None:
                    child.close()
                await self._stop()
                raise
            return os.getpid() if self._in_process else runner.pid

    async def _stop(self):
        self._control.close()
        runner = self._runner
        if runner is None:
            return
        await asyncio.to_thread(runner.join, _TIMEOUT)
        if runner.is_alive():
            if self._in_process:
                raise TimeoutError("Silero thread did not stop")
            runner.kill()
            await asyncio.to_thread(runner.join)
        if not self._in_process:
            runner.close()
        self._runner = None

    async def aclose(self):
        """Call after draining jobs. Any remaining streams will disconnect."""
        async with self._lock:
            if self._runner is not None:
                await self._stop()
