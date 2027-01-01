"""A device that cannot be reached is unavailable in Home Assistant, and comes back by itself."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

import app.service.state_manager as sm_mod
from app.device.device import HEARD_RECENTLY, Device
from app.hass.discovery import AVAILABILITY_TOPIC
from app.iot_api.models import IotDeviceStatus
from app.platform_api.models import HttpDeviceState
from app.service.state_manager import SILENT_LIGHT_READ_INTERVAL
from app.web.server import device_to_json
from tests.test_account_changes_and_switches import (
    CONFIG,
    LAMP,
    LAN_STATUS,
    TOPIC,
    Rig,
)

DEVICE_TOPIC = f"gv2mqtt/availability/{TOPIC}"
SWITCH_CONFIG = f"homeassistant/switch/gv2mqtt-{TOPIC}-gradientToggle/config"


def _cloud(*, online: object, power: int = 1) -> HttpDeviceState:
    values = {"online": online, "powerSwitch": power, "brightness": 50}
    return HttpDeviceState.model_validate(
        {
            "sku": "H6072",
            "device": LAMP,
            "capabilities": [
                {
                    "type": "devices.capabilities.x",
                    "instance": instance,
                    "state": {"value": value},
                }
                for instance, value in values.items()
            ],
        }
    )


def _iot_answer(device: Device) -> None:
    device.set_iot_device_status(
        IotDeviceStatus(
            on=True,
            brightness=40,
            color=LAN_STATUS.color,
            color_temperature_kelvin=0,
        )
    )


def _age(device: Device, by: timedelta) -> None:
    """Move every report the bridge holds *by* into the past."""
    for name in (
        "last_lan_device_status_update",
        "last_iot_device_status_update",
        "last_http_device_state_update",
    ):
        at = getattr(device, name)
        if at is not None:
            setattr(device, name, at - by)


async def _rig(*, online: object, iot: bool = False) -> tuple[Rig, Device]:
    rig = Rig()
    rig.api.get_device_state = AsyncMock(return_value=_cloud(online=online))
    await rig.sm.enumerate_devices()
    lamp = rig.sm.get_device_by_id(LAMP)
    assert lamp is not None
    if iot:
        rig.sm.iot_client = MagicMock(request_status=AsyncMock())
        lamp.undoc_device_topic = "GD/lamp"
    return rig, lamp


async def _poll(rig: Rig) -> Any:
    await rig.sm.poll_all_devices()
    await rig.router.notify_all_states()
    return rig.last(DEVICE_TOPIC)


# ------------------------------------------------------------------- what Home Assistant is told


async def test_a_light_the_cloud_calls_offline_is_unavailable_until_it_is_back() -> (
    None
):
    rig, _ = await _rig(online=False)
    assert await _poll(rig) == "offline"
    rig.api.get_device_state.return_value = _cloud(online=True)
    assert await _poll(rig) == "online"


@pytest.mark.parametrize("online", [True, None, "", 0, "false"])
async def test_only_a_plain_false_from_the_cloud_means_offline(online: object) -> None:
    rig, _ = await _rig(online=online)
    assert await _poll(rig) == "online"


async def test_every_entity_follows_the_bridge_and_its_device() -> None:
    rig, _ = await _rig(online=True)
    await rig.router.register_with_hass()
    for topic in (CONFIG, SWITCH_CONFIG):
        config = _config(rig, topic)
        assert [a["topic"] for a in config["availability"]] == [
            AVAILABILITY_TOPIC,
            DEVICE_TOPIC,
        ]
        assert config["availability_mode"] == "all"
        assert "availability_topic" not in config  # Home Assistant refuses both


async def test_an_unreachable_device_can_still_be_asked_for_its_state() -> None:
    rig, _ = await _rig(online=False)
    await rig.router.register_with_hass()
    for topic in (
        f"homeassistant/button/gv2mqtt-{TOPIC}-request-platform-data/config",
        f"homeassistant/sensor/sensor-{TOPIC}-gv2mqtt-status/config",
    ):
        config = _config(rig, topic)
        assert config["availability_topic"] == AVAILABILITY_TOPIC
        assert "availability" not in config


async def test_registration_says_which_devices_can_be_reached_and_it_is_kept() -> None:
    """Without the retained message every entity would be unavailable after a restart."""
    rig, _ = await _rig(online=True)
    await rig.router.register_with_hass()
    assert (DEVICE_TOPIC, "online", True) in rig.mqtt.published


async def test_the_status_sensor_names_an_unreachable_device() -> None:
    rig, _ = await _rig(online=False)
    await rig.router.register_with_hass()
    status = f"gv2mqtt/sensor/sensor-{TOPIC}-gv2mqtt-status/state"
    await _poll(rig)
    assert rig.last(status) == "Unavailable"
    rig.api.get_device_state.return_value = _cloud(online=True)
    await _poll(rig)
    assert rig.last(status) == "Available"


# ------------------------------------------------------------------- lights that stop answering


async def test_an_iot_light_that_stops_answering_is_looked_up_in_the_cloud() -> None:
    rig, lamp = await _rig(online=False, iot=True)
    _iot_answer(lamp)
    assert await _poll(rig) == "online"
    assert rig.api.get_device_state.await_count == 0
    _age(lamp, HEARD_RECENTLY)
    assert await _poll(rig) == "offline"
    assert rig.api.get_device_state.await_count == 1


async def test_a_lan_light_that_stops_answering_is_looked_up_in_the_cloud() -> None:
    rig, lamp = await _rig(online=False, iot=True)
    lan = await rig.on_the_lan()
    assert await _poll(rig) == "online"
    lan.query_status.return_value = None
    _age(lamp, HEARD_RECENTLY)
    assert await _poll(rig) == "offline"


async def test_a_silent_light_costs_one_cloud_read_per_interval() -> None:
    rig, lamp = await _rig(online=False, iot=True)
    _iot_answer(lamp)
    _age(lamp, HEARD_RECENTLY)
    for _ in range(5):
        await _poll(rig)
    assert rig.api.get_device_state.await_count == 1
    asked = rig.sm._silent_light_asked_at
    asked[LAMP] -= SILENT_LIGHT_READ_INTERVAL
    await _poll(rig)
    assert rig.api.get_device_state.await_count == 2


async def test_a_failed_lookup_is_not_repeated_at_every_poll() -> None:
    rig, lamp = await _rig(online=False, iot=True)
    _iot_answer(lamp)
    _age(lamp, HEARD_RECENTLY)
    rig.api.get_device_state.side_effect = RuntimeError("429")
    for _ in range(3):
        assert await _poll(rig) == "online"
    assert rig.api.get_device_state.await_count == 1


async def test_a_light_that_never_answered_is_not_read_again_at_once() -> None:
    rig, lamp = await _rig(online=False, iot=True)
    await _poll(rig)  # not known yet, so the cloud is read
    await _poll(rig)
    assert rig.api.get_device_state.await_count == 1
    _age(lamp, SILENT_LIGHT_READ_INTERVAL)
    await _poll(rig)
    assert rig.api.get_device_state.await_count == 2


async def test_a_light_that_answers_again_is_available_without_the_cloud() -> None:
    rig, lamp = await _rig(online=False, iot=True)
    assert await _poll(rig) == "offline"
    _iot_answer(lamp)
    assert await _poll(rig) == "online"
    assert rig.api.get_device_state.await_count == 1
    # silent once more: looked up at once, not after what is left of the interval
    _age(lamp, HEARD_RECENTLY)
    assert await _poll(rig) == "offline"
    assert rig.api.get_device_state.await_count == 2


async def test_a_light_silent_a_second_time_is_looked_up_at_once() -> None:
    rig, lamp = await _rig(online=False, iot=True)
    _iot_answer(lamp)
    for lookups in (1, 2):
        _age(lamp, HEARD_RECENTLY)
        assert await _poll(rig) == "offline"
        assert rig.api.get_device_state.await_count == lookups
        _iot_answer(lamp)
        assert await _poll(rig) == "online"


async def test_the_cloud_does_not_overrule_a_light_that_just_answered() -> None:
    rig, lamp = await _rig(online=False, iot=True)
    _iot_answer(lamp)
    lamp.set_http_device_state(_cloud(online=False))
    await rig.router.notify_all_states()
    assert rig.last(DEVICE_TOPIC) == "online"


# --------------------------------------------------------------------------------- the web page


async def test_the_web_api_says_what_home_assistant_is_told() -> None:
    rig, lamp = await _rig(online=False, iot=True)
    await _poll(rig)
    assert device_to_json(lamp)["state"]["online"] is False
    _iot_answer(lamp)
    lamp.set_http_device_state(_cloud(online=False))
    assert device_to_json(lamp)["state"]["online"] is True


def _config(rig: Rig, topic: str) -> dict[str, Any]:
    found: dict[str, Any] = json.loads(rig.last(topic))
    return found


@pytest.fixture(autouse=True)
def _fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sm_mod, "PLATFORM_STATE_MIN_INTERVAL", 0.0)
