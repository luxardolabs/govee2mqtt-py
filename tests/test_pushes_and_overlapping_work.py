"""Error answers, partial pushes and overlapping work, each case beside a control."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

import app.main as main_mod
import app.service.state_manager as sm_mod
from app.config import Config
from app.device.device import Device
from app.iot_api.models import parse_iot_packet
from app.lan_api.client import LanClient
from app.platform_api.client import SERVER, GoveeApiClient, GoveeListRefusedError
from app.platform_api.models import HttpDeviceState
from app.service.state_manager import StateManager
from tests.test_account_changes_and_switches import (
    LAMP,
    LIGHT_STATE,
    SWITCH_COMMAND,
    TOPIC,
    Rig,
    _cloud_state,
    _lamp,
)

ENTRY = {"sku": "H6072", "device": LAMP, "deviceName": "Lamp"}
GOOD_LIST = {"code": 200, "message": "ok", "data": [ENTRY]}


@pytest.fixture(autouse=True)
def _fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sm_mod, "PLATFORM_STATE_MIN_INTERVAL", 0.0)
    monkeypatch.setenv("GOVEE_API_KEY", "k")
    monkeypatch.setenv("GOVEE_MQTT_HOST", "h")
    monkeypatch.setenv("GOVEE_LAN_DISCO_TIMEOUT", "0")


def _cloud(answer: Callable[[], httpx.Response]) -> GoveeApiClient:
    api = GoveeApiClient("key")
    api._client = httpx.AsyncClient(
        base_url=SERVER, transport=httpx.MockTransport(lambda _r: answer())
    )
    return api


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (500, {"code": 500, "message": "error", "data": []}),  # control
        (200, {"code": 500, "message": "error", "data": []}),
        (200, {"code": 429, "message": "Too many requests", "data": []}),
    ],
)
async def test_an_error_answer_is_not_an_account_without_the_device(
    status: int, body: dict[str, Any]
) -> None:
    answers = [httpx.Response(200, json=GOOD_LIST)]
    api = _cloud(
        lambda: answers.pop() if answers else httpx.Response(status, json=body)
    )
    sm = StateManager(api)
    await sm.enumerate_devices()
    for _ in range(3):
        try:
            await sm.enumerate_devices()
        except httpx.HTTPStatusError, GoveeListRefusedError:
            continue
    await api.close()
    assert sm.get_device_by_id(LAMP) is not None


async def _push(rig: Rig, state: dict[str, Any]) -> Device:
    """What main.start_iot_client's callback does with one push."""
    packet = parse_iot_packet(
        json.dumps({"sku": "H6072", "device": LAMP, "state": state})
    )
    assert packet is not None
    lamp = rig.sm.get_device_by_id(LAMP)
    assert lamp is not None
    lamp.apply_iot_packet(packet)
    await rig.router.notify_device_state(lamp)
    return lamp


async def test_a_full_push_for_an_unread_light_is_published() -> None:  # control
    rig = Rig()
    await rig.sm.enumerate_devices()
    await _push(rig, {"onOff": 1, "brightness": 40, "color": {"r": 9, "g": 8, "b": 7}})
    assert json.loads(rig.last(LIGHT_STATE))["brightness"] == 40


@pytest.mark.parametrize("state", [{}, {"result": 1}])
async def test_a_push_without_a_light_value_is_not_a_read(
    state: dict[str, Any],
) -> None:
    rig = Rig()
    await rig.sm.enumerate_devices()
    await _push(rig, state)
    assert rig.last(LIGHT_STATE) is None


async def test_a_partial_push_for_an_unread_light_invents_no_brightness() -> None:
    rig = Rig()
    await rig.sm.enumerate_devices()
    await _push(rig, {"onOff": 1})
    published = rig.last(LIGHT_STATE)
    assert published is None or json.loads(published).get("brightness") != 0


async def test_a_push_without_a_light_value_leaves_the_read_time() -> None:
    rig = Rig()
    await rig.sm.enumerate_devices()
    lamp = rig.sm.get_device_by_id(LAMP)
    assert lamp is not None
    lamp.set_http_device_state(_cloud_state(1))
    before = lamp.device_state()
    await _push(rig, {})
    after = lamp.device_state()
    assert before is not None and after is not None
    assert (after.source, after.updated) == (before.source, before.updated)


