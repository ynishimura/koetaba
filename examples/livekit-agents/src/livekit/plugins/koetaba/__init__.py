"""Koetaba's independently maintained LiveKit Agents plugin."""

import logging
import threading
from importlib.metadata import version

from livekit.agents import Plugin

from .vad import KoetabaVAD

__all__ = ["KoetabaVAD"]
__version__ = version("koetaba-livekit-agents")

# LiveKit only permits plugin discovery on the main thread. A worker
# importing the detector directly can still use it without registration.
if threading.current_thread() is threading.main_thread():
    Plugin.register_plugin(
        Plugin(__name__, __version__, __package__, logging.getLogger(__name__))
    )
