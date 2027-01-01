"""What Home Assistant sees when a device comes back, and while one cloud read hangs."""

from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

import app.main as main_mod
import app.service.state_manager as sm_mod
from app.device.device import Device
from app.hass.router import HassRouter
from app.iot_api.models import parse_iot_packet
from app.lan_api.models import LanDevice
from app.platform_api.client import SERVER, GoveeApiClient
from app.platform_api.models import HttpDeviceInfo, HttpDeviceState
from app.service.state_manager import StateManager
from tests.test_account_changes_and_switches import (
    LAMP,
    LAN_STATUS,
    LIGHT_STATE,
    TOPIC,
    Rig,
    _lamp,
)
from tests.test_shutdown_and_read_ordering import _patch_run

DEVICE_TOPIC = f"gv2mqtt/availability/{TOPIC}"
OTHER = "AA:BB:CC:DD:EE:FF:00:22"
OTHER_TOPIC = f"gv2mqtt/availability/{OTHER.replace(':', '')}"


@pytest.fixture(autouse=True)
def _fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sm_mod, "PLATFORM_STATE_MIN_INTERVAL", 0.0)


def _answer(**values: object) -> HttpDeviceState:
    return HttpDeviceState.model_validate(
        {
            "sku": "H6072",
            "device": LAMP,
            "capabilities": [
                {"type": "devices.capabilities.x", "instance": i, "state": {"value": v}}
                for i, v in values.items()
            ],
        }
    )


async def _poll(rig: Rig) -> None:
    await rig.sm.poll_all_devices(rig.router.notify_device_state)


def _as_home_assistant_shows_it(rig: Rig) -> list[str]:
    """What an entity reads after each message: its last state, or unavailable."""
    shown: list[str] = []
    state, available = "unknown", False
    for topic, payload, _ in rig.mqtt.published:
        if topic == DEVICE_TOPIC:
            available = payload == "online"
        elif topic == LIGHT_STATE:
            state = json.loads(payload)["state"]
        else:
            continue
        now = state if available else "unavailable"
        if not shown or shown[-1] != now:
            shown.append(now)
    return shown


@pytest.mark.parametrize("power", [1, 0], ids=["control-back-on", "back-off"])
async def test_a_light_that_comes_back_never_shows_the_state_from_before(
    power: int,
) -> None:
    rig = Rig()
    await rig.sm.enumerate_devices()
    rig.api.get_device_state.return_value = _answer(online=True, powerSwitch=1)
    await _poll(rig)
    rig.api.get_device_state.return_value = _answer(online=False, powerSwitch="")
    await _poll(rig)
    before = len(_as_home_assistant_shows_it(rig))
    rig.api.get_device_state.return_value = _answer(online=True, powerSwitch=power)
    await _poll(rig)
    shown = _as_home_assistant_shows_it(rig)
    assert shown[before - 1] == "unavailable"
    assert shown[before:] == ["ON" if power else "OFF"], shown


@pytest.mark.parametrize("hangs", [False, True], ids=["control", "one-read-hangs"])
async def test_one_hanging_read_does_not_keep_the_other_devices_unavailable(
    hangs: bool,
) -> None:
    rig = Rig()
    both = [_lamp(), _lamp().model_copy(update={"device": OTHER})]
    rig.api.get_devices = AsyncMock(return_value=both)
    release = asyncio.Event()

    async def read(info: HttpDeviceInfo) -> HttpDeviceState:
        if hangs and info.device == LAMP:
            await release.wait()
        return _answer(online=True, powerSwitch=1)

    rig.api.get_device_state = read
    await rig.sm.enumerate_devices()
    await rig.router.register_with_hass()
    poll = asyncio.create_task(_poll(rig))
    await asyncio.sleep(0.5)
    other = rig.sm.get_device_by_id(OTHER)
    assert other is not None
    assert other.http_device_state is not None  # it has been read
    seen = rig.last(OTHER_TOPIC)
    release.set()
    await poll
    assert seen == "online"


@pytest.mark.parametrize(
    "body",
    [
        {"code": 500, "msg": "error"},
        {"code": 400, "msg": "error", "payload": {"sku": "H6072", "device": LAMP}},
    ],
    ids=["control-no-payload", "payload-names-the-device"],
)
async def test_a_refused_state_answer_says_nothing_about_an_offline_device(
    body: dict[str, Any],
) -> None:
    rig = Rig()
    await rig.sm.enumerate_devices()
    client = GoveeApiClient("k")
    answers = httpx.MockTransport(
        lambda _: httpx.Response(200, json={"requestId": "r"} | body)
    )
    client._client = httpx.AsyncClient(base_url=SERVER, transport=answers)
    rig.api.get_device_state.return_value = _answer(online=False, powerSwitch="")
    await _poll(rig)
    assert rig.last(DEVICE_TOPIC) == "offline"
    rig.api.get_device_state = client.get_device_state
    await _poll(rig)
    await client.close()
    assert rig.last(DEVICE_TOPIC) == "offline"


