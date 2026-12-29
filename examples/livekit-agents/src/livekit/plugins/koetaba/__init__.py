"""Koetaba's independently maintained LiveKit Agents plugin."""

import logging
import threading
from importlib.metadata import PackageNotFoundError, distribution, version

from livekit.agents import Plugin

from koetaba import VadPool

from .vad import KoetabaVAD

__all__ = ["KoetabaVAD", "silero_pool"]
__version__ = version("koetaba-livekit-agents")

# LiveKit only permits plugin discovery on the main thread. A worker
# importing the detector directly can still use it without registration.
if threading.current_thread() is threading.main_thread():
    Plugin.register_plugin(
        Plugin(__name__, __version__, __package__, logging.getLogger(__name__))
    )


def silero_pool() -> VadPool:
    """Open a pool on the running event loop using the optional Silero wheel."""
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
