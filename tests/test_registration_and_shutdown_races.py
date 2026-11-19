"""Shutdown publishing offline, re-registration cancelled midway, absurd cloud
temperatures, and web requests in flight at shutdown."""

from __future__ import annotations

import asyncio
import contextlib
import socket
import time
from pathlib import Path
from typing import Any

import aiohttp
import pytest

import app.hass.router as router_mod
import app.service.state_manager as sm_mod
from app.platform_api.models import (
    DeviceCapabilityKind,
    DeviceCapabilityState,
    DeviceType,
    HttpDeviceState,
)
from app.web.server import WEB_SHUTDOWN_TIMEOUT, start_web_server
from tests.test_mqtt_command_hardening import (
    REAL_ID,
    REAL_TOPIC,
    _add,
    _light_caps,
    _rig,
)
from tests.test_shutdown_and_read_ordering import _heater

# ---------------------------------------------------------------- re-registration cancelled mid-device


def _heater_state(value: Any, device: str = REAL_ID) -> HttpDeviceState:
    return HttpDeviceState(
        sku="H6072",
        device=device,
        capabilities=[
            DeviceCapabilityState(
                kind=DeviceCapabilityKind.TEMPERATURE_SETTING,
                instance="targetTemperature",
                state={"value": {"targetTemperature": value, "unit": "Celsius"}},
            ),
        ],
    )


async def _reregister_cancelled(
    monkeypatch: pytest.MonkeyPatch, second_online: bool
) -> list[str]:
    monkeypatch.setattr(router_mod, "HASS_REGISTER_DELAY", 0.3)
    sm, router, mqtt, api = _rig()
    dev = _add(sm, REAL_ID, _heater(5, 35, "Celsius"), device_type=DeviceType.HEATER)
    dev.set_http_device_state(_heater_state(22))
    await router.register_with_hass()

    gate = asyncio.Event()
    hit = asyncio.Event()
    hold = {"on": True}
    orig = mqtt.publish

    async def publish(
        topic: str, payload: Any, qos: int = 0, retain: bool = False
    ) -> None:
        # the re-registration's button config publish is slow (broker backpressure)
        if hold["on"] and "/button/" in topic:
            hit.set()
            await gate.wait()
        await orig(topic, payload, qos, retain)

    monkeypatch.setattr(mqtt, "publish", publish)
    await router.dispatch_message("homeassistant/status", "online")
    await hit.wait()
    hold["on"] = False
    if second_online:
        # HA restarts again (or any broker client publishes "online")
        await router.dispatch_message("homeassistant/status", "online")
        await asyncio.sleep(0.05)
    else:
        gate.set()
        task = router._reregister_task
        assert task is not None
        await task
    mqtt.published.clear()
    await router.notify_device_state(dev)  # the periodic poll's publish
    await router.close()
    advise = f"gv2mqtt/{REAL_TOPIC}/advise-set-temperature"
    return [p for t, p, _ in mqtt.published if t == advise]


async def test_cancelled_reregistration_keeps_the_heater_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert await _reregister_cancelled(monkeypatch, second_online=True) == ["22"]


async def test_control_completed_reregistration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert await _reregister_cancelled(monkeypatch, second_online=False) == ["22"]


# ---------------------------------------------------------------- non-finite heater state


OTHER_ID = "11:22:33:44:55:66:77:88"
OTHER_TOPIC = "1122334455667788"


async def _two_heaters(first_value: Any) -> list[str]:
    sm, router, mqtt, api = _rig()
    sm.temperature_scale = "F"
    a = _add(sm, REAL_ID, _heater(5, 35, "Celsius"), device_type=DeviceType.HEATER)
    b = _add(sm, OTHER_ID, _heater(5, 35, "Celsius"), device_type=DeviceType.HEATER)
    await router.register_with_hass()
    a.set_http_device_state(_heater_state(first_value))
    b.set_http_device_state(_heater_state(22, OTHER_ID))
    mqtt.published.clear()
    await router.register_with_hass()  # HA restart re-registration: must not raise
    return [t for t, _p, _ in mqtt.published if t.endswith("advise-set-temperature")]