@pytest.mark.parametrize(
    "state",
    [{"onOff": 0}, {"result": 1}],
    ids=["control-says-its-power", "only-acknowledges"],
)
async def test_a_light_that_only_acknowledges_does_not_keep_an_old_state_for_hours(
    state: dict[str, int],
) -> None:
    rig = Rig()
    await rig.sm.enumerate_devices()
    lamp = rig.sm.get_device_by_id(LAMP)
    assert lamp is not None
    lamp.undoc_device_topic = "GD/lamp"

    async def status(_topic: str) -> None:
        packet = parse_iot_packet(
            json.dumps({"sku": "H6072", "device": LAMP, "state": state})
        )
        assert packet is not None
        lamp.apply_iot_packet(packet)

    rig.api.get_device_state.return_value = _answer(online=True, powerSwitch=1)
    await _poll(rig)  # read once from the cloud: on
    rig.sm.iot_client = MagicMock(request_status=status)
    rig.api.get_device_state.return_value = _answer(online=True, powerSwitch=0)
    for _ in range(240):  # two hours
        for name in (
            "heard_at",
            "reported_at",
            "cloud_read_at",
            "looked_up_at",
        ):
            at = getattr(lamp, name, None)
            if at is not None:
                setattr(lamp, name, at - 30.0)
        await _poll(rig)
    assert json.loads(rig.last(LIGHT_STATE)) == {"state": "OFF"}


@pytest.mark.parametrize(
    "on_the_lan", [False, True], ids=["control-gone", "on-the-lan-for-a-while"]
)
async def test_a_light_removed_before_a_restart_is_unavailable_once_it_is_gone(
    on_the_lan: bool,
) -> None:
    """It left the account, the bridge restarted, and it was unplugged an hour later."""
    rig = Rig()
    rig.api.get_devices.return_value = []
    lan = MagicMock(query_status=AsyncMock(return_value=LAN_STATUS))
    rig.sm.lan_client = lan
    rig.router.note_retained_availability(TOPIC, "online")
    await rig.sm.enumerate_devices()
    await rig.router.register_with_hass()
    if on_the_lan:
        light = rig.sm.get_or_create_device("H6072", LAMP)
        light.set_lan_device(LanDevice(ip="10.0.0.5", device=LAMP, sku="H6072"))
    for _ in range(6):
        await _poll(rig)
        await rig.sm.enumerate_devices()
        await rig.router.forget_removed_devices()
    lan.query_status.return_value = None  # unplugged
    for _ in range(6):
        await _poll(rig)
        await rig.sm.enumerate_devices()
        await rig.router.forget_removed_devices()
    assert rig.sm.get_device_by_id(LAMP) is None
    assert rig.last(DEVICE_TOPIC) == "offline"


def test_the_devices_are_read_before_they_are_registered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """So the first start on an empty broker does not leave every entity unavailable."""
    _patch_run(monkeypatch, sigterm=False)
    monkeypatch.setattr(main_mod, "HASS_REGISTER_DELAY", 0.05)
    done: list[str] = []

    async def poll(_self: StateManager, publish: object = None) -> None:
        assert publish is not None
        done.append("read")

    async def register(_self: HassRouter) -> None:
        done.append("registered")

    monkeypatch.setattr(StateManager, "poll_all_devices", poll)
    monkeypatch.setattr(HassRouter, "register_with_hass", register)
    main_mod.main()
    assert done == ["read", "registered"]


async def test_one_device_that_cannot_be_published_does_not_stop_the_others() -> None:
    rig = Rig()
    both = [_lamp(), _lamp().model_copy(update={"device": OTHER})]
    rig.api.get_devices = AsyncMock(return_value=both)
    await rig.sm.enumerate_devices()
    seen: list[str] = []

    async def publish(device: Device) -> None:
        if device.id == LAMP:
            raise ValueError("odd")
        seen.append(device.id)

    await rig.sm.poll_all_devices(publish)
    assert seen == [OTHER]


async def test_a_light_going_offline_is_unavailable_before_its_state_is_sent() -> None:
    rig = Rig()
    await rig.sm.enumerate_devices()
    rig.api.get_device_state.return_value = _answer(online=True, powerSwitch=1)
    await _poll(rig)
    rig.api.get_device_state.return_value = _answer(online=False, powerSwitch=0)
    await _poll(rig)
    assert _as_home_assistant_shows_it(rig)[-2:] == ["ON", "unavailable"]
