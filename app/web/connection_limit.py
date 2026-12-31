"""Bounds on what one client address can hold open on the web server.

The web UI has no login, so any LAN host can connect. Each connection costs a file descriptor
that the LAN, IoT and MQTT clients need too, so an idle one is closed and an address holds only
so many at once.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import cast

from aiohttp import web

logger = logging.getLogger(__name__)

# How long a connection may wait for a complete request: from its first byte or none at all, and
# between two requests. Longer than the web page's 5 s refresh, so an open page keeps its own.
IDLE_CONNECTION_SECONDS = 10.0

# A browser opens at most 6 connections to a host. A reverse proxy's clients share its address.
MAX_CONNECTIONS_PER_ADDRESS = 32

# A reverse proxy on this machine and the daemon's own heartbeat share the loopback address, which
# no other host can connect from. Its limit leaves the heartbeat room beside the proxy's clients,
# and half of the usual 1024 file descriptors to everything else.
MAX_LOOPBACK_CONNECTIONS = 512

# Refusals are logged at most this often: a flood of connections must not become a flood of logs.
_REFUSAL_LOG_SECONDS = 60.0


def _limit(address: str) -> int:
    """How many connections `address`, an IPv4 peer, may hold at once."""
    if address.startswith("127."):
        return MAX_LOOPBACK_CONNECTIONS
    return MAX_CONNECTIONS_PER_ADDRESS


class LimitedTCPSite(web.BaseSite):
    """A TCP site that closes a new connection when its address already holds the maximum."""

    __slots__ = ("_host", "_next_refusal_log", "_port")

    def __init__(self, runner: web.BaseRunner, host: str, port: int) -> None:
        super().__init__(runner)
        self._host = host
        self._port = port
        self._next_refusal_log = 0.0

    @property
    def name(self) -> str:
        return f"http://{self._host}:{self._port}"

    async def start(self) -> None:
        await super().start()
        server = self._runner.server
        if server is None:
            raise RuntimeError("the runner was cleaned up before its site started")
        self._server = await asyncio.get_running_loop().create_server(
            lambda: _Admission(self, server), self._host, self._port, backlog=128
        )

    def log_refusal(self, address: str, held: int) -> None:
        now = time.monotonic()
        if now >= self._next_refusal_log:
            self._next_refusal_log = now + _REFUSAL_LOG_SECONDS
            logger.warning(
                "Refused a connection from %s: it already holds %d",
                address,
                held,
            )


class _Admission(asyncio.Protocol):
    """A new connection's first protocol: hands it to aiohttp's own, or closes it."""

    def __init__(self, site: LimitedTCPSite, server: web.Server) -> None:
        self._site = site
        self._server = server

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        connection = cast(asyncio.Transport, transport)
        peer = connection.get_extra_info("peername")
        address = peer[0] if peer else ""  # none: the client is gone already
        held = sum(
            1
            for other in self._server.connections
            if other.peername and other.peername[0] == address
        )
        if held >= _limit(address):
            self._site.log_refusal(address, held)
            connection.abort()
            return
        handler = self._server()
        connection.set_protocol(handler)
        handler.connection_made(connection)
