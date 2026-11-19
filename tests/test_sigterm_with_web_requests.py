"""SIGTERM with a slow web request in flight: the web stop stays within its
bound, and a second signal does not cut the cleanup short."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from aiohttp import web

import app.main as main_mod
import app.service.state_manager as sm_mod
from app.service.state_manager import StateManager
from app.web import server as web_mod
from tests.test_mqtt_command_hardening import (
    REAL_ID,
    REAL_TOPIC,
    _add,
    _api,
    _light_caps,
)
from tests.test_registration_and_shutdown_races import _free_port
from tests.test_shutdown_and_read_ordering import _patch_run


async def _post(port: int, out: dict[str, Any]) -> None:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        body = b"{}"
        writer.write(
            (
                f"POST /api/device/{REAL_TOPIC}/power/on HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{port}\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
            ).encode()
            + body
        )
        await writer.drain()
        out["resp"] = await reader.read()
    finally:
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()


def _run(
    monkeypatch: pytest.MonkeyPatch, handler_s: float, second_sigterm: bool = False
) -> dict[str, Any]:
    _patch_run(monkeypatch, sigterm=False)
    rec: dict[str, Any] = {"sm_close": 0, "disconnect": 0}
    api = _api()
    api.close = AsyncMock()

    async def set_power(info: Any, on: bool) -> dict[str, Any]:
        await asyncio.sleep(handler_s)  # the Govee cloud answering slowly
        return {}

    api.set_power_state.side_effect = set_power
    monkeypatch.setattr(main_mod, "GoveeApiClient", lambda *_a: api)
    real_close = StateManager.close

    async def sm_close(self: StateManager) -> None:
        rec["sm_close"] += 1
        await real_close(self)

    monkeypatch.setattr(StateManager, "close", sm_close)
    port = _free_port()
    real_start = web_mod.start_web_server

    async def start(sm: StateManager, router: Any, *_a: Any) -> Any:
        _add(sm, REAL_ID, _light_caps())
        return await real_start(sm, router, port, Path("/nonexistent"))

    monkeypatch.setattr(main_mod, "start_web_server", start)
    real_cleanup = web.BaseRunner.cleanup

    async def cleanup(self: Any) -> None:
        t = asyncio.current_task()
        rec["cancelling"] = t.cancelling() if t else None
        c0 = time.monotonic()
        try:
            await real_cleanup(self)
        except BaseException as exc:
            rec["cleanup_exc"] = repr(exc)
            raise
        finally:
            rec["web_dt"] = time.monotonic() - c0

    monkeypatch.setattr(web.BaseRunner, "cleanup", cleanup)

    async def loop_(mqtt: Any, router: Any) -> None:
        mqtt.disconnect.side_effect = lambda: rec.__setitem__("disconnect", 1)
        rec["req"] = asyncio.create_task(_post(port, rec))
        await asyncio.sleep(0.3)  # the handler is inside the Platform call
        rec["t0"] = time.monotonic()
        os.kill(os.getpid(), signal.SIGTERM)  # docker stop
        if second_sigterm:  # a second stop / Ctrl-C while cleanup runs
            asyncio.get_running_loop().call_later(
                1.0, os.kill, os.getpid(), signal.SIGTERM
            )
        await asyncio.sleep(30)

    monkeypatch.setattr(main_mod, "mqtt_message_loop", loop_)
    try:
        main_mod.main()
        rec["exc"] = None
    except BaseException as exc:  # what escapes main() ends the process
        rec["exc"] = exc
    finally:
        rec["dt"] = time.monotonic() - rec.get("t0", 0)
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, signal.SIG_DFL)
    return rec


# the web stop: aiohttp spends WEB_SHUTDOWN_TIMEOUT twice on a request still running


def test_web_stop_waits_at_most_the_shutdown_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rec = _run(monkeypatch, handler_s=6.0)
    assert rec["web_dt"] < 2 * web_mod.WEB_SHUTDOWN_TIMEOUT + 0.5


def test_control_web_stop_fast_request(monkeypatch: pytest.MonkeyPatch) -> None:
    rec = _run(monkeypatch, handler_s=0.5)
    assert rec["web_dt"] < 2 * web_mod.WEB_SHUTDOWN_TIMEOUT + 0.5


# F-B: a second SIGTERM during the web stop skips the rest of the cleanup


def test_second_sigterm_during_cleanup_still_disconnects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rec = _run(monkeypatch, handler_s=6.0, second_sigterm=True)
    assert rec["sm_close"] == 1 and rec["disconnect"] == 1


def test_control_single_sigterm_slow_request(monkeypatch: pytest.MonkeyPatch) -> None:
    rec = _run(monkeypatch, handler_s=6.0)
    assert rec["exc"] is None and rec["sm_close"] == 1 and rec["disconnect"] == 1


_ = sm_mod
