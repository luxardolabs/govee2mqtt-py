"""Devices that leave the account, extra switches the LAN and IoT do not report, and unread lights."""

from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

import app.main as main_mod
import app.service.state_manager as sm_mod
from app.config import Config
from app.core.color import DeviceColor
from app.device.device import CLOUD_SETTLE_TIME
from app.hass.light import MAX_SEGMENTS, get_segment_range
from app.hass.router import HassRouter
from app.lan_api.client import LanClient
from app.lan_api.models import LanDevice, LanDeviceStatus
from app.platform_api.client import SERVER, GoveeApiClient
from app.platform_api.models import (
    DeviceCapability,
    DeviceCapabilityKind,
    DeviceCapabilityState,
    DeviceType,
    HttpDeviceInfo,
    HttpDeviceState,
)
from app.service.state_manager import StateManager
from tests.test_mqtt_command_hardening import FakeMqtt, _light_caps, _onoff

LAMP = "AA:BB:CC:DD:EE:FF:00:11"
TOPIC = LAMP.replace(":", "")
LIGHT_STATE = f"gv2mqtt/light/{TOPIC}/state"
SWITCH_STATE = f"gv2mqtt/switch/{TOPIC}/state/gradientToggle"
SWITCH_COMMAND = f"gv2mqtt/switch/{TOPIC}/command/gradientToggle"
CONFIG = f"homeassistant/light/gv2mqtt-{TOPIC}/config"
LAN_STATUS = LanDeviceStatus(
    on=True,
    brightness=30,
    color=DeviceColor(r=0, g=0, b=255),
    color_temperature_kelvin=0,
)


def _lamp() -> HttpDeviceInfo:
    gradient = _onoff("gradientToggle", DeviceCapabilityKind.TOGGLE)
    return HttpDeviceInfo(
        sku="H6072",
        device=LAMP,
        device_name="Lamp",
        device_type=DeviceType.LIGHT,
        capabilities=[*_light_caps(), gradient],
    )


def _cloud_state(gradient: int) -> HttpDeviceState:
    values = {"powerSwitch": 0, "brightness": 99, "gradientToggle": gradient}
    return HttpDeviceState.model_validate(
        {
            "sku": "H6072",
            "device": LAMP,
            "capabilities": [
                {
                    "type": "devices.capabilities.x",
                    "instance": k,
                    "state": {"value": v},
                }
                for k, v in values.items()
            ],
        }
    )


class Rig:
    def __init__(self) -> None:
        self.api = MagicMock()
        self.api.listed_device_ids = frozenset()
        self.api.get_devices = AsyncMock(return_value=[_lamp()])
        self.api.get_device_state = AsyncMock(return_value=_cloud_state(1))
        self.api.list_scene_names = AsyncMock(return_value=[])
        self.api.set_toggle_state = AsyncMock(return_value={})
        self.api.set_power_state = AsyncMock(return_value={})
        self.sm = StateManager(self.api)
        self.mqtt = FakeMqtt()
        self.router = HassRouter(self.mqtt, self.sm)

    async def on_the_lan(self) -> MagicMock:
        await self.sm.enumerate_devices()
        lan = MagicMock(query_status=AsyncMock(return_value=LAN_STATUS))
        lan.send_turn = AsyncMock()
        self.sm.lan_client = lan
        lamp = self.sm.get_device_by_id(LAMP)
        assert lamp is not None
        lamp.set_lan_device(LanDevice(ip="10.0.0.5", device=LAMP, sku="H6072"))
        lamp.set_lan_device_status(LAN_STATUS)
        return lan

    def last(self, topic: str) -> Any:
        found = [p for t, p, _ in self.mqtt.published if t == topic]
        return found[-1] if found else None

    async def settle(self) -> None:
        while busy := [t for t in self.router._refresh_tasks.values() if not t.done()]:
            await asyncio.gather(*busy)


@pytest.fixture(autouse=True)
def _fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sm_mod, "PLATFORM_STATE_MIN_INTERVAL", 0.0)


# ------------------------------------------------------------------- lights not read yet


