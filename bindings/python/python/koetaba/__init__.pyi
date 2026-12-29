from asyncio import AbstractEventLoop
from os import PathLike
from types import TracebackType
from typing import NamedTuple, Self

from pipecat.audio.vad.vad_analyzer import VADParams

from .pipecat import SharedVADAnalyzer as SharedVADAnalyzer

__version__: str

__all__ = [
    "InferenceError",
    "PoolClosed",
    "PoolStats",
    "QueueFull",
    "StreamClosed",
    "VadPool",
    "VadStream",
]

class InferenceError(RuntimeError): ...
class PoolClosed(RuntimeError): ...
class QueueFull(RuntimeError): ...
class StreamClosed(RuntimeError): ...

class PoolStats(NamedTuple):
    closed: bool
    running: bool
    inflight: int
    queued: int
    queue_full: int
    succeeded: int
    inference_errors: int
    cancelled: int
    batches: int
    windows: int
    active_streams: int = 0
    accepted: int = 0
    resets: int = 0

class VadPool:
    loop: AbstractEventLoop
    sample_rate: int
    batches: int
    windows: int
    active_streams: int = 0
    accepted: int = 0
    resets: int = 0
    def __init__(
        self,
        *,
        model_path: str | PathLike[str] | None = None,
        runtime_path: str | PathLike[str] | None = None,
        sample_rate: int = 16000,
        max_batch_size: int = 8,
        max_wait_us: int = 0,
        use_reader: bool = True,
        telemetry: bool = False,
    ) -> None: ...
    def analyzer(self, *, params: VADParams | None = None) -> SharedVADAnalyzer: ...
    def stream(self) -> VadStream: ...
    def stats(self) -> PoolStats: ...
    def close(self) -> None: ...
    def __enter__(self) -> Self: ...
    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
        /,
    ) -> None: ...

class VadStream:
    def __init__(self, pool: VadPool) -> None: ...
    async def score(self, pcm: bytes) -> float: ...