async def test_absurd_cloud_temperature_does_not_stop_other_devices() -> None:
    topics = await _two_heaters(1e308)  # a valid JSON number from the cloud
    assert f"gv2mqtt/{OTHER_TOPIC}/advise-set-temperature" in topics


async def test_control_normal_cloud_temperature() -> None:
    topics = await _two_heaters(22)
    assert f"gv2mqtt/{OTHER_TOPIC}/advise-set-temperature" in topics


# ---------------------------------------------------------------- web request across shutdown


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port: int = s.getsockname()[1]
    s.close()
    return port


async def _shutdown_with_web(in_flight: bool, control_s: float) -> tuple[int, float]:
    sm, router, mqtt, api = _rig()
    dev = _add(sm, REAL_ID, _light_caps())
    closed = {"v": False, "after": 0}

    async def get_state(info: Any) -> HttpDeviceState:
        if closed["v"]:
            closed["after"] += 1
        return HttpDeviceState(sku=info.sku, device=info.device, capabilities=[])

    async def set_power(info: Any, on: bool) -> dict[str, Any]:
        await asyncio.sleep(control_s)
        return {}

    api.get_device_state.side_effect = get_state
    api.set_power_state.side_effect = set_power
    port = _free_port()
    runner = await start_web_server(sm, router, port, Path("/nonexistent"))
    req = None
    sess = aiohttp.ClientSession()
    if in_flight:
        req = asyncio.create_task(
            sess.post(
                f"http://127.0.0.1:{port}/api/device/{REAL_TOPIC}/power/on", json={}
            )
        )
        await asyncio.sleep(0.2)  # the handler is inside the Platform control call
    # run()'s finally, in order: the web server first, then the router and state
    t0 = time.monotonic()
    await runner.cleanup()
    dt = time.monotonic() - t0
    await router.close()
    await sm.close()
    closed["v"] = True
    if req is not None:
        with contextlib.suppress(Exception):
            await req
    await sm.poll_device(dev)  # anything asking after close gets no read
    await sess.close()
    return closed["after"], dt


async def test_web_request_at_shutdown_makes_no_platform_read() -> None:
    after, dt = await _shutdown_with_web(True, 2.0)
    assert after == 0, f"{after} Platform read(s) after sm.close(); cleanup {dt:.2f}s"
    assert dt < WEB_SHUTDOWN_TIMEOUT + 1.0  # well inside Docker's 10 s stop timeout


async def test_control_no_request_in_flight() -> None:
    after, dt = await _shutdown_with_web(False, 2.0)
    assert after == 0 and dt < 0.5


async def test_web_control_answers_without_waiting_for_the_queued_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The refresh after a web command runs in the background, like the MQTT path."""
    monkeypatch.setattr(sm_mod, "PLATFORM_STATE_MIN_INTERVAL", 3.0)
    sm, router, mqtt, api = _rig()
    dev = _add(sm, REAL_ID, _light_caps())

    async def get_state(info: Any) -> HttpDeviceState:
        return HttpDeviceState(sku=info.sku, device=info.device, capabilities=[])

    api.get_device_state.side_effect = get_state
    api.set_power_state.return_value = {}
    await sm.poll_device(dev)  # the next read must wait out the window
    port = _free_port()
    runner = await start_web_server(sm, router, port, Path("/nonexistent"))
    try:
        async with aiohttp.ClientSession() as sess:
            t0 = time.monotonic()
            resp = await sess.post(
                f"http://127.0.0.1:{port}/api/device/{REAL_TOPIC}/power/on", json={}
            )
            elapsed = time.monotonic() - t0
            assert resp.status == 200
        assert elapsed < 1.0, elapsed
    finally:
        await runner.cleanup()
        await router.close()
        await sm.close()