async def test_nothing_is_published_for_a_light_until_it_is_read() -> None:
    rig = Rig()
    await rig.sm.enumerate_devices()
    await rig.router.register_with_hass()
    await rig.router.notify_all_states()
    assert CONFIG in rig.mqtt.topics()
    assert {LIGHT_STATE, SWITCH_STATE}.isdisjoint(rig.mqtt.topics())
    await rig.sm.poll_all_devices()
    await rig.router.notify_all_states()
    assert json.loads(rig.last(LIGHT_STATE)) == {"state": "OFF"}
    assert rig.last(SWITCH_STATE) == "ON"


# ------------------------------------------------------------ switches only the cloud reports


async def test_a_lan_lights_extra_switch_is_read_from_the_cloud() -> None:
    rig = Rig()
    await rig.on_the_lan()
    await rig.router.register_with_hass()
    await rig.sm.poll_all_devices()
    assert rig.api.get_device_state.await_count == 0
    for device in await rig.sm.read_due_switches():
        await rig.router.notify_device_state(device)
    assert rig.last(SWITCH_STATE) == "ON"
    # the cloud says off at 99%: what the LAN said stands
    light = json.loads(rig.last(LIGHT_STATE))
    assert (light["state"], light["brightness"]) == ("ON", 30)


async def test_the_switches_are_read_once_per_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = Rig()
    await rig.on_the_lan()
    for _ in range(3):
        await rig.sm.read_due_switches()
    assert rig.api.get_device_state.await_count == 1
    lamp = rig.sm.get_device_by_id(LAMP)
    assert lamp is not None
    rig.sm._switch_read_due[LAMP] -= sm_mod.SWITCH_READ_INTERVAL
    await rig.sm.read_due_switches()
    assert rig.api.get_device_state.await_count == 2


async def test_a_failed_switch_read_waits_before_the_next() -> None:
    rig = Rig()
    await rig.on_the_lan()
    rig.api.get_device_state.side_effect = RuntimeError("down")
    assert await rig.sm.read_due_switches() == []
    assert await rig.sm.read_due_switches() == []
    assert rig.api.get_device_state.await_count == 1


async def test_a_light_without_extra_switches_costs_no_cloud_read() -> None:
    rig = Rig()
    plain = _lamp().model_copy(update={"capabilities": _light_caps()})
    rig.api.get_devices.return_value = [plain]
    await rig.on_the_lan()
    assert await rig.sm.read_due_switches() == []
    assert rig.api.get_device_state.await_count == 0


@pytest.mark.parametrize(
    ("value", "online", "reads"),
    [(1, True, 2), ("", True, 1), ("", False, 2)],
    ids=["reported", "no-value", "no-value-offline"],
)
async def test_switches_the_cloud_has_no_value_for_are_not_asked_for_again(
    value: Any, online: bool, reads: int
) -> None:
    rig = Rig()
    await rig.on_the_lan()
    await rig.router.register_with_hass()
    state = _cloud_state(0)
    for cap in state.capabilities:
        if cap.instance == "gradientToggle":
            cap.state = {"value": value}
    at = {"type": "x", "instance": "online", "state": {"value": online}}
    state.capabilities.append(DeviceCapabilityState.model_validate(at))
    rig.api.get_device_state.return_value = state
    await rig.sm.read_due_switches()
    rig.sm._switch_read_due[LAMP] -= sm_mod.SWITCH_READ_INTERVAL
    await rig.sm.read_due_switches()
    assert rig.api.get_device_state.await_count == reads


async def test_a_switch_the_cloud_has_no_value_for_keeps_the_commanded_position() -> (
    None
):
    rig = Rig()
    await rig.on_the_lan()
    await rig.router.register_with_hass()
    state = _cloud_state(0)
    for cap in state.capabilities:
        if cap.instance == "gradientToggle":
            cap.state = {"value": ""}
    rig.api.get_device_state.return_value = state
    await rig.sm.read_due_switches()
    await rig.router.dispatch_message(SWITCH_COMMAND, "ON")
    await rig.settle()
    rig.sm._switch_read_due[LAMP] -= sm_mod.SWITCH_READ_INTERVAL
    await rig.sm.read_due_switches()
    await rig.router.notify_all_states()
    assert rig.last(SWITCH_STATE) == "ON"
    assert rig.api.get_device_state.await_count == 1


