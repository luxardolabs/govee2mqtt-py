"""Shutdown on a signal, the order and count of Platform API reads around commands,
and heater ranges too narrow to hold a whole degree of the user's unit."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

import app.main as main_mod
import app.service.state_manager as sm_mod
from app.hass.mqtt_client import AVAILABILITY_TOPIC, MqttClient
from app.hass.router import HassRouter
from app.hass.temperature import settable_unit, target_temperature_range
from app.lan_api.client import LanClient
from app.lan_api.models import LanDevice
from app.platform_api.models import (
    DeviceCapability,
    DeviceCapabilityKind,
    DeviceCapabilityState,
    DeviceParameters,
    DeviceType,
    HttpDeviceState,
    IntegerRange,
    StructField,
)
from app.service.state_manager import StateManager
from tests.test_mqtt_command_hardening import (
    REAL_ID,
    REAL_TOPIC,
    _add,
    _light_caps,
    _onoff,
    _rig,
)
from tests.test_state_freshness_and_reconnects import _state

# ======================================================================
# 1. Inward rounding collapses a narrow range: low > high
# ======================================================================


def _heater(lo: int, hi: int, unit: str) -> list[DeviceCapability]:
    return [
        _onoff("powerSwitch", DeviceCapabilityKind.ON_OFF),
        DeviceCapability(
            kind=DeviceCapabilityKind.TEMPERATURE_SETTING,
            instance="targetTemperature",
            parameters=DeviceParameters(
                data_type="STRUCT",
                fields=[
                    StructField(
                        field_name="temperature",
                        data_type="INTEGER",
                        range=IntegerRange(min=lo, max=hi, precision=1),
                    ),
                    StructField(
                        field_name="unit", data_type="ENUM", default_value=unit
                    ),
                ],
            ),
        ),
    ]


@pytest.mark.parametrize(
    ("lo", "hi", "dev_unit", "ha_unit", "device_short"),
    [
        (63, 64, "Fahrenheit", "C", "F"),
        (16, 16, "Celsius", "F", "C"),
        (60, 60, "Fahrenheit", "C", "F"),
    ],
)
def test_range_without_a_whole_degree_falls_back_to_the_device_unit(
    lo: int, hi: int, dev_unit: str, ha_unit: str, device_short: str
) -> None:
    cap = _heater(lo, hi, dev_unit)[1]
    assert target_temperature_range(cap, ha_unit) is None
    assert settable_unit(cap, ha_unit) == device_short
    assert target_temperature_range(cap, device_short) == (lo, hi)


def test_control_wide_range_ok() -> None:
    cap = _heater(18, 27, "Celsius")[1]
    assert target_temperature_range(cap, "F") == (65, 80)


async def _command_c(lo_f: int, hi_f: int) -> list[Any]:
    sm, router, mqtt, api = _rig()
    sm.temperature_scale = "C"
    _add(sm, REAL_ID, _heater(lo_f, hi_f, "Fahrenheit"), device_type=DeviceType.HEATER)
    for v in ("0", "100", "17"):
        await router.dispatch_message(
            f"gv2mqtt/{REAL_TOPIC}/set-temperature/targetTemperature/C", v
        )
    return [c.args[2:] for c in api.set_target_temperature.await_args_list]


async def test_collapsed_range_command_stays_in_device_range() -> None:
    sent = await _command_c(63, 64)
    as_f = [round(v * 9 / 5 + 32, 2) for v, u in sent]
    assert all(63 <= f <= 64 for f in as_f), (
        f"device range 63-64 F; commands sent {sent} = {as_f} F"
    )


async def test_control_command_in_range() -> None:
    sent = await _command_c(41, 95)
    as_f = [round(v * 9 / 5 + 32, 2) for v, u in sent]
    assert sent and all(41 <= f <= 95 for f in as_f), (sent, as_f)


async def _disco(lo_f: int, hi_f: int) -> list[dict[str, Any]]:
    sm, router, mqtt, api = _rig()
    sm.temperature_scale = "C"
    dev = _add(
        sm, REAL_ID, _heater(lo_f, hi_f, "Fahrenheit"), device_type=DeviceType.HEATER
    )
    info = dev.http_device_info
    assert info is not None
    regs: dict[str, list[str]] = {"temperature": []}
    await router._register_temperature_entities(dev, info.capabilities[1], regs, [])
    return [json.loads(p) for t, p, _ in mqtt.published if t.endswith("/config")]


async def test_collapsed_range_discovery_min_le_max() -> None:
    cfgs = await _disco(63, 64)
    assert cfgs and all(c["min"] <= c["max"] for c in cfgs), [
        (c["min"], c["max"]) for c in cfgs
    ]


async def test_control_discovery_min_le_max() -> None:
    cfgs = await _disco(41, 95)
    assert cfgs and all(c["min"] <= c["max"] for c in cfgs)


# ======================================================================
# 2. after_command: free LAN control -> one Platform read per command
# ======================================================================


def _silent_lan_rig() -> tuple[Any, Any, Any, Any]:
    """LAN device that takes commands (UDP) but never answers devStatus."""
    sm, router, mqtt, api = _rig()
    dev = _add(sm, REAL_ID, _light_caps())
    lan = LanClient()
    sock = MagicMock(spec=socket.socket)
    lan._sender_sock = sock
    dev.set_lan_device(LanDevice(ip="10.0.0.5", device=REAL_ID, sku="H6072"))
    sm.lan_client = lan

    async def get_state(info: Any) -> Any:
        await asyncio.sleep(0.05)
        return _state(1)

    api.get_device_state.side_effect = get_state
    return sm, router, dev, api


N = 20


async def test_burst_of_commands_reads_platform_once_per_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sm_mod, "LAN_POLL_TIMEOUT", 0.05)
    sm, router, dev, api = _silent_lan_rig()
    await asyncio.gather(
        *(
            router.dispatch_message(
                f"gv2mqtt/light/{REAL_TOPIC}/command",
                json.dumps({"brightness": 10 + i}),
            )
            for i in range(N)
        )
    )
    controls = api.set_brightness.await_count
    reads = api.get_device_state.await_count
    assert reads <= 2, (
        f"{N} LAN brightness commands: {controls} Platform control calls, "
        f"{reads} Platform state reads"
    )


async def test_control_burst_of_refreshes_coalesced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sm_mod, "LAN_POLL_TIMEOUT", 0.05)
    sm, router, dev, api = _silent_lan_rig()
    await sm.poll_device(dev)
    await asyncio.gather(
        *(
            router.dispatch_message(f"gv2mqtt/{REAL_TOPIC}/request-platform-data", "")
            for _ in range(N)
        )
    )
    assert api.get_device_state.await_count <= 2


# ======================================================================
# 3. Out-of-order reads: a periodic read that started before the command
#    lands after the post-command read and overwrites the fresh state
# ======================================================================


def _power(dev: Any) -> Any:
    st = dev.http_device_state
    assert st is not None
    cap = st.capability_by_instance("powerSwitch")
    assert cap is not None
    return cap.state["value"]


async def test_periodic_read_in_flight_does_not_overwrite_post_command_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sm_mod, "PLATFORM_STATE_MIN_INTERVAL", 0.2)
    sm, router, mqtt, api = _rig()
    dev = _add(sm, REAL_ID, _light_caps())
    cloud = {"power": 0}
    first = asyncio.Event()
    release = asyncio.Event()
    calls = {"n": 0}

    async def get_state(info: Any) -> Any:
        calls["n"] += 1
        snap = cloud["power"]
        if calls["n"] == 1:  # periodic read: slow
            first.set()
            await release.wait()
        return _state(snap)

    async def set_power(info: Any, on: bool) -> dict[str, Any]:
        cloud["power"] = 1 if on else 0
        return {}

    api.get_device_state.side_effect = get_state
    api.set_power_state.side_effect = set_power

    periodic = asyncio.create_task(sm.poll_all_devices())
    await first.wait()
    await router.dispatch_message(
        f"gv2mqtt/light/{REAL_TOPIC}/command", json.dumps({"state": "ON"})
    )
    release.set()
    await periodic
    await asyncio.gather(*router._refresh_tasks.values())
    power = _power(dev)
    assert power == 1, (
        f"cloud is ON after the command; device state says {power} "
        f"(reads: {calls['n']})"
    )


async def test_control_sequential_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sm_mod, "PLATFORM_STATE_MIN_INTERVAL", 0.2)
    sm, router, mqtt, api = _rig()
    dev = _add(sm, REAL_ID, _light_caps())
    cloud = {"power": 0}

    async def get_state(info: Any) -> Any:
        return _state(cloud["power"])

    async def set_power(info: Any, on: bool) -> dict[str, Any]:
        cloud["power"] = 1 if on else 0
        return {}

    api.get_device_state.side_effect = get_state
    api.set_power_state.side_effect = set_power
    await sm.poll_all_devices()
    await router.dispatch_message(
        f"gv2mqtt/light/{REAL_TOPIC}/command", json.dumps({"state": "ON"})
    )
    await asyncio.gather(*router._refresh_tasks.values())
    assert _power(dev) == 1


# ======================================================================
# 4. SIGTERM: run()'s finally (router.close and the rest) never executes
# ======================================================================


def _patch_run(monkeypatch: pytest.MonkeyPatch, sigterm: bool) -> MagicMock:
    closed = MagicMock()

    async def close(self: HassRouter) -> None:
        closed()

    monkeypatch.setattr(HassRouter, "close", close)
    cfg = MagicMock()
    cfg.temperature_scale = "C"
    monkeypatch.setattr(main_mod, "Config", lambda: cfg)
    monkeypatch.setattr(main_mod, "GoveeApiClient", lambda *_a: AsyncMock())
    monkeypatch.setattr(StateManager, "enumerate_devices", AsyncMock())
    monkeypatch.setattr(main_mod, "start_lan_client", AsyncMock(return_value=None))
    monkeypatch.setattr(main_mod, "start_iot_client", AsyncMock(return_value=None))
    mqtt = MagicMock()
    mqtt.connect = AsyncMock()
    mqtt.subscribe = AsyncMock()
    mqtt.disconnect = AsyncMock()
    monkeypatch.setattr(main_mod, "MqttClient", lambda **_k: mqtt)
    monkeypatch.setattr(
        main_mod, "start_web_server", AsyncMock(return_value=AsyncMock())
    )
    monkeypatch.setattr(main_mod, "HASS_REGISTER_DELAY", 0)
    monkeypatch.setattr(HassRouter, "register_with_hass", AsyncMock())

    async def poll(*_a: Any) -> None:
        await asyncio.sleep(3600)

    monkeypatch.setattr(main_mod, "periodic_state_poll", poll)
    monkeypatch.setattr(main_mod, "periodic_device_discovery", poll)

    async def loop_(*_a: Any) -> None:
        await asyncio.sleep(0.05)
        if sigterm:
            os.kill(os.getpid(), signal.SIGTERM)
            await asyncio.sleep(5)
        # else: broker disconnect ends the message loop

    monkeypatch.setattr(main_mod, "mqtt_message_loop", loop_)
    monkeypatch.setattr(main_mod, "configure_logging", lambda **_k: None)
    return closed


def test_sigterm_runs_shutdown_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    closed = _patch_run(monkeypatch, sigterm=True)
    try:
        main_mod.main()  # a stopped loop would raise RuntimeError here
    finally:
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, signal.SIG_DFL)
    assert closed.call_count == 1, "SIGTERM shutdown never called router.close()"


def test_control_mqtt_disconnect_runs_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    closed = _patch_run(monkeypatch, sigterm=False)
    main_mod.main()
    assert closed.call_count == 1


# ---------------------------------------------------------------- re-registration and heater state


def _heater_state(value: int, unit: str = "Celsius") -> HttpDeviceState:
    return HttpDeviceState(
        sku="H6072",
        device=REAL_ID,
        capabilities=[
            DeviceCapabilityState(
                kind=DeviceCapabilityKind.TEMPERATURE_SETTING,
                instance="targetTemperature",
                state={"value": {"targetTemperature": value, "unit": unit}},
            ),
        ],
    )


async def _advise_count(registrations: int) -> int:
    sm, router, mqtt, api = _rig()
    dev = _add(sm, REAL_ID, _heater(5, 35, "Celsius"), device_type=DeviceType.HEATER)
    dev.set_http_device_state(_heater_state(22))
    for _ in range(registrations):
        await router.register_with_hass()
    mqtt.published.clear()
    await router.notify_device_state(dev)
    advise = f"gv2mqtt/{REAL_TOPIC}/advise-set-temperature"
    return sum(1 for t, _p, _r in mqtt.published if t == advise)


async def test_reregistration_does_not_multiply_temperature_publishes() -> None:
    assert await _advise_count(5) == 1


async def test_control_single_registration_one_publish() -> None:
    assert await _advise_count(1) == 1


async def _advise_after_command(
    scale: str, cmd: str
) -> tuple[dict[str, Any], list[str]]:
    sm, router, mqtt, api = _rig()
    sm.temperature_scale = scale
    _add(sm, REAL_ID, _heater(5, 35, "Celsius"), device_type=DeviceType.HEATER)

    async def get_state(info: Any) -> HttpDeviceState:
        return _heater_state(22)  # the cloud reports 22 C (71.6 F)

    api.get_device_state.side_effect = get_state
    await router.register_with_hass()
    cfg: dict[str, Any] = next(
        json.loads(p)
        for t, p, _ in mqtt.published
        if t.endswith("/config") and "temperature-targetTemperature" in t
    )
    mqtt.published.clear()
    await router.dispatch_message(cfg["command_topic"], cmd)
    await asyncio.gather(*router._refresh_tasks.values())
    advise = [
        p
        for t, p, _ in mqtt.published
        if t == f"gv2mqtt/{REAL_TOPIC}/advise-set-temperature"
    ]
    return cfg, advise


async def test_heater_state_is_published_in_the_entity_unit() -> None:
    cfg, advise = await _advise_after_command("F", "72")
    assert cfg["unit_of_measurement"] == "\u00b0F"
    assert advise == ["72", "72"]  # the command's echo, then the device's 22 C as F


async def test_control_heater_state_same_unit() -> None:
    cfg, advise = await _advise_after_command("C", "22")
    assert advise == ["22", "22"]


# ---------------------------------------------------------------- shutdown


async def test_no_platform_read_after_shutdown(monkeypatch: pytest.MonkeyPatch) -> None:
    """run()'s cleanup cancels the queued read; nothing reaches the closed client."""
    monkeypatch.setattr(sm_mod, "PLATFORM_STATE_MIN_INTERVAL", 0.3)
    sm, router, mqtt, api = _rig()
    dev = _add(sm, REAL_ID, _light_caps())
    closed = {"v": False}
    after = {"n": 0}

    async def get_state(info: Any) -> HttpDeviceState:
        if closed["v"]:
            after["n"] += 1
        return HttpDeviceState(sku=info.sku, device=info.device, capabilities=[])

    api.get_device_state.side_effect = get_state
    await sm.poll_device(dev)  # the next read waits out the window
    await router.dispatch_message(f"gv2mqtt/{REAL_TOPIC}/request-platform-data", "")
    await asyncio.sleep(0.01)
    await router.close()
    await sm.close()
    closed["v"] = True
    await asyncio.sleep(0.4)
    assert after["n"] == 0


async def test_clean_disconnect_publishes_offline_first() -> None:
    """A clean MQTT DISCONNECT discards the last will, so offline is published first."""
    client = MqttClient("broker")
    calls: list[tuple[str, Any]] = []
    fake = MagicMock()
    fake.publish = AsyncMock(
        side_effect=lambda topic, payload, **kw: calls.append((topic, payload))
    )
    fake.__aexit__ = AsyncMock(side_effect=lambda *a: calls.append(("exit", None)))
    client._client = fake
    await client.disconnect()
    assert calls == [(AVAILABILITY_TOPIC, "offline"), ("exit", None)]
