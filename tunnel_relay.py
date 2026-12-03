"""Socket-activated TCP relay installed on the shared gateway."""

import asyncio
import os
from pathlib import Path
import signal
import socket
import sys


class Traffic:
    def __init__(self, path):
        self.path = path
        try:
            self.sent = int(path.read_text())
        except FileNotFoundError:
            self.sent = 0
        self.saved = self.sent

    def flush(self):
        if self.sent == self.saved:
            return
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(f"{self.sent}\n")
        temporary.replace(self.path)
        self.saved = self.sent

    async def periodic_flush(self):
        while True:
            await asyncio.sleep(5)
            self.flush()


async def serve(listener, host, port, traffic):
    connections = set()

    async def copy(reader, writer, downstream):
        while data := await asyncio.wait_for(reader.read(65536), timeout=600):
            writer.write(data)
            await asyncio.wait_for(writer.drain(), timeout=60)
            if downstream:
                traffic.sent += len(data)
        if writer.can_write_eof():
            writer.write_eof()

    async def relay(in_reader, in_writer):
        current = asyncio.current_task()
        out_writer = None
        pumps = []
        try:
            if len(connections) >= 256:
                return
            connections.add(current)
            out_reader, out_writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=10)
            pumps = [
                asyncio.create_task(copy(in_reader, out_writer, False)),
                asyncio.create_task(copy(out_reader, in_writer, True)),
            ]
            await asyncio.gather(*pumps)
        except (OSError, asyncio.TimeoutError):
            pass
        finally:
            for pump in pumps:
                pump.cancel()
            await asyncio.gather(*pumps, return_exceptions=True)
            in_writer.close()
            if out_writer:
                out_writer.close()
            connections.discard(current)

    stop = asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
    server = await asyncio.start_server(relay, sock=listener)
    flush = asyncio.create_task(traffic.periodic_flush())
    try:
        async with server:
            done = asyncio.create_task(stop.wait())
            try:
                await asyncio.wait((done, flush), return_when=asyncio.FIRST_COMPLETED)
                if flush.done():
                    flush.result()
            finally:
                done.cancel()
                await asyncio.gather(done, return_exceptions=True)
    finally:
        flush.cancel()
        await asyncio.gather(flush, return_exceptions=True)
        for task in list(connections):
            task.cancel()
        await asyncio.gather(*connections, return_exceptions=True)
        traffic.flush()


if __name__ == "__main__":
    listener = socket.socket(fileno=3)
    traffic = Traffic(Path(os.environ["STATE_DIRECTORY"]) / "sent-bytes")
    asyncio.run(serve(listener, sys.argv[1], int(sys.argv[2]), traffic))