async def test_home_assistant_is_told_that_an_app_groups_state_is_unknown() -> None:
    """Told nothing, it goes on showing the last state it was ever given."""
    rig = Rig()
    group = _lamp().model_copy(update={"sku": "GeneralGroup"})
    rig.api.get_devices.return_value = [group]
    await rig.sm.enumerate_devices()
    await rig.router.register_with_hass()
    assert json.loads(rig.last(LIGHT_STATE)) == {"state": None}
    await rig.router.handle_light_command(TOPIC, '{"state": "ON"}')
    await rig.settle()
    assert json.loads(rig.last(LIGHT_STATE)) == {"state": None}
    assert rig.api.set_power_state.await_count == 1


@pytest.mark.parametrize(("sku", "reads"), [("H6072", 3), ("GeneralGroup", 0)])
async def test_an_app_group_is_commanded_and_never_read(sku: str, reads: int) -> None:
    rig = Rig()
    rig.api.get_devices.return_value = [_lamp().model_copy(update={"sku": sku})]
    await rig.sm.enumerate_devices()
    await rig.router.register_with_hass()
    for _ in range(2):
        await rig.sm.poll_all_devices()
    await rig.router.dispatch_message(
        f"gv2mqtt/light/{TOPIC}/command", '{"state":"ON"}'
    )
    await rig.settle()
    assert rig.api.set_power_state.await_count == 1
    assert rig.api.get_device_state.await_count == reads


async def test_a_switch_command_shows_at_once_and_is_checked_after_the_cloud_settles() -> (
    None
):
    rig = Rig()
    await rig.on_the_lan()
    await rig.router.register_with_hass()
    await rig.sm.read_due_switches()
    await rig.router.dispatch_message(SWITCH_COMMAND, "OFF")
    await rig.settle()
    assert rig.last(SWITCH_STATE) == "OFF"
    assert await rig.sm.read_due_switches() == []  # the cloud may still say ON
    rig.sm._switch_read_due[LAMP] -= CLOUD_SETTLE_TIME.total_seconds()
    assert len(await rig.sm.read_due_switches()) == 1


async def test_a_poll_that_falls_back_to_the_cloud_updates_the_light() -> None:
    rig = Rig()
    lan = await rig.on_the_lan()
    lan.query_status.return_value = None
    lamp = rig.sm.get_device_by_id(LAMP)
    assert lamp is not None
    await asyncio.gather(rig.sm.read_due_switches(), rig.sm.poll_device(lamp))
    state = lamp.device_state()
    assert state is not None and (state.source, state.brightness) == (
        "PLATFORM API",
        99,
    )


async def test_the_bridge_reads_the_switches_while_it_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = Rig()
    await rig.on_the_lan()
    await rig.router.register_with_hass()
    task = asyncio.create_task(main_mod.periodic_switch_read(rig.sm, rig.router))
    await asyncio.sleep(0.1)
    task.cancel()
    assert rig.last(SWITCH_STATE) == "ON"


# ---------------------------------------------------------------- devices that leave the account


async def test_a_device_is_dropped_after_three_rereads_without_it() -> None:
    rig = Rig()
    lan = await rig.on_the_lan()
    rig.api.get_devices.return_value = []
    for _ in range(2):
        await rig.sm.enumerate_devices()
    assert rig.sm.get_device_by_id(LAMP) is not None
    await rig.sm.enumerate_devices()
    await rig.sm.poll_all_devices()
    await rig.router.dispatch_message(
        f"gv2mqtt/light/{TOPIC}/command", '{"state":"ON"}'
    )
    assert rig.sm.all_devices() == []
    assert (lan.query_status.await_count, lan.send_turn.await_count) == (0, 0)
    assert not [t for t, _, _ in rig.mqtt.published if t.endswith("/config")]


async def test_a_reread_that_lists_it_or_fails_does_not_count() -> None:
    rig = Rig()
    await rig.sm.enumerate_devices()
    for answer in ([], [], [_lamp()], [], [], RuntimeError("down"), RuntimeError()):
        rig.api.get_devices.side_effect = [answer]
        try:
            await rig.sm.enumerate_devices()
        except RuntimeError:
            continue
    assert rig.sm.get_device_by_id(LAMP) is not None


