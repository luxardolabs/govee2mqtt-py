"""Startup and shutdown edge cases (a signal during LAN discovery, a startup failure,
a loop without signal support) and work-mode definitions with non-finite numbers."""

from __future__ import annotations

import asyncio
import gc
import os
import signal
import threading
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

import app.main as main_mod
from app.platform_api.models import (
    DeviceCapability,
    DeviceCapabilityKind,
    DeviceParameters,
    DeviceType,
    EnumOption,
    StructField,
)
from app.service.state_manager import StateManager
from tests.test_mqtt_command_hardening import REAL_ID, REAL_TOPIC, _add, _onoff, _rig
from tests.test_shutdown_and_read_ordering import _patch_run

REAL_START_LAN = main_mod.start_lan_client


def _restore() -> None:
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, signal.SIG_DFL)


# ---------------------------------------------------------------- 1. SIGTERM during LAN discovery wait


class FakeLan:
    instances: list[FakeLan] = []

    def __init__(self, **_kw: Any) -> None:
        self.stop_calls = 0
        self.discovered_count = 0
        FakeLan.instances.append(self)

    async def start(self, _cb: Any) -> None:
        return None

    async def stop(self) -> None:
        self.stop_calls += 1


def _lan_rig(monkeypatch: pytest.MonkeyPatch, sigterm_in_loop: bool) -> FakeLan:
    FakeLan.instances.clear()
    _patch_run(monkeypatch, sigterm=sigterm_in_loop)
    cfg = vars(main_mod)["Config"]()  # _patch_run replaced it with a mock factory
    cfg.lan_enabled = True
    cfg.lan_disco_timeout = 0.3 if sigterm_in_loop else 30
    monkeypatch.setattr(main_mod, "start_lan_client", REAL_START_LAN)
    monkeypatch.setattr(main_mod, "LanClient", FakeLan)
    try:
        if not sigterm_in_loop:
            # docker stop during the LAN discovery wait (lan_disco_timeout s)
            orig_sleep = asyncio.sleep

            async def sleep(delay: float, *a: Any) -> Any:
                if delay == 30:
                    os.kill(os.getpid(), signal.SIGTERM)
                return await orig_sleep(min(delay, 5), *a)

            monkeypatch.setattr("app.main.asyncio.sleep", sleep)
        main_mod.main()
    finally:
        _restore()
    return FakeLan.instances[0]


def test_sigterm_during_lan_discovery_stops_lan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lan = _lan_rig(monkeypatch, sigterm_in_loop=False)
    assert lan.stop_calls == 1, f"LAN client stop() calls: {lan.stop_calls}"


def test_control_sigterm_in_loop_stops_lan(monkeypatch: pytest.MonkeyPatch) -> None:
    lan = _lan_rig(monkeypatch, sigterm_in_loop=True)
    assert lan.stop_calls == 1


# ---------------------------------------------------------------- 2. exit status after MQTT gives up


def _patch_mod(monkeypatch: pytest.MonkeyPatch, mod: Any) -> MagicMock:
    cfg = MagicMock()
    cfg.temperature_scale = "C"
    monkeypatch.setattr(mod, "Config", lambda: cfg)
    monkeypatch.setattr(mod, "GoveeApiClient", lambda *_a: AsyncMock())
    monkeypatch.setattr(StateManager, "enumerate_devices", AsyncMock())
    monkeypatch.setattr(mod, "start_lan_client", AsyncMock(return_value=None))
    monkeypatch.setattr(mod, "start_iot_client", AsyncMock(return_value=None))
    mqtt = MagicMock()
    mqtt.connect = AsyncMock(
        side_effect=ConnectionError(
            "Failed to connect to MQTT broker after 30 attempts"
        )
    )
    mqtt.disconnect = AsyncMock()
    monkeypatch.setattr(mod, "MqttClient", lambda **_k: mqtt)
    monkeypatch.setattr(mod, "configure_logging", lambda **_k: None)
    return mqtt


def _exit_status(mod: Any) -> str:
    try:
        mod.main()
    except SystemExit as exc:
        return f"SystemExit({exc.code})"
    except BaseException as exc:  # uncaught: the interpreter exits 1
        return f"nonzero ({type(exc).__name__})"
    finally:
        _restore()
    return "exit 0"


def test_mqtt_gives_up_exits_nonzero(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_mod(monkeypatch, main_mod)
    status = _exit_status(main_mod)
    assert status != "exit 0", status


def test_a_failed_start_is_reported_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """asyncio adds its own error for a failed task nobody read, once the task is collected."""
    _patch_mod(monkeypatch, main_mod)
    assert _exit_status(main_mod) == "SystemExit(1)"
    gc.collect()
    assert "Stopping after an error" in caplog.text
    assert "never retrieved" not in caplog.text


def _run_in(thread: bool, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    closed = _patch_run(monkeypatch, sigterm=False)  # broker loss ends the loop
    mqtt = vars(main_mod)["MqttClient"]()
    out: dict[str, Any] = {}

    def go() -> None:
        try:
            asyncio.run(main_mod.run())
            out["exc"] = None
        except BaseException as exc:
            out["exc"] = repr(exc)

    if thread:
        t = threading.Thread(target=go)
        t.start()
        t.join(30)
    else:
        go()
        _restore()
    out["router.close"] = closed.call_count
    out["mqtt.disconnect"] = mqtt.disconnect.await_count
    return out


def test_run_off_main_thread_still_cleans_up(monkeypatch: pytest.MonkeyPatch) -> None:
    out = _run_in(True, monkeypatch)
    assert out["router.close"] == 1 and out["mqtt.disconnect"] == 1, out


def test_control_run_on_main_thread_cleans_up(monkeypatch: pytest.MonkeyPatch) -> None:
    out = _run_in(False, monkeypatch)
    assert out["router.close"] == 1 and out["mqtt.disconnect"] == 1, out


# ---------------------------------------------------------------- 4. non-finite work-mode option


def _wm_cap(value: Any) -> DeviceCapability:
    return DeviceCapability(
        kind=DeviceCapabilityKind.WORK_MODE,
        instance="workMode",
        parameters=DeviceParameters(
            data_type="STRUCT",
            fields=[
                StructField(
                    field_name="workMode",
                    data_type="ENUM",
                    options=[
                        EnumOption(name="Low", value=1),
                        EnumOption(name="Auto", value=value),
                    ],
                ),
                StructField(field_name="modeValue", data_type="ENUM"),
            ],
        ),
    )


async def _humidifier_registered(value: Any) -> tuple[bool, list[str]]:
    sm, router, mqtt, _api = _rig()
    _add(
        sm,
        REAL_ID,
        [_onoff("powerSwitch", DeviceCapabilityKind.ON_OFF), _wm_cap(value)],
        device_type=DeviceType.HUMIDIFIER,
        sku="H7141",
    )
    await router.register_with_hass()
    topics = mqtt.topics()
    return f"gv2mqtt/humidifier/{REAL_TOPIC}/state" in topics, topics


async def test_infinite_work_mode_option_keeps_humidifier() -> None:
    ok, topics = await _humidifier_registered(float("inf"))
    assert ok, topics


async def test_nan_work_mode_option_keeps_humidifier() -> None:
    ok, topics = await _humidifier_registered(float("nan"))
    assert ok, topics


async def test_control_finite_work_mode_option() -> None:
    ok, topics = await _humidifier_registered(2)
    assert ok, topics
