"""Unix socket setup and framing shared by Koetaba workers and clients.

See docs/shared-worker.md. Only SDK workers also accept the paired version.
"""

import errno
import os
import socket
import stat
import struct
import sys
from contextlib import contextmanager

if sys.platform == "win32":
    raise ImportError("koetaba.shared needs Linux or macOS")

import fcntl

_MAGIC = b"KOETABA\0"
_VERSION = 1
_PAIR_VERSION = 2  # LiveKit SDK workers can also accept two ready windows.
_RATE, _SAMPLES = 16000, 512
_WINDOW = _SAMPLES * 2
_HELLO = struct.Struct("!8sHIH")  # magic, version, sample rate, samples per window
_WELCOME = struct.Struct("!8sHB")  # magic, version, status
_REQUEST = struct.Struct("!IBH")  # sequence, flags, size of the PCM that follows
_REPLY = struct.Struct("!IBf")  # sequence, status, score
_FRESH = 1  # Forget earlier audio before this window.
_OK, _FULL, _FAILED, _UNSUPPORTED = range(4)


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
