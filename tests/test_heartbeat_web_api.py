"""The heartbeat against the real web server it vouches for."""

import asyncio
import contextlib
import logging
import os
import signal
import socket
import threading
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import aiohttp
import pytest
from aiohttp import web

import app.main as main_mod
from app.hass.router import HassRouter
from app.health.check import PROBE_HEADER, request_web_api
from app.health.heartbeat import heartbeat
from app.service.state_manager import StateManager
from app.web.server import start_web_server
from tests.test_shutdown_and_read_ordering import _patch_run


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
        return port


@contextlib.asynccontextmanager
async def _serving(port: int, tmp_path: Path, hosts: str = "") -> AsyncIterator[None]:
    sm = MagicMock(spec=StateManager)
    sm.all_devices.return_value = []
    runner = await start_web_server(
        sm,
        MagicMock(spec=HassRouter),
        port,
        tmp_path / "none",
        frozenset(hosts.split(",")),
    )
    try:
        yield
    finally:
        await runner.cleanup()


@contextlib.asynccontextmanager
async def _beating(path: Path, port: int) -> AsyncIterator[None]:
    task = asyncio.create_task(heartbeat(path, port, interval=0.01))
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def _until_exists(path: Path) -> None:
    async with asyncio.timeout(5):
        while not await asyncio.to_thread(path.exists):
            await asyncio.sleep(0.01)


async def test_beats_only_while_the_server_is_up(tmp_path: Path) -> None:
    port, alive = _free_port(), tmp_path / "alive"
    async with _beating(alive, port):
        await asyncio.sleep(0.2)
        assert not alive.is_file()
        async with _serving(port, tmp_path):
            await _until_exists(alive)


async def test_a_port_setting_changed_while_running_does_not_matter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # an operator edits the port file ahead of a planned restart
    setting = tmp_path / "port"
    setting.write_text("not a port")
    monkeypatch.setenv("GOVEE_HTTP_PORT_FILE", str(setting))
    port, alive = _free_port(), tmp_path / "alive"
    async with _serving(port, tmp_path), _beating(alive, port):
        await _until_exists(alive)


async def test_the_access_log_holds_requests_but_not_heartbeats(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    port = _free_port()
    with caplog.at_level(logging.INFO, logger="aiohttp.access"):
        async with _serving(port, tmp_path):
            for _ in range(5):
                await asyncio.to_thread(request_web_api, port)
            async with aiohttp.ClientSession() as browser:
                # a browser behind a proxy on this host also arrives from 127.0.0.1
                url = f"http://127.0.0.1:{port}/api/devices"
                async with browser.get(url, headers={PROBE_HEADER: "guess"}) as resp:
                    assert resp.status == 200
    lines = [r.getMessage() for r in caplog.records if r.name == "aiohttp.access"]
    assert len(lines) == 1, lines
    assert "GET /api/devices" in lines[0]


@pytest.mark.parametrize("hosts", ["", "govee.lan", "*", "http://x:1", " , "])
async def test_every_allowed_hosts_setting_lets_the_heartbeat_in(
    hosts: str, tmp_path: Path
) -> None:
    port = _free_port()
    async with _serving(port, tmp_path, hosts):
        await asyncio.to_thread(request_web_api, port)


def test_a_signal_with_a_beat_in_flight_ends_promptly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_run(monkeypatch, sigterm=False)
    monkeypatch.setattr(main_mod, "HEARTBEAT_FILE", tmp_path / "alive")
    silent = socket.create_server(("127.0.0.1", 0))  # accepts, never answers
    port = silent.getsockname()[1]
    monkeypatch.setattr(
        main_mod, "heartbeat", lambda path, _port: heartbeat(path, port)
    )
    sent: list[float] = []

    async def web_server(*_args: object) -> web.AppRunner:
        runner = MagicMock(spec=web.AppRunner)

        async def cleanup() -> None:
            silent.close()

        runner.cleanup = cleanup
        return runner

    async def message_loop(*_args: Any) -> None:
        await asyncio.sleep(0.3)
        sent.append(time.monotonic())
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.sleep(10)

    monkeypatch.setattr(main_mod, "start_web_server", web_server)
    monkeypatch.setattr(main_mod, "mqtt_message_loop", message_loop)
    before = set(threading.enumerate())
    main_mod.main()
    for thread in set(threading.enumerate()) - before:
        thread.join(10)  # the interpreter joins them at exit
    assert time.monotonic() - sent[0] < 3