@pytest.mark.parametrize("kelvin", [0, 4000])  # 0: control
async def test_a_color_push_shows_the_color(kelvin: int) -> None:
    rig = Rig()
    await rig.sm.enumerate_devices()
    lamp = rig.sm.get_device_by_id(LAMP)
    assert lamp is not None
    values = {"powerSwitch": 1, "brightness": 50, "colorTemperatureK": kelvin}
    caps = [
        {"type": "devices.capabilities.x", "instance": k, "state": {"value": v}}
        for k, v in values.items()
    ]
    lamp.set_http_device_state(
        HttpDeviceState.model_validate(
            {"sku": "H6072", "device": LAMP, "capabilities": caps}
        )
    )
    await _push(rig, {"color": {"r": 255, "g": 0, "b": 0}})
    published = json.loads(rig.last(LIGHT_STATE))
    assert published.get("color") == {"r": 255, "g": 0, "b": 0}, published


@pytest.mark.parametrize("overlap", [False, True])
async def test_a_switch_command_is_checked_soon_when_a_read_fails_across_it(
    overlap: bool,
) -> None:
    rig = Rig()
    await rig.on_the_lan()
    await rig.router.register_with_hass()
    started, let_go = asyncio.Event(), asyncio.Event()

    async def hang(_info: object) -> HttpDeviceState:
        started.set()
        await let_go.wait()
        raise RuntimeError("timed out")

    rig.api.get_device_state.side_effect = hang
    read = asyncio.create_task(rig.sm.read_due_switches())
    await started.wait()
    if not overlap:
        let_go.set()
        await read
    await rig.router.dispatch_message(SWITCH_COMMAND, "OFF")
    let_go.set()
    await read
    await rig.settle()
    wait = rig.sm._switch_read_due[LAMP] - asyncio.get_running_loop().time()
    assert wait <= 10.0


@pytest.mark.parametrize("value", [1, ""])  # 1: control
async def test_an_offline_light_the_cloud_has_no_values_for_is_not_off(
    value: Any,
) -> None:
    rig = Rig()
    await rig.sm.enumerate_devices()
    lamp = rig.sm.get_device_by_id(LAMP)
    assert lamp is not None
    caps = [
        {"type": "devices.capabilities.x", "instance": i, "state": {"value": v}}
        for i, v in (("online", False), ("powerSwitch", value))
    ]
    lamp.set_http_device_state(
        HttpDeviceState.model_validate(
            {"sku": "H6072", "device": LAMP, "capabilities": caps}
        )
    )
    await rig.router.notify_device_state(lamp)
    published = rig.last(LIGHT_STATE)
    assert published is None or json.loads(published)["state"] == "ON"


async def _lan(
    monkeypatch: pytest.MonkeyPatch, rig: Rig
) -> tuple[LanClient, list[str]]:
    async def start(self: LanClient, callback: Any) -> None:
        self._on_device_discovered = callback

    monkeypatch.setattr(LanClient, "start", start)
    lan = await main_mod.start_lan_client(Config(), rig.sm)
    assert lan is not None
    sent: list[str] = []
    monkeypatch.setattr(lan, "_send_to_device", lambda ip, _data: sent.append(ip))
    return lan, sent


def _status(lan: LanClient, ip: str, on: int = 1) -> None:
    lan._handle_status_response(
        {
            "onOff": on,
            "brightness": 30,
            "color": {"r": 1, "g": 2, "b": 3},
            "colorTemInKelvin": 0,
        },
        ip,
    )


async def _scan(lan: LanClient, ip: str = "10.0.0.5") -> None:
    lan._handle_datagram(
        json.dumps(
            {"msg": {"cmd": "scan", "data": {"device": LAMP, "sku": "H6072"}}}
        ).encode(),
        (ip, 4001),
    )
    await asyncio.sleep(0.02)


