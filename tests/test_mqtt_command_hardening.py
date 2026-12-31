"""MQTT entry points under hostile or careless input: router dispatch, the main
loop, HA re-registration and the LAN registry.

Every test is in-process: the MQTT client and the Govee clients are mocks. Publishes are
validated with paho's own topic check (the one aiomqtt runs before sending), on a paho
client that is never connected.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import paho.mqtt.client as paho
import pytest
from paho.mqtt.enums import CallbackAPIVersion

import app.hass.router as router_mod
import app.main as main_mod
import app.service.state_manager as sm_mod
from app.device.device import Device
from app.hass.mqtt_client import MqttClient
from app.hass.router import HassRouter
from app.platform_api.models import (
    DeviceCapability,
    DeviceCapabilityKind,
    DeviceParameters,
    DeviceType,
    EnumOption,
    HttpDeviceInfo,
    HttpDeviceState,
    IntegerRange,
    StructField,
)
from app.service.state_manager import StateManager

REAL_ID = "AA:BB:CC:DD:EE:FF:00:11"
REAL_TOPIC = "AABBCCDDEEFF0011"

_PAHO = paho.Client(CallbackAPIVersion.VERSION2)


class FakeMqtt(MqttClient):
    """MqttClient stand-in: records publishes, rejects topics paho would reject."""

    def __init__(self) -> None:
        super().__init__("test-broker")
        self.published: list[tuple[str, Any, bool]] = []

    async def publish(
        self, topic: str, payload: str | bytes, qos: int = 0, retain: bool = False
    ) -> None:
        # paho validates the topic before checking the connection; raises ValueError
        # for '+', '#', empty or over-long topics, exactly as aiomqtt.publish would.
        _PAHO.publish(topic, payload, qos=0, retain=False)
        self.published.append((topic, payload, retain))

    async def publish_json(
        self, topic: str, obj: Any, qos: int = 0, retain: bool = False
    ) -> None:
        await self.publish(topic, json.dumps(obj), qos=qos, retain=retain)

    def topics(self) -> list[str]:
        return [t for t, _, _ in self.published]


def _onoff(instance: str, kind: DeviceCapabilityKind) -> DeviceCapability:
    return DeviceCapability(
        kind=kind,
        instance=instance,
        parameters=DeviceParameters(
            data_type="ENUM",
            options=[EnumOption(name="on", value=1), EnumOption(name="off", value=0)],
        ),
    )


def _light_caps() -> list[DeviceCapability]:
    return [
        _onoff("powerSwitch", DeviceCapabilityKind.ON_OFF),
        DeviceCapability(
            kind=DeviceCapabilityKind.RANGE,
            instance="brightness",
            parameters=DeviceParameters(
                data_type="INTEGER", range=IntegerRange(min=1, max=100, precision=1)
            ),
        ),
        DeviceCapability(
            kind=DeviceCapabilityKind.COLOR_SETTING,
            instance="colorRgb",
            parameters=DeviceParameters(
                data_type="INTEGER",
                range=IntegerRange(min=0, max=16777215, precision=1),
            ),
        ),
    ]


def _add(
    sm: StateManager,
    device_id: str,
    caps: list[DeviceCapability],
    device_type: DeviceType = DeviceType.LIGHT,
    name: str = "Lamp",
    sku: str = "H6072",
) -> Device:
    dev = sm.get_or_create_device(sku, device_id)
    dev.set_http_device_info(
        HttpDeviceInfo(
            sku=sku,
            device=device_id,
            device_name=name,
            device_type=device_type,
            capabilities=caps,
        )
    )
    return dev


def _api() -> MagicMock:
    api = MagicMock()
    for name in (
        "set_power_state",
        "set_brightness",
        "set_color_rgb",
        "set_color_temperature",
        "set_toggle_state",
        "set_scene_by_name",
        "set_work_mode",
        "set_humidity",
        "set_target_temperature",
        "set_segment_rgb",
        "set_segment_brightness",
    ):
        setattr(api, name, AsyncMock(return_value={}))
    api.list_scene_names = AsyncMock(return_value=[])

    async def _state(info: HttpDeviceInfo) -> HttpDeviceState:
        return HttpDeviceState(sku=info.sku, device=info.device, capabilities=[])

    api.get_device_state = AsyncMock(side_effect=_state)
    return api


def _rig() -> tuple[StateManager, HassRouter, FakeMqtt, MagicMock]:
    api = _api()
    sm = StateManager(api)
    mqtt = FakeMqtt()
    router = HassRouter(mqtt, sm, "homeassistant")
    return sm, router, mqtt, api


def _stub_register(router: HassRouter, monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    reg = AsyncMock()
    monkeypatch.setattr(router, "register_with_hass", reg)
    return reg


async def _drive_loop(router: HassRouter, messages: list[tuple[str, bytes]]) -> None:
    """Run app.main.mqtt_message_loop over a finite message stream."""

    async def gen() -> AsyncIterator[SimpleNamespace]:
        for topic, payload in messages:
            yield SimpleNamespace(topic=topic, payload=payload)

    fake = MagicMock()
    fake.client.messages = gen()
    await main_mod.mqtt_message_loop(fake, router)


def _stamp(seen: list[float]) -> Any:
    def side(*_a: Any, **_k: Any) -> dict[str, Any]:
        seen.append(time.monotonic())
        return {}

    return side


# ======================================================================
# F1: homeassistant/status "online" blocks the single dispatch loop
# ======================================================================


async def test_ha_online_does_not_hold_device_commands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sm, router, _mqtt, api = _rig()
    _add(sm, REAL_ID, _light_caps())
    # Production value is 15 s; 1 s keeps the test short and proves the same thing.
    monkeypatch.setattr(router_mod, "HASS_REGISTER_DELAY", 1)
    _stub_register(router, monkeypatch)
    seen: list[float] = []
    api.set_power_state.side_effect = _stamp(seen)

    start = time.monotonic()
    await _drive_loop(
        router,
        [
            ("homeassistant/status", b"online"),
            (f"gv2mqtt/light/{REAL_TOPIC}/command", b'{"state":"OFF"}'),
        ],
    )
    assert seen, "light command never reached the device"
    delay = seen[0] - start
    assert delay < 0.5, f"light OFF waited {delay:.2f}s behind an HA status message"


async def test_control_light_command_alone_is_immediate() -> None:
    sm, router, _mqtt, api = _rig()
    _add(sm, REAL_ID, _light_caps())
    seen: list[float] = []
    api.set_power_state.side_effect = _stamp(seen)
    start = time.monotonic()
    await _drive_loop(
        router, [(f"gv2mqtt/light/{REAL_TOPIC}/command", b'{"state":"OFF"}')]
    )
    assert seen and seen[0] - start < 0.5


async def test_online_replay_reregisters_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sm, router, _mqtt, _api_ = _rig()
    _add(sm, REAL_ID, _light_caps())
    monkeypatch.setattr(router_mod, "HASS_REGISTER_DELAY", 0)
    reg = _stub_register(router, monkeypatch)
    await _drive_loop(router, [("homeassistant/status", b"online")] * 20)
    assert router._reregister_task is not None
    await router._reregister_task
    n = reg.await_count
    assert n == 1, f"20 replayed 'online' messages caused {n} full re-registrations"


async def test_control_single_online_registers_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sm, router, _mqtt, _api_ = _rig()
    _add(sm, REAL_ID, _light_caps())
    monkeypatch.setattr(router_mod, "HASS_REGISTER_DELAY", 0)
    reg = _stub_register(router, monkeypatch)
    await _drive_loop(router, [("homeassistant/status", b"online")])
    assert router._reregister_task is not None
    await router._reregister_task
    assert reg.await_count == 1


async def test_shutdown_cancels_a_pending_reregistration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sm, router, _mqtt, _api_ = _rig()
    _add(sm, REAL_ID, _light_caps())
    reg = _stub_register(router, monkeypatch)
    await _drive_loop(router, [("homeassistant/status", b"online")])
    task = router._reregister_task
    assert task is not None and not task.done()
    await router.close()
    assert task.cancelled()
    assert reg.await_count == 0


# ======================================================================
# F2: request-platform-data has no rate limit: 1 message = 1 cloud API call
# ======================================================================


async def test_request_platform_data_burst_costs_one_cloud_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sm_mod, "PLATFORM_STATE_MIN_INTERVAL", 0.2)
    sm, router, _mqtt, api = _rig()
    _add(sm, REAL_ID, _light_caps())
    await _drive_loop(
        router, [(f"gv2mqtt/{REAL_TOPIC}/request-platform-data", b"")] * 200
    )
    await asyncio.gather(*router._refresh_tasks.values())
    n = api.get_device_state.await_count
    # the refresh running when the burst arrives, then one more read after it
    assert n <= 2, f"200 button messages made {n} Platform API state calls"


async def test_control_one_press_one_call() -> None:
    sm, router, _mqtt, api = _rig()
    _add(sm, REAL_ID, _light_caps())
    await _drive_loop(router, [(f"gv2mqtt/{REAL_TOPIC}/request-platform-data", b"")])
    await asyncio.gather(*router._refresh_tasks.values())
    assert api.get_device_state.await_count == 1


# ======================================================================
# F3: a LAN-announced device whose id is a real device's topic id hijacks its commands
# ======================================================================


class FakeLanClient:
    instances: list[FakeLanClient] = []

    def __init__(self, **_kw: Any) -> None:
        self.cb: Any = None
        self.send_turn = AsyncMock()
        self.send_brightness = AsyncMock()
        self.send_color_rgb = AsyncMock()
        self.send_color_temperature = AsyncMock()
        self.query_status = AsyncMock(return_value=None)
        self.discovered_count = 0
        FakeLanClient.instances.append(self)

    async def start(self, cb: Any) -> None:
        self.cb = cb


async def _start_fake_lan(
    sm: StateManager, monkeypatch: pytest.MonkeyPatch
) -> FakeLanClient:
    FakeLanClient.instances.clear()
    monkeypatch.setattr(main_mod, "LanClient", FakeLanClient)
    cfg = MagicMock(
        lan_enabled=True,
        lan_broadcast_all=False,
        lan_broadcast_global=False,
        lan_disco_timeout=0,
    )
    started = await main_mod.start_lan_client(cfg, sm)
    assert started is not None
    assert len(FakeLanClient.instances) == 1
    return FakeLanClient.instances[0]


async def test_lan_spoof_with_topic_id_cannot_take_real_light_commands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.lan_api.models import LanDevice

    sm, router, mqtt, api = _rig()
    _add(sm, REAL_ID, _light_caps())  # cloud-known light, no LAN
    lan = await _start_fake_lan(sm, monkeypatch)
    # Any LAN host answers a scan with the real light's topic-safe id (colons stripped).
    await lan.cb(LanDevice(ip="10.66.66.66", device=REAL_TOPIC, sku="H6072"))

    # HA turns the real light off via its own command topic.
    await router.dispatch_message(
        f"gv2mqtt/light/{REAL_TOPIC}/command", '{"state":"OFF"}'
    )
    assert not lan.send_turn.await_count, (
        f"command for the real light went to the spoofer: {lan.send_turn.await_args_list}; "
        f"cloud set_power_state calls={api.set_power_state.await_count}"
    )
    api.set_power_state.assert_awaited_once()


async def test_lan_spoof_cannot_publish_on_real_light_state_topic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.lan_api.models import LanDevice

    sm, router, mqtt, _api_ = _rig()
    _add(sm, REAL_ID, _light_caps())
    lan = await _start_fake_lan(sm, monkeypatch)
    await lan.cb(LanDevice(ip="10.66.66.66", device=REAL_TOPIC, sku="H6072"))
    mqtt.published.clear()
    await router.notify_all_states()
    owners = [t for t in mqtt.topics() if t == f"gv2mqtt/light/{REAL_TOPIC}/state"]
    assert len(owners) <= 1, (
        f"{len(owners)} registry devices publish to the real light's state topic"
    )


async def test_control_genuine_lan_announce_same_id_is_merged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.color import DeviceColor
    from app.lan_api.models import LanDevice, LanDeviceStatus

    sm, router, mqtt, _api_ = _rig()
    _add(sm, REAL_ID, _light_caps())
    lan = await _start_fake_lan(sm, monkeypatch)
    lan.query_status.return_value = LanDeviceStatus(
        on=True,
        brightness=50,
        color=DeviceColor(r=1, g=2, b=3),
        color_temperature_kelvin=0,
    )
    await lan.cb(LanDevice(ip="10.0.0.5", device=REAL_ID, sku="H6072"))
    await router.dispatch_message(
        f"gv2mqtt/light/{REAL_TOPIC}/command", '{"state":"OFF"}'
    )
    lan.send_turn.assert_awaited_once_with("10.0.0.5", False)
    assert len(sm.all_devices()) == 1
    mqtt.published.clear()
    await router.notify_all_states()
    owners = [t for t in mqtt.topics() if t == f"gv2mqtt/light/{REAL_TOPIC}/state"]
    assert len(owners) == 1


# ======================================================================
# F4: a '#' or '+' in a cloud capability instance aborts HA registration for all devices
# ======================================================================


async def _register_two(instance: str) -> FakeMqtt:
    sm, router, mqtt, _api_ = _rig()
    _add(
        sm,
        "11:22:33:44:55:66:77:88",
        [_onoff(instance, DeviceCapabilityKind.TOGGLE)],
        device_type=DeviceType.SOCKET,
        name="Plug",
    )
    _add(sm, REAL_ID, _light_caps())
    try:
        await router.register_with_hass()
    except Exception as exc:  # recorded so the assertions below judge the outcome
        mqtt.published.append(("<raised>", repr(exc), False))
    return mqtt


async def test_wildcard_in_cloud_instance_skips_only_that_capability() -> None:
    mqtt = await _register_two("nightlight#")
    topics = mqtt.topics()
    assert "gv2mqtt/availability" in topics, (
        f"availability never published; HA marks every entity unavailable. "
        f"last={mqtt.published[-1]}"
    )
    assert (
        f"homeassistant/button/gv2mqtt-{REAL_TOPIC}-request-platform-data/config"
        in topics
    ), "the second (healthy) device was never registered"


async def test_control_plain_instance_registers_everything() -> None:
    mqtt = await _register_two("nightlight")
    topics = mqtt.topics()
    assert "gv2mqtt/availability" in topics
    assert (
        f"homeassistant/button/gv2mqtt-{REAL_TOPIC}-request-platform-data/config"
        in topics
    )


async def test_hostile_device_name_stays_in_json() -> None:
    sm, router, mqtt, _api_ = _rig()
    evil = 'x"/#+\n' + "A" * 5000
    _add(sm, REAL_ID, _light_caps(), name=evil)
    await router.register_with_hass()
    for t, _payload, _ in mqtt.published:
        assert evil not in t
    configs = [json.loads(p) for t, p, _ in mqtt.published if t.endswith("/config")]
    assert configs and all(c["device"]["name"] == evil for c in configs)


# ======================================================================
# F5: out-of-range values reach the cloud unchecked (temperature, work mode, colour)
# ======================================================================


def _heater_caps() -> list[DeviceCapability]:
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
                        range=IntegerRange(min=5, max=35, precision=1),
                    ),
                    StructField(
                        field_name="unit", data_type="ENUM", default_value="Celsius"
                    ),
                ],
            ),
        ),
        DeviceCapability(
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
                            EnumOption(name="High", value=2),
                        ],
                    ),
                    StructField(field_name="modeValue", data_type="ENUM"),
                ],
            ),
        ),
    ]


async def test_heater_target_is_clamped_to_advertised_range() -> None:
    sm, router, _mqtt, api = _rig()
    _add(sm, REAL_ID, _heater_caps(), device_type=DeviceType.HEATER)
    await router.dispatch_message(
        f"gv2mqtt/{REAL_TOPIC}/set-temperature/targetTemperature/C", "1000000"
    )
    sent = [c.args[2:] for c in api.set_target_temperature.await_args_list]
    assert sent == [(35, "C")], f"heater target sent to cloud: {sent}"


async def test_heater_target_in_fahrenheit_uses_the_converted_range() -> None:
    sm, router, _mqtt, api = _rig()
    _add(sm, REAL_ID, _heater_caps(), device_type=DeviceType.HEATER)
    await router.dispatch_message(
        f"gv2mqtt/{REAL_TOPIC}/set-temperature/targetTemperature/F", "1000"
    )
    await router.dispatch_message(
        f"gv2mqtt/{REAL_TOPIC}/set-temperature/targetTemperature/F", "70"
    )
    sent = [c.args[2:] for c in api.set_target_temperature.await_args_list]
    assert sent == [(95, "F"), (70, "F")]


async def test_control_in_range_target_is_sent() -> None:
    sm, router, _mqtt, api = _rig()
    _add(sm, REAL_ID, _heater_caps(), device_type=DeviceType.HEATER)
    await router.dispatch_message(
        f"gv2mqtt/{REAL_TOPIC}/set-temperature/targetTemperature/C", "21"
    )
    assert [c.args[2:] for c in api.set_target_temperature.await_args_list] == [
        (21, "C")
    ]


async def test_number_topic_work_mode_must_be_declared() -> None:
    sm, router, _mqtt, api = _rig()
    _add(sm, REAL_ID, _heater_caps(), device_type=DeviceType.HEATER)
    await router.dispatch_message(f"gv2mqtt/number/{REAL_TOPIC}/command/Bogus/99", "-5")
    sent = [c.args[1:] for c in api.set_work_mode.await_args_list]
    assert all(wm in (1, 2) for wm, _ in sent), f"undeclared work modes sent: {sent}"


async def test_control_declared_work_mode_is_sent() -> None:
    sm, router, _mqtt, api = _rig()
    _add(sm, REAL_ID, _heater_caps(), device_type=DeviceType.HEATER)
    await router.dispatch_message(f"gv2mqtt/number/{REAL_TOPIC}/command/Low/1", "3")
    assert [c.args[1:] for c in api.set_work_mode.await_args_list] == [(1, 3)]


async def test_colour_components_are_clamped() -> None:
    sm, router, _mqtt, api = _rig()
    _add(sm, REAL_ID, _light_caps())
    await router.dispatch_message(
        f"gv2mqtt/light/{REAL_TOPIC}/command",
        '{"state":"ON","color":{"r":0,"g":256,"b":-1}}',
    )
    r, g, b = api.set_color_rgb.await_args.args[1:]
    assert all(0 <= c <= 255 for c in (r, g, b)), (
        f"rgb forwarded unclamped: {(r, g, b)}"
    )


async def test_control_valid_colour_forwarded() -> None:
    sm, router, _mqtt, api = _rig()
    _add(sm, REAL_ID, _light_caps())
    await router.dispatch_message(
        f"gv2mqtt/light/{REAL_TOPIC}/command",
        '{"state":"ON","color":{"r":10,"g":20,"b":30}}',
    )
    assert api.set_color_rgb.await_args.args[1:] == (10, 20, 30)


# ======================================================================
# HELD: malformed payloads and topics do not stop the dispatch loop
# ======================================================================


async def test_malformed_messages_do_not_stop_loop() -> None:
    sm, router, _mqtt, api = _rig()
    _add(sm, REAL_ID, _light_caps())
    cmd = f"gv2mqtt/light/{REAL_TOPIC}/command"
    junk = [
        (cmd, b"not json"),
        (cmd, b"[]"),
        (cmd, b"null"),
        (cmd, b"5"),
        (cmd, b'{"brightness": NaN}'),
        (cmd, b'{"brightness": Infinity}'),
        (cmd, b'{"brightness": ' + b"9" * 5000 + b"}"),
        (cmd, b'{"color": "red"}'),
        (cmd, b'{"color": {}}'),
        (cmd, b'{"color_temp": -1}'),
        (cmd, b"\xff\xfe\x00"),
        (cmd, b'{"effect": "' + b"A" * 2_000_000 + b'"}'),
        (f"gv2mqtt/light/{REAL_TOPIC}/command/x", b"{}"),
        (f"gv2mqtt/number/{REAL_TOPIC}/command/a/inf", b"1"),
        (f"gv2mqtt/number/{REAL_TOPIC}/command/a/1", b"inf"),
        (f"gv2mqtt/{REAL_TOPIC}/set-temperature/targetTemperature/C", b"inf"),
        (f"gv2mqtt/humidifier/{REAL_TOPIC}/set-target", b"-inf"),
        ("gv2mqtt/light/../command", b'{"state":"OFF"}'),
        ("gv2mqtt/light/nonexistent/command", b'{"state":"OFF"}'),
        ("gv2mqtt/switch/nonexistent/command/x", b"ON"),
    ]
    good = (cmd, b'{"state":"OFF"}')
    await _drive_loop(router, [*junk, good])
    assert api.set_power_state.await_count == 1
