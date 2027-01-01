"""Availability, silent-light lookups and the host guard under faults, each beside a control."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from pytest_aiohttp import AiohttpClient

import app.service.state_manager as sm_mod
from app.device.device import HEARD_RECENTLY, Device
from app.platform_api.models import HttpDeviceState
from app.web.server import device_to_json
from tests.test_account_changes_and_switches import (
    LAMP,
    LAN_STATUS,
    LIGHT_STATE,
    TOPIC,
    Rig,
    _lamp,
)
from tests.test_device_availability import DEVICE_TOPIC, _age, _iot_answer, _rig
from tests.test_web_api import _make_test_app

POLL = 30.0
ODD = "AA:BB:CC:DD:EE:FF:00:22"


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


async def _pass(rig: Rig, lamp: Device, polls: int = 1) -> Any:
    """*polls* rounds of the periodic poll, 30 seconds apart on every clock the lookup uses."""
    for _ in range(polls):
        _age(lamp, POLL)
        await rig.sm.poll_all_devices()
        await rig.router.notify_all_states()
    return rig.last(DEVICE_TOPIC)


# ------------------------------------------------------------------------- the cloud's quota


@pytest.mark.parametrize("power", [1, ""], ids=["control-has-power", "power-empty"])
async def test_an_offline_light_the_cloud_has_no_power_for_costs_a_few_reads(
    power: object,
) -> None:
    rig, lamp = await _rig(online=False, iot=True)
    _iot_answer(lamp)
    rig.api.get_device_state.return_value = _answer(online=False, powerSwitch=power)
    await _pass(rig, lamp, 50)  # 25 minutes of silence: looked up after 2, 7 and 22
    assert rig.api.get_device_state.await_count == 3


@pytest.mark.parametrize("power", [1, ""], ids=["control-has-power", "power-empty"])
async def test_a_light_offline_since_startup_costs_a_few_reads(power: object) -> None:
    rig, lamp = await _rig(online=False, iot=True)
    rig.api.get_device_state.return_value = _answer(online=False, powerSwitch=power)
    await _pass(rig, lamp, 50)  # the first read, then after 5 and 10 minutes
    assert rig.api.get_device_state.await_count == 3


@pytest.mark.parametrize("every", [0, 5], ids=["control-silent", "answers-every-5th"])
async def test_a_light_that_answers_now_and_then_is_not_read_without_limit(
    every: int,
) -> None:
    """What one LAN host bound as a switched-off light can do by choosing when to answer."""
    rig, lamp = await _rig(online=False, iot=True)
    lan = await rig.on_the_lan()
    for n in range(120):  # an hour
        answers = every and n % every == 0
        lan.query_status.return_value = LAN_STATUS if answers else None
        await _pass(rig, lamp)
    assert rig.api.get_device_state.await_count <= 12  # one in five minutes at most


# ----------------------------------------------------------- unavailable, or available, wrongly


@pytest.mark.parametrize("iot", [False, True], ids=["control-cloud-only", "iot"])
async def test_the_request_button_asks_the_cloud_about_an_unavailable_light(
    iot: bool,
) -> None:
    """The button stays available so that an unreachable device can still be asked."""
    rig, lamp = await _rig(online=False, iot=iot)
    assert await _pass(rig, lamp, 3) == "offline"
    before = rig.api.get_device_state.await_count
    rig.api.get_device_state.return_value = _answer(online=True, powerSwitch=1)
    await rig.router.dispatch_message(f"gv2mqtt/{TOPIC}/request-platform-data", "")
    await rig.settle()
    assert rig.api.get_device_state.await_count == before + 1
    assert rig.last(DEVICE_TOPIC) == "online"


@pytest.mark.parametrize("iot", [False, True], ids=["control-cloud-only", "iot"])
async def test_a_light_the_cloud_calls_online_again_is_available_soon(
    iot: bool,
) -> None:
    """A light with an IoT topic that never answers a status request (only the cloud does)."""
    rig, lamp = await _rig(online=False, iot=iot)
    assert await _pass(rig, lamp) == "offline"
    rig.api.get_device_state.return_value = _answer(online=True, powerSwitch=1)
    assert await _pass(rig, lamp, 10) == "online"


@pytest.mark.parametrize("late", [3, 10], ids=["control-before", "a-minute-after"])
async def test_a_light_the_cloud_notices_late_is_unavailable_within_ten_minutes(
    late: int,
) -> None:
    """The cloud takes *late* half minutes to notice that the light was switched off."""
    rig, lamp = await _rig(online=True, iot=True)
    _iot_answer(lamp)
    await _pass(rig, lamp, late)
    rig.api.get_device_state.return_value = _answer(online=False, powerSwitch=1)
    assert await _pass(rig, lamp, 20 - late) == "offline"


@pytest.mark.parametrize("odd", [ODD, "AA/#", "AA\x00"], ids=["control", "wild", "nul"])
async def test_one_odd_device_id_does_not_stop_the_others_registering(odd: str) -> None:
    rig = Rig()
    other = _lamp().model_copy(update={"device": odd, "device_name": "Odd"})
    rig.api.get_devices.return_value = [other, _lamp()]
    await rig.sm.enumerate_devices()
    await rig.sm.poll_all_devices()
    await rig.router.register_with_hass()  # run() ends the bridge when this raises
    assert rig.last(DEVICE_TOPIC) == "online"
    assert json.loads(rig.last(LIGHT_STATE))["state"] == "OFF"


@pytest.mark.parametrize("read", [True, False], ids=["control-read", "not-read-yet"])
async def test_a_restart_does_not_call_an_offline_light_online(read: bool) -> None:
    """The topic is retained: a restart replaces "offline" before the light is read."""
    rig, _ = await _rig(online=False)
    if read:
        await rig.sm.poll_all_devices()
    await rig.router.register_with_hass()
    assert rig.last(DEVICE_TOPIC) != "online"


@pytest.mark.parametrize("listed", [True, False], ids=["control-offline", "removed"])
async def test_a_device_the_bridge_no_longer_controls_is_not_available(
    listed: bool,
) -> None:
    rig, _ = await _rig(online=not listed)
    await rig.router.register_with_hass()
    if not listed:
        rig.api.get_devices.return_value = []
    for _ in range(3):
        await rig.sm.enumerate_devices()
        await rig.router.forget_removed_devices()
    await rig.sm.poll_all_devices()
    await rig.router.notify_all_states()
    assert rig.last(DEVICE_TOPIC) == "offline"


@pytest.mark.parametrize("power", [1, ""], ids=["control-has-power", "power-empty"])
async def test_the_web_page_says_offline_when_home_assistant_does(
    power: object,
) -> None:
    rig, lamp = await _rig(online=False)
    rig.api.get_device_state.return_value = _answer(online=False, powerSwitch=power)
    assert await _pass(rig, lamp) == "offline"
    assert device_to_json(lamp)["online"] is False


@pytest.mark.parametrize("silent", [3, 5], ids=["control-short", "over-two-minutes"])
async def test_a_short_silence_does_not_lose_the_scene_or_the_state(
    silent: int,
) -> None:
    """The cloud holds older values; the light itself never changed."""
    rig, lamp = await _rig(online=True, iot=True)
    _iot_answer(lamp)
    lamp.set_active_scene("Aurora")
    rig.api.get_device_state.return_value = _answer(
        online=True, powerSwitch=0, colorRgb=0xFF0000, brightness=5
    )
    await rig.router.notify_all_states()
    before = json.loads(rig.last(LIGHT_STATE))
    await _pass(rig, lamp, silent)
    during = json.loads(rig.last(LIGHT_STATE))
    _iot_answer(lamp)
    await rig.router.notify_all_states()
    assert during == before
    assert json.loads(rig.last(LIGHT_STATE)) == before


async def test_a_light_silent_for_long_shows_what_the_cloud_has() -> None:
    """A light that is online and only unheard (IoT down) is still used from elsewhere."""
    rig, lamp = await _rig(online=True, iot=True)
    _iot_answer(lamp)
    rig.api.get_device_state.return_value = _answer(online=True, powerSwitch=0)
    await _pass(rig, lamp, 20)
    assert json.loads(rig.last(LIGHT_STATE)) == {"state": "OFF"}


async def test_a_light_heard_after_the_cloud_called_it_offline_stays_online() -> None:
    """Until it is looked up again: what it said is newer than what the cloud did."""
    rig, lamp = await _rig(online=False, iot=True)
    assert await _pass(rig, lamp) == "offline"
    _age(lamp, 1)
    _iot_answer(lamp)
    _age(lamp, HEARD_RECENTLY)
    assert lamp.is_online()


async def test_each_silence_gets_its_own_early_second_lookup() -> None:
    rig, lamp = await _rig(online=True, iot=True)
    _iot_answer(lamp)
    await _pass(rig, lamp, 100)
    _iot_answer(lamp)
    _age(lamp, 900)
    await _pass(rig, lamp)
    before = rig.api.get_device_state.await_count
    await _pass(rig, lamp, 10)  # five minutes
    assert rig.api.get_device_state.await_count == before + 1


async def test_a_light_only_the_cloud_reads_follows_it_at_every_lookup() -> None:
    """It never answers IoT, so there is no report of its own to keep."""
    rig, lamp = await _rig(online=True, iot=True)
    await _pass(rig, lamp)
    assert json.loads(rig.last(LIGHT_STATE))["state"] == "ON"
    rig.api.get_device_state.return_value = _answer(online=True, powerSwitch=0)
    await _pass(rig, lamp, 10)
    assert json.loads(rig.last(LIGHT_STATE)) == {"state": "OFF"}


async def test_an_offline_light_keeps_what_it_said_itself() -> None:
    rig, lamp = await _rig(online=True, iot=True)
    _iot_answer(lamp)
    rig.api.get_device_state.return_value = _answer(online=False, powerSwitch=0)
    assert await _pass(rig, lamp, 20) == "offline"
    assert json.loads(rig.last(LIGHT_STATE))["brightness"] == 40


async def test_an_unread_device_is_available_once_a_poll_could_not_read_it() -> None:
    """A cloud that fails does not leave every entity unavailable."""
    rig, lamp = await _rig(online=True)
    rig.api.get_device_state.side_effect = RuntimeError("503")
    await rig.router.register_with_hass()
    assert rig.last(DEVICE_TOPIC) is None
    assert await _pass(rig, lamp) == "online"


async def test_an_app_group_is_available_from_registration_on() -> None:
    rig = Rig()
    rig.api.get_devices.return_value = [
        _lamp().model_copy(update={"sku": "GeneralGroup"})
    ]
    await rig.sm.enumerate_devices()
    await rig.router.register_with_hass()
    assert rig.last(DEVICE_TOPIC) == "online"


async def test_a_device_that_returns_to_the_account_is_available_again() -> None:
    rig, _ = await _rig(online=True)
    await rig.sm.poll_all_devices()
    await rig.router.register_with_hass()
    rig.api.get_devices.return_value = []
    for _ in range(3):
        await rig.sm.enumerate_devices()
    await rig.router.forget_removed_devices()
    assert (DEVICE_TOPIC, "offline", True) in rig.mqtt.published
    rig.api.get_devices.return_value = [_lamp()]
    await rig.sm.enumerate_devices()
    assert rig.router.has_unregistered_devices()
    await rig.router.register_with_hass()
    await rig.sm.poll_all_devices()
    await rig.router.notify_all_states()
    assert rig.last(DEVICE_TOPIC) == "online"


# -------------------------------------------------------------------- the web page's host name

NAMES = ["box.example.com", "localhost.localdomain", "192.168.1.5", "a..b", "box."]
REBIND = [
    "evil.com",
    "box.evil.com",
    "box.example.com.evil.com",
    "box.local.evil.com",
    "box,evil.com",
    "box..evil.com",
    "local",
    "xn--box-evil",
    "example.com",
    "b\u00f6x",
]


@pytest.mark.parametrize("name", NAMES)
async def test_no_page_of_a_public_site_gets_past_the_guard(
    name: str,
    tmp_path: Path,
    aiohttp_client: AiohttpClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("app.web.server.socket.gethostname", lambda: name)
    client = await aiohttp_client(_make_test_app(tmp_path))
    own = await client.get("/api/devices", headers={"Host": "localhost"})
    assert own.status == 200  # control
    got = {}
    for host in REBIND:
        response = await client.get("/api/devices", headers={"Host": host})
        got[host] = response.status
    for origin in ("http://evil.com", "http://box.evil.com", "null", "http://box@evil"):
        response = await client.post(
            "/api/device/x/power/on",
            headers={"Host": "localhost", "Origin": origin},
            json={},
        )
        got[origin] = response.status
    assert {k: v for k, v in got.items() if v < 400} == {}


async def test_a_page_on_another_port_of_this_machine_gets_no_cors_grant(
    tmp_path: Path, aiohttp_client: AiohttpClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.web.server.socket.gethostname", lambda: "box.example.com")
    client = await aiohttp_client(_make_test_app(tmp_path))
    response = await client.options(
        "/api/device/x/power/on",
        headers={
            "Host": "box:8056",
            "Origin": "http://box:9000",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        },
    )
    assert "Access-Control-Allow-Origin" not in response.headers
    assert response.status >= 400
