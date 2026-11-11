"""Tests for the container healthcheck (app.health.check)."""

import asyncio
import socket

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
