"""A shutdown signal during startup, or during a cleanup already under way, still
runs the whole cleanup (web, IoT, LAN, state reads, MQTT offline)."""

from __future__ import annotations

import asyncio
import os
import signal
from typing import Any
from unittest.mock import AsyncMock

import pytest

import app.main as main_mod
from app.hass.router import HassRouter
from app.service.state_manager import StateManager
from tests.test_shutdown_and_read_ordering import _patch_run


def _restore() -> None:
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, signal.SIG_DFL)


def _rig(monkeypatch: pytest.MonkeyPatch, sigterm_in_loop: bool) -> dict[str, Any]:
    closed = _patch_run(monkeypatch, sigterm=sigterm_in_loop)
    rec: dict[str, Any] = {"closed": closed}
    lan = AsyncMock()
    iot = AsyncMock()
    web_runner = AsyncMock()
    monkeypatch.setattr(main_mod, "start_lan_client", AsyncMock(return_value=lan))
    monkeypatch.setattr(main_mod, "start_iot_client", AsyncMock(return_value=iot))
    monkeypatch.setattr(
        main_mod, "start_web_server", AsyncMock(return_value=web_runner)
    )
    mqtt = vars(main_mod)["MqttClient"]()  # _patch_run replaced it with a mock factory
    rec.update(lan=lan, iot=iot, web=web_runner, mqtt=mqtt)
    return rec


def _sigterm_during_registration(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    rec = _rig(monkeypatch, sigterm_in_loop=False)

    async def register(self: HassRouter) -> None:
        # docker stop / compose restart while the bridge is registering (the
        # first 15 s + registration after every start)
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.sleep(5)

    monkeypatch.setattr(HassRouter, "register_with_hass", register)
    try:
        main_mod.main()
        rec["exc"] = None
    except BaseException as exc:
        rec["exc"] = exc
    finally:
        _restore()
    return rec


def test_sigterm_during_registration_runs_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rec = _sigterm_during_registration(monkeypatch)
    calls = {
        "mqtt.disconnect(offline)": rec["mqtt"].disconnect.await_count,
        "iot.stop": rec["iot"].stop.await_count,
        "lan.stop": rec["lan"].stop.await_count,
        "web.cleanup": rec["web"].cleanup.await_count,
    }
    assert all(v == 1 for v in calls.values()), calls


def test_control_sigterm_in_message_loop_runs_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rec = _rig(monkeypatch, sigterm_in_loop=True)
    try:
        main_mod.main()
    finally:
        _restore()
    calls = {
        "mqtt.disconnect(offline)": rec["mqtt"].disconnect.await_count,
        "iot.stop": rec["iot"].stop.await_count,
        "lan.stop": rec["lan"].stop.await_count,
        "web.cleanup": rec["web"].cleanup.await_count,
    }
    assert all(v == 1 for v in calls.values()), calls


# ---- a SIGTERM during cleanup that began without a signal (broker dropped)


def _cleanup_then_sigterm(
    monkeypatch: pytest.MonkeyPatch, send: bool
) -> dict[str, Any]:
    rec = _rig(monkeypatch, sigterm_in_loop=False)  # message loop just returns
    sm_closed = {"n": 0}
    real_close = StateManager.close

    async def sm_close(self: StateManager) -> None:
        sm_closed["n"] += 1
        await real_close(self)

    monkeypatch.setattr(StateManager, "close", sm_close)

    async def slow_cleanup() -> None:
        if send:  # docker restart / stop arrives while the web server stops
            os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.sleep(0.5)

    rec["web"].cleanup.side_effect = slow_cleanup
    try:
        main_mod.main()
        rec["exc"] = None
    except BaseException as exc:
        rec["exc"] = exc
    finally:
        _restore()
    rec["sm_close"] = sm_closed["n"]
    return rec


def test_sigterm_during_broker_loss_cleanup_finishes_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rec = _cleanup_then_sigterm(monkeypatch, send=True)
    calls = {
        "state_manager.close": rec["sm_close"],
        "iot.stop": rec["iot"].stop.await_count,
        "lan.stop": rec["lan"].stop.await_count,
        "mqtt.disconnect": rec["mqtt"].disconnect.await_count,
    }
    assert all(v == 1 for v in calls.values()), calls


def test_control_broker_loss_cleanup_without_signal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rec = _cleanup_then_sigterm(monkeypatch, send=False)
    calls = {
        "state_manager.close": rec["sm_close"],
        "iot.stop": rec["iot"].stop.await_count,
        "lan.stop": rec["lan"].stop.await_count,
        "mqtt.disconnect": rec["mqtt"].disconnect.await_count,
    }
    assert all(v == 1 for v in calls.values()), calls
