"""Independent async PCM streams sharing one native Silero session."""

import asyncio
from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ._native import NativePool as NativePool
    from ._native import PoolClosed, QueueFull
    from ._native import __version__ as __version__
    from ._pool import PoolStats, VadPool, VadStream

__all__ = [
    "InferenceError",
    "PoolClosed",
    "PoolStats",
    "QueueFull",
    "StreamClosed",
    "VadPool",
    "VadStream",
]

# While scores are pending, look at the worker once a second. A window takes
# about a millisecond, so one that runs for seconds will not finish.
_CHECK_SECONDS = 1
_STALL_SECONDS = 5


class InferenceError(RuntimeError):
    """The model failed on this window's batch. Its stream did not advance."""


class StreamClosed(RuntimeError):
    """The stream or analyzer ended. Open a new one for the next audio."""


def _check_loop(self):
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is not self.loop:
        raise RuntimeError("Use the event loop that owns this pool")


def __dir__():
    return sorted(set(globals()).union(__all__))


def __getattr__(name):
    if name in ("VadPool", "VadStream", "PoolStats", "_runtime"):
        value = getattr(import_module("._pool", __name__), name)
        globals()[name] = value
        return value
    # Remote scoring needs no ONNX pool. Keep the native exception classes
    # identical for callers catching errors from either backend.
    if name in ("NativePool", "PoolClosed", "QueueFull", "__version__", "_native"):
        native = import_module("._native", __name__)
        return native if name == "_native" else getattr(native, name)
    # Keep the original import path without importing Pipecat in other hosts.
    if name == "SharedVADAnalyzer":
        from .pipecat import SharedVADAnalyzer

        return SharedVADAnalyzer
    raise AttributeError(name)
