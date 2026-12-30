"""Serve the SDK Silero model to separate Linux AgentServer jobs."""

import asyncio
import multiprocessing as mp
import os
import select
import struct
import threading
import time
from contextlib import closing, nullcontext
from pathlib import Path

import numpy as np

from koetaba import _wire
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
# Older koetaba wheels only have the original single-window client.
_PAIR_HELLO = (
    _HELLO.pack(_MAGIC, _wire._PAIR_VERSION, _RATE, _SAMPLES)
    if hasattr(_wire, "_PAIR_VERSION")
    else None
)
_SIZE = _REQUEST.size + _WINDOW
_PAIR_SIZE = _SIZE + _WINDOW
_PAIR_REPLY = struct.Struct("!IBfIBf")  # Two consecutive _REPLY records.
_TIMEOUT = 5
_IDLE = 300
_LIMIT = 64


class _Call:
    """One nonblocking connection, one outstanding request, one model history."""

    def __init__(self, sock, now, admitted):
        self.sock = sock
        self.deadline = now + _TIMEOUT
        self.admitted = admitted
        self.version = None
        self.model = None
        self.seq = 0
        self.used = 0
        # Detect trailing data, but wait for admission before allocating audio.
        self.buf = memoryview(bytearray(_HELLO.size + 1))

    def _welcome(self, used, now, stats):
        if used < _HELLO.size:
            self.used = used
            return True
        status = _OK if self.admitted else _FULL
        hello = self.buf[:used]
        version = _VERSION
        if hello == _PAIR_HELLO:
            version = _wire._PAIR_VERSION
        elif hello != _HELLO_BYTES:
            status = _UNSUPPORTED
        welcome = _WELCOME.pack(_MAGIC, version, status)
        if self.sock.send(welcome) != len(welcome) or status != _OK:
            return False
        self.version = version
        self.reply = bytearray(_REPLY.size)
        # Both versions use a seven-byte header. Start it one byte into the allocation
        # so the native model gets aligned int16 samples without a PCM copy.
        size = _SIZE if version == _VERSION else _PAIR_SIZE
        self.buf = memoryview(bytearray(size + 1))[1:]
        self.pcm = np.ndarray(
            _SAMPLES, dtype="<i2", buffer=self.buf, offset=_REQUEST.size
        )
        if size == _PAIR_SIZE:
            self.second = np.ndarray(
                _SAMPLES, dtype="<i2", buffer=self.buf, offset=_SIZE
            )
            self.pair_reply = bytearray(_PAIR_REPLY.size)
        stats["connections"] += 1
        self.used = 0
        self.deadline = now + _IDLE
        return True

    def _partial(self, used, now):
        if not self.used:
            self.deadline = now + _TIMEOUT
        self.used = used
        return True

    def read(self, now, vad, stats):
        """Return false to retire the socket. Never block the other calls."""
        if self.used:
            size = self.sock.recv_into(self.buf[self.used :])
            if not size:
                return False
            size += self.used
        else:
            size = self.sock.recv_into(self.buf)
            if not size:
                return False
        if self.version is None:
            return self._welcome(size, now, stats)
        if size < _REQUEST.size:
            return self._partial(size, now)
        seq, flags, length = _REQUEST.unpack_from(self.buf)
        paired = length != _WINDOW
        expected = _PAIR_SIZE if paired else _SIZE
        if (
            seq != self.seq
            or flags not in (0, _FRESH)
            or (paired and (length != 2 * _WINDOW or self.version == _VERSION))
            or size > expected
            or (self.model is None and not flags)
        ):
            self.sock.send(_REPLY.pack(seq, _UNSUPPORTED, 0))
            return False
        if size < expected:
            return self._partial(size, now)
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
            if paired:
                second = self.model.predict(self.second)
            stats["model_cpu_ns"] += time.thread_time_ns() - start
        except RuntimeError:
            stats["errors"] += 1
            return False
        # Send neither score until both predictions have succeeded.
        if paired:
            reply = self.pair_reply
            following = (seq + 1) % 2**32
            _PAIR_REPLY.pack_into(reply, 0, seq, _OK, score, following, _OK, second)
            seq = following
        else:
            reply = self.reply
            _REPLY.pack_into(reply, 0, seq, _OK, score)
        if self.sock.send(reply) != len(reply):
            return False
        if paired:
            stats["paired"] += 1
        stats["succeeded"] += 2 if paired else 1
        self.used = 0
        self.seq = (seq + 1) % 2**32
        self.deadline = now + _IDLE
        return True


class _Connections:
    """The same admission, timeout and history rules for both transports."""

    def __init__(self):
        from livekit.local_inference import VAD, init_vad

        # Load the process singleton before accepting audio. Histories stay lazy.
        init_vad()
        self.vad = VAD
        self.calls = {}
        self.available = _LIMIT
        self.counters = {
            "succeeded": 0,
            "paired": 0,
            "errors": 0,
            "model_cpu_ns": 0,
            "connections": 0,
            "resets": 0,
        }

    def stats(self):
        active = sum(c.model is not None for c in self.calls.values())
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
        self.calls[sock.fileno()] = call
        return call

    def read(self, call, now):
        try:
            return call.read(now, self.vad, self.counters)
        except OSError:
            return False

    def drop(self, call):
        del self.calls[call.sock.fileno()]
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
        for call in list(self._peers.calls.values()):
            if call.deadline <= now:
                self._drop(call)
        self._timer = self._loop.call_later(1, self._sweep)

    def stats(self):
        return self._peers.stats()

    async def aclose(self):
        if self._server is not None:
            self._timer.cancel()
            self._loop.remove_reader(self._server)
            for call in list(self._peers.calls.values()):
                self._drop(call)
            _close_listener(self._server, self.path)
            self._server = None


