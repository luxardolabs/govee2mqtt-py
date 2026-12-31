"""Bounds on what one client address can hold on the web server.

The web UI has no login, so any LAN host can connect. Each connection costs a file descriptor
that the LAN, IoT and MQTT clients need too, so an idle one is closed and an address holds only
so many at once. A request about a device can outlive its connection while it waits for the
device or the Govee cloud, so those are bounded by themselves.
"""

from __future__ import annotations

import asyncio
import logging
import time
from asyncio.trsock import TransportSocket
from collections import Counter
from collections.abc import Awaitable, Callable
from typing import cast

from aiohttp import web

logger = logging.getLogger(__name__)

# How long a connection may wait for a complete request: from its first byte or none at all, and
# between two requests. Longer than the web page's 5 s refresh, so an open page keeps its own.
IDLE_CONNECTION_SECONDS = 10.0

# A browser opens at most 6 connections to a host. A reverse proxy's clients share its address.
MAX_CONNECTIONS_PER_ADDRESS = 32

# A reverse proxy on this machine connects from the loopback address, which no other host can. A
# connection reading a static file holds that file open too, so this many use at most half of the
# usual 1024 file descriptors.
MAX_LOOPBACK_CONNECTIONS = 256

# Requests about a device (a command, its scenes) one address may have waiting. They go on after
# their client has disconnected, so the limits on connections do not bound them.
MAX_WAITING_DEVICE_REQUESTS = 32

# Refusals are logged at most this often: a flood of connections must not become a flood of logs.
_REFUSAL_LOG_SECONDS = 60.0


def _limit(address: str) -> int:
    """How many connections `address`, an IPv4 peer, may hold at once."""
    if address.startswith("127."):
        return MAX_LOOPBACK_CONNECTIONS
    return MAX_CONNECTIONS_PER_ADDRESS


def limit_waiting_device_requests() -> Callable[..., Awaitable[web.StreamResponse]]:
    """Refuse a request about a device from an address that has the maximum waiting."""
    waiting: Counter[str] = Counter()

    @web.middleware
    async def limit(
        request: web.Request,
        handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    ) -> web.StreamResponse:
        if "id" not in request.match_info:  # only the device routes have one
            return await handler(request)
        address = request.remote or ""
        if waiting[address] >= MAX_WAITING_DEVICE_REQUESTS:
            raise web.HTTPServiceUnavailable(text="too many device requests waiting")
        waiting[address] += 1
        try:
            return await handler(request)
        finally:
            waiting[address] -= 1
            if not waiting[address]:
                del waiting[address]

    return limit


class LimitedTCPSite(web.BaseSite):
    """A TCP site that closes a new connection when its address already holds the maximum."""

    __slots__ = ("_admitted", "_host", "_next_refusal_log", "_port")

    def __init__(self, runner: web.BaseRunner, host: str, port: int) -> None:
        super().__init__(runner)
        self._host = host
        self._port = port
        self._admitted: list[tuple[str, TransportSocket]] = []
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

    def admit(self, connection: asyncio.Transport) -> bool:
        """Whether the connection's address may hold it; if so, it counts until its socket closes.

        Sockets are counted, not aiohttp's own connection list: that keeps a connection whose
        client has gone until its handler ends, and drops one that still has data to send.
        """
        peer = connection.get_extra_info("peername")
        address = peer[0] if peer else ""  # none: the client is gone already
        self._admitted = [
            (a, sock) for a, sock in self._admitted if sock.fileno() != -1
        ]
        held = sum(1 for a, _ in self._admitted if a == address)
        if held >= _limit(address):
            self._log_refusal(address, held)
            return False
        self._admitted.append((address, connection.get_extra_info("socket")))
        return True

    def _log_refusal(self, address: str, held: int) -> None:
        now = time.monotonic()
        if now >= self._next_refusal_log:
            self._next_refusal_log = now + _REFUSAL_LOG_SECONDS
            logger.warning(
                "Refused a connection from %s: it already holds %d", address, held
            )


class _Admission(asyncio.Protocol):
    """A new connection's first protocol: hands it to aiohttp's own, or closes it."""

    def __init__(self, site: LimitedTCPSite, server: web.Server) -> None:
        self._site = site
        self._server = server

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        connection = cast(asyncio.Transport, transport)
        if not self._site.admit(connection):
            connection.abort()
            return
        handler = self._server()
        connection.set_protocol(handler)
        handler.connection_made(connection)
