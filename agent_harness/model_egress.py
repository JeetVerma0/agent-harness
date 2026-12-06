"""Domain-allowlisted HTTPS transport for the isolated Codex app-server."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Protocol

ALLOWED = frozenset({"chatgpt.com", "auth.openai.com"})
HEADER_LIMIT = 8192

# Runs inside Bubblewrap. Its only route out is the broker's mounted Unix socket.
LOOPBACK_BRIDGE = """
import os
import selectors
import socket
import socketserver

class Bridge(socketserver.BaseRequestHandler):
    def handle(self):
        with socket.socket(socket.AF_UNIX) as peer, selectors.DefaultSelector() as selector:
            peer.connect("/relay.sock")
            selector.register(peer, selectors.EVENT_READ, self.request)
            selector.register(self.request, selectors.EVENT_READ, peer)
            while selector.get_map():
                for event, _ in selector.select(120):
                    source, destination = event.fileobj, event.data
                    chunk = source.recv(65536)
                    if chunk:
                        destination.sendall(chunk)
                    else:
                        selector.unregister(source)
                        destination.shutdown(socket.SHUT_WR)

with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Bridge) as server:
    import subprocess
    import sys
    import threading
    threading.Thread(target=server.serve_forever, daemon=True).start()
    endpoint = "http://127.0.0.1:" + str(server.server_address[1])
    os.environ.update(HTTPS_PROXY=endpoint, HTTP_PROXY=endpoint, ALL_PROXY=endpoint)
    raise SystemExit(subprocess.call(sys.argv[1:]))
"""


class Dial(Protocol):
    async def __call__(
        self, host: str, port: int, /
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]: ...


async def pump(source: asyncio.StreamReader, target: asyncio.StreamWriter) -> None:
    while data := await source.read(65536):
        target.write(data)
        await target.drain()
    if target.can_write_eof():
        target.write_eof()


async def relay(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, dial: Dial) -> None:
    upstream = None
    try:
        async with asyncio.timeout(10):
            header = await reader.readuntil(b"\r\n\r\n")
            method, address, version = header.split(b"\r\n", 1)[0].decode("ascii").split()
            hostname, sep, port = address.partition(":")
            if (
                method != "CONNECT"
                or version not in {"HTTP/1.1", "HTTP/1.0"}
                or hostname not in ALLOWED
                or not sep
                or port != "443"
            ):
                writer.write(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
                await writer.drain()
                return
            remote, upstream = await dial(hostname, 443)
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
        async with asyncio.timeout(180), asyncio.TaskGroup() as streams:
            streams.create_task(pump(reader, upstream))
            streams.create_task(pump(remote, writer))
    except (ExceptionGroup, OSError, TimeoutError, EOFError, ValueError, asyncio.LimitOverrunError):
        pass
    finally:
        if upstream is not None:
            upstream.close()
        writer.close()


@asynccontextmanager
async def proxy() -> AsyncIterator[Path]:
    peers: set[asyncio.Task[None]] = set()

    def connected(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.create_task(relay(reader, writer, asyncio.open_connection))
        peers.add(task)
        task.add_done_callback(peers.discard)

    with TemporaryDirectory(prefix="ah-model-", dir="/tmp") as directory:
        path = Path(directory) / "proxy.sock"
        server = await asyncio.start_unix_server(connected, path=path, limit=HEADER_LIMIT)
        async with server:
            try:
                yield path
            finally:
                pending = tuple(peers)
                for task in pending:
                    task.cancel()
                for task in pending:
                    with suppress(asyncio.CancelledError):
                        await task
