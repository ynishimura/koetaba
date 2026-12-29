"""Two independent Pipecat servers sharing a single paced client."""

import asyncio
import multiprocessing

from latency import merge_servers
from measure import drive
from traffic import INTERVAL


def serve_half(pipe, offset, calls, frames, burst_us, loop):
    from compare import native, run_server

    with pipe:
        trial = native(calls, frames, burst_us, 8, 1000, offset=offset, port_pipe=pipe)
        pipe.send(run_server(loop, trial))


async def split_trial(n, frames, burst_us, loop):
    if n < 2 or n % 2:
        raise ValueError("split2 requires an even number of calls")
    # Never fork a process with active ONNX or asyncio threads.
    context = multiprocessing.get_context("spawn")
    workers = []
    try:
        for offset in (0, n // 2):
            reader, writer = context.Pipe(duplex=False)
            proc = context.Process(
                target=serve_half,
                args=(writer, offset, n // 2, frames, burst_us, loop),
            )
            proc.start()
            writer.close()
            workers.append((proc, reader))

        async def collect():
            return await asyncio.gather(
                *(asyncio.to_thread(pipe.recv) for _, pipe in workers)
            )

        async with asyncio.timeout(90 + frames * INTERVAL * 4):
            ports = await collect()
            client = await drive(n, frames, ports)
            servers = await collect()
        return merge_servers(client, servers, frames)
    except BaseException:
        for proc, _ in workers:
            if proc.is_alive():
                proc.terminate()
        raise
    finally:
        for proc, pipe in workers:
            pipe.close()
            proc.join()