def _close_listener(server, path):
    with _private(path.parent, lock=True):
        server.close()
        path.unlink(missing_ok=True)


def _run(control, path, cpu):
    # Linux sets affinity on the calling thread. Pin here so AgentServer
    # and the jobs it launches keep their own CPU masks.
    try:
        if cpu is not None:
            os.sched_setaffinity(0, {cpu})
        peers = _Connections()
    except (OSError, RuntimeError) as exc:
        with closing(control):
            control.send(exc)
        return

    def drop(call):
        sel.unregister(call.sock)
        peers.drop(call)

    # Both pollers return (fd, flags) pairs directly. Linux epoll uses seconds,
    # macOS poll uses milliseconds. Only readable sockets interest us.
    if hasattr(select, "epoll"):
        poller, readable, second = select.epoll(), select.EPOLLIN, 1
    else:
        poller, readable, second = nullcontext(select.poll()), select.POLLIN, 1000
    with closing(control), poller as sel, _listen(path) as server:
        try:
            server.setblocking(False)
            listener, commands = server.fileno(), control.fileno()
            sel.register(listener, readable)
            sel.register(commands, readable)
            control.send("ready")
            sweep = time.monotonic() + 1
            while True:
                events = sel.poll(second if peers.calls else -1)
                now = time.monotonic()
                report = False
                for fd, _ in events:
                    if fd == commands:
                        try:
                            command = control.recv()
                        except EOFError:
                            return
                        if command != "stats":
                            return
                        report = True
                    elif fd == listener:
                        call = peers.accept(server, now)
                        if call is not None:
                            sel.register(call.sock, readable)
                    else:
                        call = peers.calls[fd]
                        if not peers.read(call, now):
                            drop(call)
                if now >= sweep:
                    for call in list(peers.calls.values()):
                        if call.deadline <= now:
                            drop(call)
                    sweep = now + 1
                if report:
                    # Include disconnects ready in the same poll as the request.
                    stats = peers.stats()
                    if cpu is not None:
                        stats["cpus"] = sorted(os.sched_getaffinity(0))
                    control.send(stats)
        finally:
            for call in list(peers.calls.values()):
                drop(call)
            _close_listener(server, path)


class SharedSileroWorker:
    """Own one worker in the AgentServer parent. Start it from on_request.

    This lets AgentServer configure its forkserver and preloads first. Concurrent
    requests share startup. With in_process=True a single thread serves all
    jobs in this parent. Use the default child for process fault isolation.
    On Linux, cpu can name a logical CPU from the parent's current mask.
    It pins only the worker thread or process.
    """

    def __init__(self, path, *, in_process=False, cpu: int | None = None):
        self.path = Path(path)
        self._in_process = in_process
        self._cpu = cpu
        self._lock = asyncio.Lock()
        self._runner = None

    async def start(self):
        """Start once and return the PID hosting the listener."""
        async with self._lock:
            if self._runner is not None:
                if self._runner.is_alive():
                    return os.getpid() if self._in_process else self._runner.pid
                await self._stop()
            if self._cpu is not None:
                if not hasattr(os, "sched_setaffinity"):
                    raise NotImplementedError("Worker CPU pinning requires Linux")
                if type(self._cpu) is not int or self._cpu not in os.sched_getaffinity(
                    0
                ):
                    raise ValueError(
                        "Choose a worker CPU from the parent's affinity mask"
                    )
            ctx = mp.get_context("forkserver")
            self._control, child = ctx.Pipe()
            factory = threading.Thread if self._in_process else ctx.Process
            runner = factory(
                target=_run, args=(child, self.path, self._cpu), daemon=True
            )
            try:
                runner.start()
                self._runner = runner
                # A thread owns this very endpoint. Only a child process
                # receives a separate descriptor via multiprocessing.
                if not self._in_process:
                    child.close()
                await self._wait_ready()
            except BaseException:
                if self._runner is None:
                    child.close()
                await self._stop()
                raise
            return os.getpid() if self._in_process else runner.pid

    async def _wait_ready(self):
        """Wait for the startup message without starting an executor thread."""
        loop = asyncio.get_running_loop()
        fd = self._control.fileno()
        ready = asyncio.Event()
        loop.add_reader(fd, ready.set)
        try:
            async with asyncio.timeout(15):
                await ready.wait()
        except TimeoutError:
            raise RuntimeError("Silero worker did not start") from None
        finally:
            loop.remove_reader(fd)
        reply = self._control.recv()
        if isinstance(reply, (OSError, RuntimeError)):
            raise reply
        if reply != "ready":
            raise RuntimeError("Silero worker did not start")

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

    def stats(self):
        """Read the worker counters synchronously after draining the jobs."""
        if self._runner is None or not self._runner.is_alive():
            raise RuntimeError("Silero worker is not running")
        self._control.send("stats")
        if not self._control.poll(_TIMEOUT):
            raise TimeoutError("No counters from the Silero worker")
        return self._control.recv()

    async def aclose(self):
        """Call after draining jobs. Any remaining streams will disconnect."""
        async with self._lock:
            if self._runner is not None:
                await self._stop()
