"""What one client address can hold open on the web server, over real sockets."""

import asyncio
import contextlib
import logging
import socket
import struct
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from aiohttp import web

import app.web.connection_limit as limit_mod
import app.web.server as server_mod
from app.hass.router import HassRouter
from app.health.check import request_web_api
from app.service.state_manager import StateManager
from app.web.connection_limit import (
    MAX_CONNECTIONS_PER_ADDRESS,
    MAX_LOOPBACK_CONNECTIONS,
    MAX_WAITING_DEVICE_REQUESTS,
    LimitedTCPSite,
)
from app.web.server import start_web_server

Connection = tuple[asyncio.StreamReader, asyncio.StreamWriter]

REQUEST = b"GET /api/devices HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n"
ATTACKER = "127.0.0.3"
SCENES = b"GET /api/device/x/scenes HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n"
COMMAND = (
    b"POST /api/device/x/power/on HTTP/1.1\r\nHost: 127.0.0.1\r\n"
    b"Content-Type: application/json\r\nContent-Length: 0\r\n\r\n"
)


@pytest.fixture(autouse=True)
def lan_attacker(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hold ATTACKER to a LAN host's limit: a test can connect only from loopback addresses."""
    real = limit_mod._limit
    monkeypatch.setattr(
        limit_mod, "_limit", lambda a: real("192.0.2.1" if a == ATTACKER else a)
    )


@pytest.fixture
def finish_commands() -> asyncio.Event:
    return asyncio.Event()


@pytest.fixture
async def port(finish_commands: asyncio.Event) -> AsyncIterator[int]:
    """The server, where a device command waits as one queued behind a slow cloud call does."""

    async def power(*_: object) -> None:
        await finish_commands.wait()

    sm = MagicMock(spec=StateManager)
    sm.all_devices.return_value = []
    sm.device_power_on.side_effect = power
    sm.api_client.list_scene_names.side_effect = power
    runner = await start_web_server(
        sm, MagicMock(spec=HassRouter), 0, Path("/nonexistent")
    )
    try:
        yield runner.addresses[0][1]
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
    for _, writer in connections:
        # closed with a reset: a port left in TIME_WAIT is lost to the other tests for a minute
        writer.get_extra_info("socket").setsockopt(
            socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
        )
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


async def _send_and_leave(
    port: int, count: int, source: str, request: bytes = COMMAND
) -> None:
    """`count` clients that each send a device request and disconnect without its answer."""
    async with _connected(port, count, source) as clients:
        for _, writer in clients:
            writer.write(request)
        await asyncio.sleep(0.1)
    await asyncio.sleep(0.1)


async def test_clients_that_left_do_not_count_while_their_commands_wait(
    port: int,
) -> None:
    await _send_and_leave(port, MAX_CONNECTIONS_PER_ADDRESS, ATTACKER)
    async with _connected(port, 1, ATTACKER) as [connection]:
        assert await _status(connection) == b"200"


@pytest.mark.parametrize("waiting", [COMMAND, SCENES], ids=["command", "scenes"])
async def test_an_address_with_the_most_requests_waiting_gets_503_for_more(
    port: int, finish_commands: asyncio.Event, waiting: bytes
) -> None:
    async def answer(source: str) -> bytes:
        async with _connected(port, 1, source) as [(reader, writer)]:
            writer.write(waiting)
            async with asyncio.timeout(1):
                return (await reader.readline()).split(b" ")[1]

    await _send_and_leave(port, MAX_WAITING_DEVICE_REQUESTS, ATTACKER, waiting)
    assert await answer(ATTACKER) == b"503"
    with pytest.raises(TimeoutError):  # accepted: it waits like the rest
        await answer("127.0.0.1")
    finish_commands.set()
    await asyncio.sleep(0.1)
    assert await answer(ATTACKER) != b"503"


async def test_a_full_proxy_on_this_machine_leaves_the_heartbeat_served(
    port: int,
) -> None:
    async with _connected(port, MAX_LOOPBACK_CONNECTIONS):
        async with _connected(port, 1) as [(reader, _)]:
            assert await _closed(reader)
        await asyncio.to_thread(request_web_api, port)


def test_the_limits_fit_the_page_and_the_file_descriptors() -> None:
    page_refresh = 5  # seconds: setInterval in assets/app.js
    assert page_refresh < limit_mod.IDLE_CONNECTION_SECONDS <= 10
    assert limit_mod._limit("192.168.1.20") == MAX_CONNECTIONS_PER_ADDRESS <= 32
    # each may hold a socket and a static file, of the usual 1024 descriptors
    assert limit_mod._limit("127.0.0.1") == MAX_LOOPBACK_CONNECTIONS == 1024 // 4


def test_a_closing_connection_counts_until_its_socket_is_closed() -> None:
    """One whose client does not read its answer is closing, and holds its descriptor."""
    site = LimitedTCPSite(MagicMock(spec=web.AppRunner), "0.0.0.0", 0)
    ours, theirs = socket.socketpair()
    connection = MagicMock(spec=asyncio.Transport)
    connection.is_closing.return_value = True
    connection.get_extra_info.side_effect = {
        "peername": ("192.168.1.20", 5000),
        "socket": ours,
    }.get
    with theirs, ours:
        assert all(site.admit(connection) for _ in range(MAX_CONNECTIONS_PER_ADDRESS))
        assert not site.admit(connection)
    assert site.admit(connection)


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
