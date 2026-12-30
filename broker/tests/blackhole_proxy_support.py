"""A loopback TCP proxy that can go silent, standing in for a store host that died.

When a node dies its packets are dropped: the client's connection is not
reset or closed, it simply never hears from the server again. Killing the
server process cannot reproduce that, because the kernel closes its sockets.
This proxy can: while ``blackholed`` is set it keeps every connection open
and keeps reading from both sides, but forwards nothing.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


class BlackholeProxy:
    """Forwards loopback connections to an upstream server until ``blackholed`` is set."""

    def __init__(self, upstream_host: str, upstream_port: int) -> None:
        self._upstream = (upstream_host, upstream_port)
        self._server: asyncio.Server | None = None
        self._writers: set[asyncio.StreamWriter] = set()
        self.blackholed = False

    @property
    def url(self) -> str:
        assert self._server is not None
        port = self._server.sockets[0].getsockname()[1]
        return f"redis://127.0.0.1:{port}/0"

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._accept, "127.0.0.1", 0)

    async def close(self) -> None:
        for writer in [*self._writers]:
            writer.close()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    async def _accept(
        self, client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter
    ) -> None:
        upstream_reader, upstream_writer = await asyncio.open_connection(
            *self._upstream
        )
        self._writers.update((client_writer, upstream_writer))
        try:
            await asyncio.gather(
                self._pipe(client_reader, upstream_writer),
                self._pipe(upstream_reader, client_writer),
            )
        except (ConnectionError, OSError):
            pass
        finally:
            for writer in (client_writer, upstream_writer):
                self._writers.discard(writer)
                writer.close()

    async def _pipe(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        while data := await reader.read(65536):
            if not self.blackholed:
                writer.write(data)
                await writer.drain()
        writer.close()


@asynccontextmanager
async def blackhole_proxy(upstream_url: str) -> AsyncIterator[BlackholeProxy]:
    """Run a ``BlackholeProxy`` in front of the redis server at *upstream_url*."""
    upstream = urlsplit(upstream_url)
    assert upstream.hostname is not None
    assert upstream.port is not None
    proxy = BlackholeProxy(upstream.hostname, upstream.port)
    await proxy.start()
    try:
        yield proxy
    finally:
        await proxy.close()
