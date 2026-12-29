"""Koetaba's independently maintained LiveKit Agents plugin."""

import logging
import threading
from importlib.metadata import PackageNotFoundError, distribution, version
from typing import TYPE_CHECKING

from livekit.agents import Plugin

if TYPE_CHECKING:
    from koetaba import VadPool

    from .vad import KoetabaVAD

__all__ = ["KoetabaVAD", "release_idle_pages", "silero_pool"]
__version__ = version("koetaba-livekit-agents")

# LiveKit only permits plugin discovery on the main thread. A worker
# importing the detector directly can still use it without registration.
if threading.current_thread() is threading.main_thread():
    Plugin.register_plugin(
        Plugin(__name__, __version__, __package__, logging.getLogger(__name__))
    )


def __getattr__(name):
    # A parent serving only Silero predictions never constructs a VAD stream.
    if name == "KoetabaVAD":
        from .vad import KoetabaVAD

        globals()[name] = KoetabaVAD
        return KoetabaVAD
    raise AttributeError(name)


def silero_pool() -> "VadPool":
    """Open a pool on the running event loop using the optional Silero wheel."""
    from koetaba import VadPool

    # Reading package metadata avoids loading a second ONNX Runtime in Python.
    try:
        model = distribution("livekit-plugins-silero").locate_file(
            "livekit/plugins/silero/resources/silero_vad.onnx"
        )
    except PackageNotFoundError:
        raise RuntimeError("Install 'koetaba-livekit-agents[silero]' first") from None
    if not model.is_file():
        raise RuntimeError("The installed LiveKit Silero wheel lacks silero_vad.onnx")
    return VadPool(model_path=model)


def release_idle_pages() -> None:
    """Ask glibc to return free heap pages once after process warm-up.

    This is process-wide. Call explicitly in the parent and in each job
    before serving audio. Allocators without malloc_trim are left alone.
    """
    import ctypes

    trim = getattr(ctypes.CDLL(None), "malloc_trim", None)
    if trim is not None:
        trim(ctypes.c_size_t(0))