async def test_a_device_whose_entry_turns_unreadable_is_kept() -> None:
    entry: dict[str, Any] = {"sku": "H6072", "device": LAMP, "deviceName": "Lamp"}
    api = GoveeApiClient("key")
    api._client = httpx.AsyncClient(
        base_url=SERVER,
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(
                200, json={"code": 200, "message": "ok", "data": [entry]}
            )
        ),
    )
    sm = StateManager(api)
    await sm.enumerate_devices()
    entry["deviceName"] = {"broken": True}
    for _ in range(4):
        await sm.enumerate_devices()
    await api.close()
    assert sm.get_device_by_id(LAMP) is not None


@pytest.mark.parametrize("back", [False, True])
async def test_a_removed_light_that_answers_on_the_lan_stays_out_of_use(
    monkeypatch: pytest.MonkeyPatch, back: bool
) -> None:
    async def start(self: LanClient, callback: Any) -> None:
        self._on_device_discovered = callback

    monkeypatch.setattr(LanClient, "start", start)
    monkeypatch.setenv("GOVEE_API_KEY", "k")
    monkeypatch.setenv("GOVEE_MQTT_HOST", "h")
    monkeypatch.setenv("GOVEE_LAN_DISCO_TIMEOUT", "0")
    rig = Rig()
    await rig.sm.enumerate_devices()
    lan = await main_mod.start_lan_client(Config(), rig.sm)
    assert lan is not None
    monkeypatch.setattr(lan, "query_status", AsyncMock(return_value=LAN_STATUS))
    rig.api.get_devices.return_value = []
    for _ in range(3):
        await rig.sm.enumerate_devices()
    if back:
        rig.api.get_devices.return_value = [_lamp()]
        await rig.sm.enumerate_devices()
    found = lan._on_device_discovered
    assert found is not None
    bound = await found(LanDevice(ip="10.0.0.5", device=LAMP, sku="H6072"))
    assert bound is back
    assert len(rig.sm.all_devices()) == int(back)


async def test_a_device_that_returns_to_the_account_is_registered_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = Rig()
    await rig.sm.enumerate_devices()
    await rig.router.register_with_hass()
    rig.sm.iot_client = MagicMock()
    enumerate_undoc = AsyncMock(return_value=1)
    monkeypatch.setattr(rig.sm, "enumerate_undoc_devices", enumerate_undoc)
    rig.mqtt.published.clear()
    rig.api.get_devices.side_effect = [[], [], [], *[[_lamp()]] * 100]
    monkeypatch.setattr(main_mod, "DISCOVERY_INTERVAL", 0.01)
    task = asyncio.create_task(main_mod.periodic_device_discovery(rig.sm, rig.router))
    await asyncio.sleep(0.6)
    task.cancel()
    assert rig.mqtt.topics().count(CONFIG) == 1
    assert enumerate_undoc.await_count == 1  # its IoT topic is looked up again


# ------------------------------------------------------------------------------ limits


async def test_brightness_below_zero_is_sent_as_zero() -> None:
    rig = Rig()
    lan = await rig.on_the_lan()
    lan.send_brightness = AsyncMock()
    lamp = rig.sm.get_device_by_id(LAMP)
    assert lamp is not None
    await rig.sm.device_set_brightness(lamp, -5)
    assert lan.send_brightness.await_args.args[1] == 0


async def test_segments_given_as_a_list_are_bounded() -> None:
    options = [{"name": str(n), "value": n} for n in range(MAX_SEGMENTS + 50)]
    field = {"fieldName": "segment", "dataType": "Array", "options": options}
    cap = DeviceCapability.model_validate(
        {
            "type": "devices.capabilities.segment_color_setting",
            "instance": "segmentedColorRgb",
            "parameters": {"dataType": "STRUCT", "fields": [field]},
        }
    )
    rig = Rig()
    rig.api.get_devices.return_value = [
        _lamp().model_copy(update={"capabilities": [cap]})
    ]
    await rig.sm.enumerate_devices()
    lamp = rig.sm.get_device_by_id(LAMP)
    assert lamp is not None
    segments = get_segment_range(lamp)
    assert segments is not None and len(segments) == MAX_SEGMENTS