@pytest.mark.parametrize("dropped", [False, True])
async def test_drop_while_the_probe_waits(
    monkeypatch: pytest.MonkeyPatch, dropped: bool
) -> None:
    rig = Rig()
    await rig.sm.enumerate_devices()
    lan, _ = await _lan(monkeypatch, rig)
    await _scan(lan)
    if dropped:
        rig.api.get_devices.return_value = []
        for _ in range(3):
            await rig.sm.enumerate_devices()
    _status(lan, "10.0.0.5")
    await asyncio.sleep(0.05)
    assert (lan.get_lan_device(LAMP) is None) is dropped
    assert (rig.sm.get_device_by_id(LAMP) is None) is dropped
    if dropped:
        rig.api.get_devices.return_value = [_lamp()]
        await rig.sm.enumerate_devices()
        await _scan(lan)
        _status(lan, "10.0.0.5")
        await asyncio.sleep(0.05)
        back = rig.sm.get_device_by_id(LAMP)
        assert back is not None and back.has_lan


async def test_drop_while_a_cloud_read_and_a_command_hold_it() -> None:
    rig = Rig()
    await rig.sm.enumerate_devices()
    await rig.router.register_with_hass()
    go = asyncio.Event()

    async def slow(*_a: object) -> HttpDeviceState:
        await go.wait()
        return _cloud_state(1)

    rig.api.get_device_state.side_effect = slow
    rig.api.set_power_state.side_effect = slow
    lamp = rig.sm.get_device_by_id(LAMP)
    assert lamp is not None
    read = asyncio.create_task(rig.sm.poll_device(lamp))
    cmd = asyncio.create_task(
        rig.router.dispatch_message(f"gv2mqtt/light/{TOPIC}/command", '{"state":"ON"}')
    )
    await asyncio.sleep(0.02)
    rig.api.get_devices.return_value = []
    for _ in range(3):
        await rig.sm.enumerate_devices()
    await rig.router.forget_removed_devices()
    go.set()
    await asyncio.gather(read, cmd)
    await rig.settle()
    assert rig.sm.all_devices() == []
    rig.api.get_devices.return_value = [_lamp()]
    await rig.sm.enumerate_devices()
    assert rig.router.has_unregistered_devices()
    rig.mqtt.published.clear()
    await rig.router.register_with_hass()
    assert rig.last(LIGHT_STATE) is None  # not read since it came back


async def test_close_during_switch_reads() -> None:
    rig = Rig()
    await rig.on_the_lan()
    hang = asyncio.Event()

    async def slow(_i: object) -> None:
        await hang.wait()

    rig.api.get_device_state.side_effect = slow
    task = asyncio.create_task(main_mod.periodic_switch_read(rig.sm, rig.router))
    await asyncio.sleep(0.02)
    task.cancel()
    await rig.router.close()
    await asyncio.wait_for(rig.sm.close(), 1)
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_failing_switch_reads_stay_within_the_quota(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cloud calls in a simulated day for one LAN light whose switch read always fails."""
    rig = Rig()
    await rig.on_the_lan()
    rig.api.get_device_state = AsyncMock(side_effect=RuntimeError("down"))
    now = [1000.0]
    loop = asyncio.get_running_loop()
    real = loop.time
    base = real()
    monkeypatch.setattr(loop, "time", lambda: now[0] + real() - base)
    for _ in range(17280):
        now[0] += 5
        await rig.sm.read_due_switches()
    assert rig.api.get_device_state.await_count <= 300


@pytest.mark.parametrize("known", [False, True])
async def test_an_iot_light_not_read_yet_is_read_from_the_cloud(known: bool) -> None:
    """A light that never sends a complete push would otherwise stay unknown."""
    rig = Rig()
    await rig.sm.enumerate_devices()
    lamp = rig.sm.get_device_by_id(LAMP)
    assert lamp is not None
    lamp.undoc_device_topic = "GD/lamp"
    rig.sm.iot_client = MagicMock(request_status=AsyncMock())
    if known:
        lamp.set_http_device_state(_cloud_state(1))
    await rig.sm.poll_device(lamp)
    assert rig.api.get_device_state.await_count == (0 if known else 1)
    assert lamp.is_known()
