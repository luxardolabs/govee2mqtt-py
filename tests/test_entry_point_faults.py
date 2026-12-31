"""What LAN datagrams, cloud data, configuration and MQTT messages can make the bridge get wrong."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

import app.device.device as device_mod
import app.main as main_mod
from app.config import Config
from app.core.color import DeviceColor
from app.hass import mqtt_client as mqtt_client_mod
from app.hass.command_queue import MAX_WAITING_PER_DEVICE, CommandQueue
from app.hass.light import MAX_SEGMENTS, get_segment_range
from app.hass.router import HassRouter
from app.iot_api.models import IotDeviceStatus
from app.lan_api.client import LanClient
from app.lan_api.models import LanDevice, LanDeviceStatus
from app.platform_api.client import SERVER, GoveeApiClient
from app.platform_api.models import (
    DeviceCapability,
    DeviceCapabilityKind,
    DeviceParameters,
    DeviceType,
    HttpDeviceInfo,
    HttpDeviceState,
    IntegerRange,
)
from app.service.state_manager import StateManager
from tests.test_mqtt_command_hardening import FakeMqtt, _add, _light_caps, _onoff

LAMP_ID = "AA:BB:CC:DD:EE:FF:00:11"
LAMP_TOPIC = LAMP_ID.replace(":", "")
MIST_ID = "AA:BB:CC:DD:EE:FF:00:22"
MIST_TOPIC = MIST_ID.replace(":", "")
WORK_MODE = {
    "type": "devices.capabilities.work_mode",
    "instance": "workMode",
    "parameters": {
        "dataType": "STRUCT",
        "fields": [
            {
                "fieldName": "workMode",
                "dataType": "ENUM",
                "options": [
                    {"name": "Manual", "value": 1},
                    {"name": "Auto", "value": 3},
                ],
            },
            {
                "fieldName": "modeValue",
                "dataType": "ENUM",
                "options": [
                    {"name": "Manual", "options": [{"value": 1}, {"value": 2}]},
                    {"name": "Auto", "range": {"min": 40, "max": 70}},
                ],
            },
        ],
    },
}
HUMIDITY = DeviceCapability(
    kind=DeviceCapabilityKind.RANGE,
    instance="humidity",
    parameters=DeviceParameters(
        data_type="INTEGER", range=IntegerRange(min=40, max=70, precision=1)
    ),
)


def _mist_caps() -> list[DeviceCapability]:
    return [
        _onoff("powerSwitch", DeviceCapabilityKind.ON_OFF),
        HUMIDITY,
        DeviceCapability.model_validate(WORK_MODE),
    ]


def _mist_state(mode: int = 3, humidity: int = 55) -> HttpDeviceState:
    def cap(kind: str, instance: str, value: Any) -> dict[str, Any]:
        return {
            "type": f"devices.capabilities.{kind}",
            "instance": instance,
            "state": {"value": value},
        }

    return HttpDeviceState.model_validate(
        {
            "sku": "H7141",
            "device": MIST_ID,
            "capabilities": [
                cap("on_off", "powerSwitch", 1),
                cap("range", "humidity", humidity),
                cap("work_mode", "workMode", {"workMode": mode, "modeValue": 1}),
            ],
        }
    )


@pytest.fixture(autouse=True)
def _fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.service.state_manager.PLATFORM_STATE_MIN_INTERVAL", 0.0)
    monkeypatch.setattr(main_mod, "LAN_PROBE_TIMEOUT", 0.05)
    monkeypatch.setattr("app.service.state_manager.LAN_POLL_TIMEOUT", 0.05)
    monkeypatch.setattr(
        mqtt_client_mod, "AVAILABILITY_TOPIC", f"gv2mqtt/avail-{uuid.uuid4().hex}"
    )


def _api() -> MagicMock:
    api = MagicMock()
    api.list_scene_names = AsyncMock(return_value=[])
    api.get_device_state = AsyncMock(return_value=_mist_state())
    for name in ("set_power_state", "set_work_mode", "set_humidity"):
        setattr(api, name, AsyncMock(return_value={}))
    return api


def _rig() -> tuple[StateManager, HassRouter, FakeMqtt, MagicMock]:
    api = _api()
    sm = StateManager(api)
    mqtt = FakeMqtt()
    return sm, HassRouter(mqtt, sm), mqtt, api


def _last(mqtt: FakeMqtt, topic: str) -> Any:
    return [p for t, p, _ in mqtt.published if t == topic][-1]


async def _settle(router: HassRouter) -> None:
    while pending := [t for t in router._refresh_tasks.values() if not t.done()]:
        await asyncio.gather(*pending)


def _iot(sm: StateManager) -> MagicMock:
    iot = MagicMock()
    for name in ("request_status", "send_power", "send_brightness"):
        setattr(iot, name, AsyncMock())
    sm.iot_client = iot
    return iot


async def _fake_lan_start(self: LanClient, callback: Any) -> None:
    self._on_device_discovered = callback


# ------------------------------------------------------- IoT push enabled, not a light


@pytest.mark.parametrize("iot_on", [False, True])
async def test_a_running_humidifier_reads_on_with_iot_enabled(iot_on: bool) -> None:
    sm, router, mqtt, api = _rig()
    dev = _add(sm, MIST_ID, _mist_caps(), DeviceType.HUMIDIFIER, sku="H7141")
    if iot_on:
        _iot(sm)
        dev.undoc_device_topic = "GD/mist"
    await router.register_with_hass()
    await sm.poll_all_devices()
    if iot_on:  # the device answers the status request over IoT
        dev.set_iot_device_status(IotDeviceStatus(on=True))
    await router.notify_all_states()
    base = f"gv2mqtt/humidifier/{MIST_TOPIC}"
    got = [_last(mqtt, f"{base}/{t}") for t in ("state", "notify-target")]
    assert got == ["ON", "55"], f"platform reads: {api.get_device_state.await_count}"


# ------------------------------------------------------------- one bad device in the list


_LAMP_JSON = {"sku": "H6072", "device": LAMP_ID, "deviceName": "Lamp"}
_HALF_STEP = {
    "type": "devices.capabilities.range",
    "instance": "x",
    "parameters": {
        "dataType": "INTEGER",
        "range": {"min": 0.5, "max": 3, "precision": 0.5},
    },
}


def _http_api(body: dict[str, Any]) -> GoveeApiClient:
    api = GoveeApiClient("key")
    api._client = httpx.AsyncClient(
        base_url=SERVER,
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=body)),
    )
    return api


@pytest.mark.parametrize(
    "bad",
    [
        {"sku": "H1", "device": "AA:01", "deviceName": "ok"},
        {"sku": "H1", "device": "AA:01", "deviceName": None},
        {"sku": "H1", "device": 1234, "deviceName": "group"},
        {"sku": "H1", "device": "AA:01", "capabilities": [_HALF_STEP]},
    ],
    ids=["control", "null-name", "integer-id", "half-step-range"],
)
async def test_one_unreadable_device_does_not_hide_the_others(
    bad: dict[str, Any],
) -> None:
    api = _http_api({"code": 200, "message": "ok", "data": [_LAMP_JSON, bad]})
    sm = StateManager(api)
    try:
        await sm.enumerate_devices()  # main.run() exits when this raises
        assert sm.get_device_by_id(LAMP_ID) is not None
    finally:
        await api.close()


# --------------------------------------------------- a slow cloud holds every other command


@pytest.mark.parametrize("cloud_delay", [0.0, 3.0])
async def test_a_slow_cloud_command_does_not_hold_a_lan_light(
    cloud_delay: float,
) -> None:
    sm, router, mqtt, api = _rig()
    _add(sm, MIST_ID, _mist_caps(), DeviceType.HUMIDIFIER, sku="H7141")
    lamp = _add(sm, LAMP_ID, _light_caps())
    lamp.set_lan_device(LanDevice(ip="10.0.0.9", device=LAMP_ID, sku="H6072"))
    sent = asyncio.Event()
    lan = MagicMock()
    lan.query_status = AsyncMock(return_value=None)
    lan.send_turn = AsyncMock(side_effect=lambda *_a: sent.set())
    sm.lan_client = lan

    async def slow(*_a: Any) -> dict[str, Any]:
        await asyncio.sleep(cloud_delay)
        return {}

    api.set_humidity = AsyncMock(side_effect=slow)

    async def messages() -> AsyncIterator[Any]:
        for topic, payload in (
            (f"gv2mqtt/humidifier/{MIST_TOPIC}/set-target", b"50"),
            (f"gv2mqtt/light/{LAMP_TOPIC}/command", b'{"state":"ON"}'),
        ):
            yield SimpleNamespace(topic=topic, payload=payload)

    mqtt._client = MagicMock(messages=messages())
    task = asyncio.create_task(main_mod.mqtt_message_loop(mqtt, router))
    try:
        async with asyncio.timeout(1.0):
            await sent.wait()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await router.close()


# ---------------------------------------------- a command the cloud refuses in its body


@pytest.mark.parametrize("code", [200, 400])
async def test_a_refused_command_is_not_reported_as_done(code: int) -> None:
    api = _http_api({"requestId": "r", "msg": "device offline", "code": code})
    sm = StateManager(api)
    mqtt = FakeMqtt()
    router = HassRouter(mqtt, sm)
    dev = _add(sm, MIST_ID, _mist_caps(), DeviceType.HUMIDIFIER, sku="H7141")
    try:
        await router.handle_humidifier_set_target(MIST_TOPIC, "65")
        reported = f"gv2mqtt/humidifier/{MIST_TOPIC}/notify-target" in mqtt.topics()
        assert (reported, dev.target_humidity_percent) == (
            (True, 65) if code == 200 else (False, None)
        )
    finally:
        await router.close()
        await sm.close()
        await api.close()


# ----------------------------------------- a change made on the humidifier or in the app


@pytest.mark.parametrize("command_first", [False, True])
async def test_a_humidifier_change_made_elsewhere_reaches_ha(
    monkeypatch: pytest.MonkeyPatch, command_first: bool
) -> None:
    sm, router, mqtt, api = _rig()
    _add(sm, MIST_ID, _mist_caps(), DeviceType.HUMIDIFIER, sku="H7141")
    await router.register_with_hass()
    if command_first:
        api.get_device_state.return_value = _mist_state(mode=1, humidity=45)
        await router.handle_humidifier_set_mode(MIST_TOPIC, "Manual")
        await router.handle_humidifier_set_target(MIST_TOPIC, "45")
        await _settle(router)
    monkeypatch.setattr(device_mod, "CLOUD_SETTLE_TIME", timedelta(0))
    api.get_device_state.return_value = _mist_state(mode=3, humidity=60)
    await sm.poll_all_devices()
    await router.notify_all_states()
    base = f"gv2mqtt/humidifier/{MIST_TOPIC}"
    got = [_last(mqtt, f"{base}/{t}") for t in ("notify-mode", "notify-target")]
    assert got == ["Auto", "60"]


# ---------------------------------------------------------------------- configuration


@pytest.mark.parametrize("value", ["true", "on", "true "])
def test_a_yes_in_the_env_turns_lan_on(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("GOVEE_API_KEY", "k")
    monkeypatch.setenv("GOVEE_MQTT_HOST", "h")
    monkeypatch.setenv("GOVEE_LAN_ENABLED", value)
    assert Config().lan_enabled


# ----------------------------------------------------------------- IoT brightness range


@pytest.mark.parametrize("level", [80, 255])
async def test_iot_brightness_stays_a_percentage(level: int) -> None:
    sm, router, _mqtt, _api_ = _rig()
    dev = _add(sm, LAMP_ID, _light_caps())
    dev.undoc_device_topic = "GD/lamp"
    iot = _iot(sm)
    command = json.dumps({"state": "ON", "brightness": level})
    await router.handle_light_command(LAMP_TOPIC, command)
    await _settle(router)
    assert iot.send_brightness.await_args.args[1] <= 100


# ------------------------------------------------------- payload spellings on MQTT


@pytest.mark.parametrize("payload", ["OFF", "off"])
async def test_a_lowercase_off_does_not_turn_a_light_on(payload: str) -> None:
    sm, router, _mqtt, api = _rig()
    _add(sm, LAMP_ID, _light_caps())
    await router.handle_light_command(LAMP_TOPIC, json.dumps({"state": payload}))
    await _settle(router)
    assert api.set_power_state.await_args.args[1] is False


@pytest.mark.parametrize("payload", ["ON", "1", "true", ""])
async def test_an_unknown_switch_payload_does_not_turn_an_appliance_off(
    payload: str,
) -> None:
    sm, router, _mqtt, api = _rig()
    api.set_toggle_state = AsyncMock(return_value={})
    _add(sm, MIST_ID, _mist_caps(), DeviceType.HUMIDIFIER, sku="H7141")
    await router.handle_switch_command(MIST_TOPIC, "powerSwitch", payload)
    await _settle(router)
    assert False not in [c.args[2] for c in api.set_toggle_state.await_args_list]


# ---------------------------------------------- what one forged reply makes the bridge send


@pytest.mark.parametrize("replies", [10, 1000])
async def test_forged_replies_do_not_flood_the_log(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, replies: int
) -> None:
    monkeypatch.setattr(LanClient, "start", _fake_lan_start)
    monkeypatch.setenv("GOVEE_API_KEY", "k")
    monkeypatch.setenv("GOVEE_MQTT_HOST", "h")
    monkeypatch.setenv("GOVEE_LAN_DISCO_TIMEOUT", "0")
    sm = StateManager(_api())
    lan = await main_mod.start_lan_client(Config(), sm)
    assert lan is not None
    for n in range(replies):
        reply = {"device": f"AA:BB:CC:DD:{n >> 8:02X}:{n & 255:02X}", "sku": "H6072"}
        datagram = json.dumps({"msg": {"cmd": "scan", "data": reply}}).encode()
        lan._handle_datagram(datagram, ("10.0.0.66", 4001))
    await asyncio.sleep(0.5)
    refused = [r for r in caplog.records if "Ignoring LAN device" in r.getMessage()]
    assert len(refused) <= 32


# ----------------------------------- a light app/device/quirks.py lists as having no IoT


@pytest.mark.parametrize("iot_on", [False, True])
async def test_a_light_without_iot_support_is_commanded_through_the_cloud(
    iot_on: bool,
) -> None:
    sm, router, _mqtt, api = _rig()
    dev = _add(sm, LAMP_ID, _light_caps(), sku="H6121")
    if iot_on:
        _iot(sm)
        dev.undoc_device_topic = "GD/strip"
    await router.handle_light_command(LAMP_TOPIC, '{"state":"OFF"}')
    await _settle(router)
    assert api.set_power_state.await_count == 1
    assert api.get_device_state.await_count == 1


# ------------------------------------------------ a humidifier's values after a command


async def test_the_cloud_gets_time_to_take_a_humidifier_command() -> None:
    sm, router, mqtt, api = _rig()
    _add(sm, MIST_ID, _mist_caps(), DeviceType.HUMIDIFIER, sku="H7141")
    await router.register_with_hass()
    api.get_device_state.return_value = _mist_state(mode=3, humidity=60)
    await router.handle_humidifier_set_target(MIST_TOPIC, "45")
    await _settle(router)
    assert _last(mqtt, f"gv2mqtt/humidifier/{MIST_TOPIC}/notify-target") == "45"


async def test_a_target_the_cloud_never_reports_stays_as_commanded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(device_mod, "CLOUD_SETTLE_TIME", timedelta(0))
    sm, router, mqtt, api = _rig()
    dev = _add(sm, MIST_ID, _mist_caps(), DeviceType.HUMIDIFIER, sku="H7141")
    await router.register_with_hass()
    state = _mist_state(mode=3)
    humidity = state.capability_by_instance("humidity")
    assert humidity is not None
    humidity.state = {"value": ""}  # as a captured H7143 reports it
    api.get_device_state.return_value = state
    await router.handle_humidifier_set_target(MIST_TOPIC, "45")
    await _settle(router)
    assert dev.target_humidity_percent == 45


async def test_a_failed_humidifier_command_shows_the_real_value_again() -> None:
    sm, router, mqtt, api = _rig()
    dev = _add(sm, MIST_ID, _mist_caps(), DeviceType.HUMIDIFIER, sku="H7141")
    await router.register_with_hass()
    dev.set_http_device_state(_mist_state(mode=3, humidity=60))
    mqtt.published.clear()
    api.set_humidity.side_effect = RuntimeError("refused")
    await router.handle_humidifier_set_target(MIST_TOPIC, "45")
    assert _last(mqtt, f"gv2mqtt/humidifier/{MIST_TOPIC}/notify-target") == "60"


async def test_a_failed_humidifier_mode_shows_the_real_mode_again() -> None:
    sm, router, mqtt, api = _rig()
    dev = _add(sm, MIST_ID, _mist_caps(), DeviceType.HUMIDIFIER, sku="H7141")
    await router.register_with_hass()
    dev.set_http_device_state(_mist_state(mode=3, humidity=60))
    mqtt.published.clear()
    api.set_work_mode.side_effect = RuntimeError("refused")
    await router.handle_humidifier_set_mode(MIST_TOPIC, "Manual")
    assert _last(mqtt, f"gv2mqtt/humidifier/{MIST_TOPIC}/notify-mode") == "Auto"


# --------------------------------------------------------- commands queue per device


async def test_one_device_gets_its_commands_in_order_and_others_do_not_wait() -> None:
    release = asyncio.Event()
    done: list[str] = []

    async def handle(topic: str, payload: str) -> None:
        if payload == "slow":
            await release.wait()
        if payload == "fails":
            raise RuntimeError
        done.append(payload)

    queue = CommandQueue(handle)
    for topic, payload in [
        ("gv2mqtt/light/A/command", "slow"),
        ("gv2mqtt/A/set-mode-scene", "fails"),
        ("gv2mqtt/switch/A/command/x", "after"),
        ("gv2mqtt/light/B/command", "other"),
    ]:
        queue.put(topic, payload)
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert done == ["other"]
    release.set()
    await queue.join()
    assert done == ["other", "slow", "after"]


async def test_a_flooded_device_keeps_its_latest_commands() -> None:
    done: list[str] = []

    async def handle(_topic: str, payload: str) -> None:
        done.append(payload)

    queue = CommandQueue(handle)
    for n in range(MAX_WAITING_PER_DEVICE + 5):
        queue.put("gv2mqtt/light/A/command", str(n))
    await queue.join()
    assert done == [str(n) for n in range(5, MAX_WAITING_PER_DEVICE + 5)]


# ------------------------------------------------- the account changes while running


@pytest.mark.parametrize("change", ["added", "renamed", "nothing"])
async def test_a_new_or_renamed_device_is_registered_without_a_restart(
    monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    def lamp(name: str) -> HttpDeviceInfo:
        return HttpDeviceInfo(
            sku="H6072", device=LAMP_ID, device_name=name, capabilities=_light_caps()
        )

    sm, router, mqtt, api = _rig()
    api.get_devices = AsyncMock(return_value=[] if change == "added" else [lamp("Old")])
    await sm.enumerate_devices()
    await router.register_with_hass()
    mqtt.published.clear()
    api.get_devices.return_value = [lamp("Old" if change == "nothing" else "New")]
    monkeypatch.setattr(main_mod, "DISCOVERY_INTERVAL", 0.01)
    task = asyncio.create_task(main_mod.periodic_device_discovery(sm, router))
    await asyncio.sleep(0.3)
    task.cancel()
    config = f"homeassistant/light/gv2mqtt-{LAMP_TOPIC}/config"
    assert mqtt.topics().count(config) == (0 if change == "nothing" else 1)


# ------------------------------------------------- a LAN address is bound when it answers


async def _lan(
    monkeypatch: pytest.MonkeyPatch, sm: StateManager, *answers: LanDeviceStatus | None
) -> LanClient:
    monkeypatch.setattr(LanClient, "start", _fake_lan_start)
    monkeypatch.setenv("GOVEE_API_KEY", "k")
    monkeypatch.setenv("GOVEE_MQTT_HOST", "h")
    monkeypatch.setenv("GOVEE_LAN_DISCO_TIMEOUT", "0")
    lan = await main_mod.start_lan_client(Config(), sm)
    assert lan is not None
    monkeypatch.setattr(lan, "query_status", AsyncMock(side_effect=answers))
    return lan


STATUS = LanDeviceStatus(
    on=True,
    brightness=50,
    color=DeviceColor(r=1, g=2, b=3),
    color_temperature_kelvin=0,
)


async def test_a_light_that_misses_a_probe_keeps_the_address_it_had(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sm = StateManager(_api())
    dev = _add(sm, LAMP_ID, _light_caps())
    lan = await _lan(monkeypatch, sm, STATUS, None)
    found = lan._on_device_discovered
    assert found is not None
    assert await found(LanDevice(ip="10.0.0.5", device=LAMP_ID, sku="H6072"))
    assert not await found(LanDevice(ip="10.0.0.9", device=LAMP_ID, sku="H6072"))
    assert dev.lan_device is not None and dev.lan_device.ip == "10.0.0.5"


async def test_a_lan_only_device_that_goes_silent_is_sent_nothing_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sm = StateManager(_api())
    lan = await _lan(monkeypatch, sm, STATUS, *[None] * 10)
    found = lan._on_device_discovered
    assert found is not None
    assert await found(LanDevice(ip="10.0.0.5", device=LAMP_ID, sku="H6072"))
    for _ in range(6):
        await sm.poll_all_devices()
    assert sm.all_devices() == []
    assert isinstance(lan.query_status, AsyncMock)
    assert lan.query_status.await_count == 4  # the probe and three polls


@pytest.mark.parametrize("word", ["maybe", "disabled"])
def test_an_unreadable_yes_or_no_is_off_with_a_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, word: str
) -> None:
    monkeypatch.setenv("GOVEE_API_KEY", "k")
    monkeypatch.setenv("GOVEE_MQTT_HOST", "h")
    monkeypatch.setenv("GOVEE_LAN_ENABLED", word)
    assert Config().lan_enabled is False
    assert "GOVEE_LAN_ENABLED" in caplog.text


def test_a_segment_count_from_the_cloud_is_bounded() -> None:
    def segments(size: int, last: int) -> range | None:
        cap = DeviceCapability.model_validate(
            {
                "type": "devices.capabilities.segment_color_setting",
                "instance": "segmentedColorRgb",
                "parameters": {
                    "dataType": "STRUCT",
                    "fields": [
                        {
                            "fieldName": "segment",
                            "dataType": "Array",
                            "size": {"min": 1, "max": size},
                            "elementRange": {"min": 0, "max": last},
                        }
                    ],
                },
            }
        )
        sm = StateManager(_api())
        return get_segment_range(_add(sm, LAMP_ID, [cap]))

    assert segments(15, 14) == range(15)
    assert segments(1_000_000, 14) == range(15)
    assert segments(1_000_000, 999_999) == range(MAX_SEGMENTS)
