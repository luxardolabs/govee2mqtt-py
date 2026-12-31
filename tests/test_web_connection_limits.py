"""What one client address can hold open on the web server, over real sockets."""

import asyncio
import contextlib
import logging
import socket
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import app.web.connection_limit as limit_mod
import app.web.server as server_mod
from app.hass.router import HassRouter
from app.health.check import request_web_api
from app.service.state_manager import StateManager
from app.web.connection_limit import (
    MAX_CONNECTIONS_PER_ADDRESS,
    MAX_LOOPBACK_CONNECTIONS,
)
from app.web.server import start_web_server

Connection = tuple[asyncio.StreamReader, asyncio.StreamWriter]

REQUEST = b"GET /api/devices HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n"
ATTACKER = "127.0.0.2"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
        return port


@pytest.fixture(autouse=True)
def lan_attacker(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hold ATTACKER to a LAN host's limit: a test can connect only from loopback addresses."""
    real = limit_mod._limit
    monkeypatch.setattr(
        limit_mod, "_limit", lambda a: real("192.0.2.1" if a == ATTACKER else a)
    )


@pytest.fixture
async def port() -> AsyncIterator[int]:
    sm = MagicMock(spec=StateManager)
    sm.all_devices.return_value = []
    number = _free_port()
    runner = await start_web_server(
        sm, MagicMock(spec=HassRouter), number, Path("/nonexistent")
    )
    try:
        yield number
    finally:
        await runner.cleanup()


@pytest.fixture
def short_idle(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server_mod, "IDLE_CONNECTION_SECONDS", 0.5)


@contextlib.asynccontextmanager
async def _connected(
    port: int, count: int, source: str = "127.0.0.1"
) -> AsyncIterator[list[Connection]]:
    connections = [
        await asyncio.open_connection("127.0.0.1", port, local_addr=(source, 0))
        for _ in range(count)
    ]
    try:
        yield connections
    finally:
        for _, writer in connections:
            writer.close()


async def _closed(reader: asyncio.StreamReader, within: float = 5) -> bool:
    """Whether the server closes the connection, having sent nothing, in the time given."""
    try:
        async with asyncio.timeout(within):
            return await reader.read(1) == b""
    except ConnectionResetError:
        return True
    except TimeoutError:
        return False


async def _status(connection: Connection) -> bytes:
    reader, writer = connection
    writer.write(REQUEST)
    async with asyncio.timeout(5):
        head = await reader.readuntil(b"\r\n\r\n")
        await reader.readexactly(len(b"[]"))
    return head.split(b" ")[1]


@pytest.mark.parametrize("sent", [b"", b"GET /api/devices HTTP/1.1\r\nHost: 127"])
async def test_a_connection_without_a_complete_request_is_closed(
    short_idle: None, port: int, sent: bytes
) -> None:
    async with _connected(port, 1) as [(reader, writer)]:
        writer.write(sent)
        assert await _closed(reader)


async def test_slowly_sent_headers_do_not_extend_the_wait(
    short_idle: None, port: int
) -> None:
    async def drip(writer: asyncio.StreamWriter) -> None:
        writer.write(b"GET /api/devices HTTP/1.1\r\nX-Slow: ")
        while True:
            writer.write(b"a")
            await asyncio.sleep(0.1)

    async with _connected(port, 1) as [(reader, writer)]:
        dripping = asyncio.create_task(drip(writer))
        try:
            assert await _closed(reader)
        finally:
            dripping.cancel()


async def test_a_page_refreshing_within_the_limit_keeps_its_connection(
    short_idle: None, port: int
) -> None:
    async with _connected(port, 1) as [connection]:
        for _ in range(4):
            assert await _status(connection) == b"200"
            await asyncio.sleep(0.25)


async def test_an_address_at_its_limit_is_refused_and_others_are_served(
    port: int,
) -> None:
    async with _connected(port, MAX_CONNECTIONS_PER_ADDRESS, ATTACKER) as held:
        assert await _status(held[-1]) == b"200"
        async with _connected(port, 1, ATTACKER) as [(reader, _)]:
            assert await _closed(reader)
        await asyncio.to_thread(request_web_api, port)  # the heartbeat's own request


async def test_a_closed_connection_frees_its_place(port: int) -> None:
    async with _connected(port, MAX_CONNECTIONS_PER_ADDRESS, ATTACKER) as held:
        held[0][1].close()
        await held[0][1].wait_closed()
        await asyncio.sleep(0.1)
        async with _connected(port, 1, ATTACKER) as [connection]:
            assert await _status(connection) == b"200"


async def test_a_flood_is_logged_once(
    port: int, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger=limit_mod.__name__)
    async with (
        _connected(port, MAX_CONNECTIONS_PER_ADDRESS, ATTACKER),
        _connected(port, 20, ATTACKER) as refused,
    ):
        assert all([await _closed(reader) for reader, _ in refused])
    assert [r.getMessage() for r in caplog.records] == [
        f"Refused a connection from {ATTACKER}: it already holds "
        f"{MAX_CONNECTIONS_PER_ADDRESS}"
    ]


async def test_a_proxy_on_this_machine_leaves_the_heartbeat_room(port: int) -> None:
    async with _connected(port, MAX_CONNECTIONS_PER_ADDRESS + 1):
        await asyncio.to_thread(request_web_api, port)


def test_the_loopback_limit_leaves_file_descriptors_to_the_other_clients() -> None:
    assert limit_mod._limit("127.0.0.1") == MAX_LOOPBACK_CONNECTIONS <= 1024 // 2
    assert limit_mod._limit("192.168.1.20") == MAX_CONNECTIONS_PER_ADDRESS


async def test_a_compressed_request_body_is_not_inflated(port: int) -> None:
    """A body that is not valid deflate data is skipped like any other: nothing inflates it."""
    async with _connected(port, 1) as [connection]:
        reader, writer = connection
        writer.write(
            b"POST /api/devices HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            b"Content-Type: application/json\r\nContent-Encoding: deflate\r\n"
            b"Content-Length: 64\r\n\r\n" + b"\xff" * 64
        )
        async with asyncio.timeout(5):
            head = await reader.readuntil(b"\r\n\r\n")
            assert b" 405 " in head
            length = int(head.lower().split(b"content-length: ")[1].split(b"\r\n")[0])
            await reader.readexactly(length)
        assert await _status(connection) == b"200"
