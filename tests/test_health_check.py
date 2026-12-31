"""Tests for the web API probe (app.health.check), which the heartbeat asks before each beat."""

import asyncio
import os
import socket
import sys

import pytest
from aiohttp import web

from app.health import check


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
        return port


async def test_healthy_when_api_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    async def devices(_request: web.Request) -> web.Response:
        return web.json_response([])

    app = web.Application()
    app.router.add_get("/api/devices", devices)
    runner = web.AppRunner(app)
    await runner.setup()
    port = _free_port()
    site = web.TCPSite(runner, "127.0.0.1", port)
    await site.start()
    monkeypatch.setenv("GOVEE_HTTP_PORT", str(port))
    try:
        assert await asyncio.to_thread(check.main) == 0
    finally:
        await runner.cleanup()


def test_unhealthy_when_nothing_listens(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOVEE_HTTP_PORT", str(_free_port()))
    assert check.main() == 1


async def test_healthy_even_when_a_proxy_is_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Docker's client `proxies` config (or a .env entry) puts HTTP_PROXY in every container; a
    # loopback probe routed through it would read the running daemon as unhealthy.
    async def devices(_request: web.Request) -> web.Response:
        return web.json_response([])

    app = web.Application()
    app.router.add_get("/api/devices", devices)
    runner = web.AppRunner(app)
    await runner.setup()
    port = _free_port()
    site = web.TCPSite(runner, "127.0.0.1", port)
    await site.start()
    monkeypatch.setenv("GOVEE_HTTP_PORT", str(port))
    dead_proxy = f"http://127.0.0.1:{_free_port()}"
    env = {
        **os.environ,
        "GOVEE_HTTP_PORT": str(port),
        "HTTP_PROXY": dead_proxy,
        "http_proxy": dead_proxy,
        "no_proxy": "localhost",
    }
    try:
        # a fresh process, as an operator runs it by hand (urllib caches its opener per process)
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "app.health.check",
            env=env,
            stderr=asyncio.subprocess.PIPE,
        )
        _, err = await proc.communicate()
        assert proc.returncode == 0, err.decode()
    finally:
        await runner.cleanup()


async def test_unhealthy_when_the_api_answers_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def devices(_request: web.Request) -> web.Response:
        raise web.HTTPInternalServerError

    app = web.Application()
    app.router.add_get("/api/devices", devices)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    monkeypatch.setenv("GOVEE_HTTP_PORT", str(runner.addresses[0][1]))
    try:
        assert await asyncio.to_thread(check.main) == 1
    finally:
        await runner.cleanup()
