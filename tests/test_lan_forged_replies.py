"""Forged LAN datagrams on 4002: what any host on the LAN can send the bridge.

The container runs on the host network and the Govee LAN protocol has no
authentication, so scan and devStatus replies are untrusted input. No real
network is used: LanClient.start is replaced (no socket), the sender socket is a
recording fake, and the one real socket is bound to 127.0.0.1.
"""

from __future__ import annotations

import asyncio
import json
import socket
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.color import DeviceColor
from app.hass.mqtt_client import MqttClient
from app.hass.router import HassRouter
from app.lan_api.client import LanClient, _LanProtocol
from app.lan_api.models import LanDevice, LanDeviceStatus
from app.main import MAX_LAN_ONLY_DEVICES, start_lan_client
from app.platform_api.models import (
    DeviceCapability,
    DeviceCapabilityKind,
    DeviceParameters,
    DeviceType,
    EnumOption,
    HttpDeviceInfo,
    IntegerRange,
)
from app.service import state_manager as state_manager_mod
from app.service.state_manager import StateManager

REAL_ID = "AA:BB:CC:DD:EE:FF:00:11"
REAL_TOPIC_ID = "AABBCCDDEEFF0011"
REAL_IP = "10.0.0.9"
ATTACKER_IP = "10.0.0.66"


class FakeMqtt(MqttClient):
    """MqttClient that records publishes and refuses wildcard topics, as paho does."""

    def __init__(self) -> None:
        super().__init__("test-broker")
        self.published: list[tuple[str, str | bytes]] = []

    async def publish(
        self, topic: str, payload: str | bytes, qos: int = 0, retain: bool = False
    ) -> None:
        if "#" in topic or "+" in topic:
            raise ValueError("wildcard in publish topic")
        self.published.append((topic, payload))

    async def publish_json(
        self, topic: str, obj: Any, qos: int = 0, retain: bool = False
    ) -> None:
        await self.publish(topic, json.dumps(obj, separators=(",", ":")), qos, retain)


class FakeSock:
    """The LAN sender socket: a socket.socket mock that records every sendto."""

    def __init__(self) -> None:
        self.sent: list[tuple[bytes, tuple[str, int]]] = []
        self.sock = MagicMock(spec=socket.socket)
        self.sock.sendto.side_effect = lambda data, addr: self.sent.append((data, addr))


def _light_info() -> HttpDeviceInfo:
    caps = [
        DeviceCapability(
            kind=DeviceCapabilityKind.ON_OFF,
            instance="powerSwitch",
            parameters=DeviceParameters(
                data_type="ENUM",
                options=[
                    EnumOption(name="on", value=1),
                    EnumOption(name="off", value=0),
                ],
            ),
        ),
        DeviceCapability(
            kind=DeviceCapabilityKind.RANGE,
            instance="brightness",
            parameters=DeviceParameters(
                data_type="INTEGER",
                unit="unit.percent",
                range=IntegerRange(min=1, max=100, precision=1),
            ),
        ),
    ]
    return HttpDeviceInfo(
        sku="H6072",
        device=REAL_ID,
        device_name="Living Room",
        device_type=DeviceType.LIGHT,
        capabilities=caps,
    )


def _stub(obj: Any, name: str, value: Any) -> Any:
    setattr(obj, name, value)
    return value


async def _bridge() -> tuple[StateManager, LanClient, HassRouter, FakeMqtt, FakeSock]:
    """The real startup path (main.start_lan_client) with sockets replaced by fakes."""
    api = MagicMock()
    api.list_scene_names = AsyncMock(return_value=[])
    api.get_device_state = AsyncMock(side_effect=RuntimeError("no cloud in test"))
    api.set_power_state = AsyncMock()
    sm = StateManager(api)
    real = sm.get_or_create_device("H6072", REAL_ID)
    real.set_http_device_info(_light_info())
    real.set_lan_device(LanDevice(ip=REAL_IP, device=REAL_ID, sku="H6072"))

    sock = FakeSock()

    async def fake_start(self: LanClient, cb: Any) -> None:
        self._on_device_discovered = cb
        self._sender_sock = sock.sock

    cfg = MagicMock(
        lan_enabled=True,
        lan_broadcast_all=False,
        lan_broadcast_global=False,
        lan_disco_timeout=0,
    )
    with patch.object(LanClient, "start", fake_start):
        lan = await start_lan_client(cfg, sm)
    assert lan is not None
    mqtt = FakeMqtt()
    router = HassRouter(mqtt, sm)
    return sm, lan, router, mqtt, sock


async def _deliver(lan: LanClient, payload: Any, sender: str = ATTACKER_IP) -> None:
    raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    lan._handle_datagram(raw, (sender, 4002))
    for _ in range(5):
        await asyncio.sleep(0)


def _scan(device: str, sku: Any = "H6072", ip: str | None = None) -> dict[str, Any]:
    data: dict[str, Any] = {"device": device, "sku": sku}
    if ip is not None:
        data["ip"] = ip
    return {"msg": {"cmd": "scan", "data": data}}


def _fast_status(lan: LanClient) -> AsyncMock:
    # Don't wait 5-10 s on nobody answering
    mock = AsyncMock(return_value=None)
    _stub(lan, "query_status", mock)
    return mock


# ---------------------------------------------------------------------------
# 1. A forged scan reply with a non-string sku makes HA registration raise
# ---------------------------------------------------------------------------


async def test_control_register_with_hass_ok_after_benign_lan_device() -> None:
    sm, lan, router, mqtt, _ = await _bridge()
    _fast_status(lan)
    await _deliver(lan, _scan("11:22:33:44:55:66:77:88", sku="H6008"))
    with patch("app.hass.router.asyncio.sleep", AsyncMock()):
        await router.register_with_hass()
    assert any(t.endswith(f"gv2mqtt-{REAL_TOPIC_ID}/config") for t, _ in mqtt.published)


async def test_register_with_hass_survives_forged_sku() -> None:
    sm, lan, router, mqtt, _ = await _bridge()
    _fast_status(lan)
    await _deliver(
        lan, _scan("11:22:33:44:55:66:77:99", sku=["x"])
    )  # one small datagram
    with patch("app.hass.router.asyncio.sleep", AsyncMock()):
        await router.register_with_hass()  # raises TypeError: unhashable type: 'list'
    assert any(t.endswith(f"gv2mqtt-{REAL_TOPIC_ID}/config") for t, _ in mqtt.published)


# ---------------------------------------------------------------------------
# 2. Shadow ID: a forged device whose id equals the real device's topic id
#    captures every HA command for the real light
# ---------------------------------------------------------------------------


async def _send_off(router: HassRouter, lan: LanClient) -> list[str]:
    send_turn = AsyncMock()
    _stub(lan, "send_turn", send_turn)
    with patch.object(
        router.state_manager, "poll_device", AsyncMock(return_value=True)
    ):
        await router.handle_light_command(REAL_TOPIC_ID, '{"state":"OFF"}')
    return [c.args[0] for c in send_turn.await_args_list]


async def test_control_ha_off_reaches_real_device() -> None:
    sm, lan, router, mqtt, _ = await _bridge()
    _fast_status(lan)
    assert await _send_off(router, lan) == [REAL_IP]


async def test_ha_off_reaches_real_device_after_shadow_scan_reply() -> None:
    sm, lan, router, mqtt, _ = await _bridge()
    _fast_status(lan)
    await _deliver(lan, _scan(REAL_TOPIC_ID))  # id with the colons stripped
    resolved = sm.resolve_device(REAL_TOPIC_ID)
    assert resolved is not None and resolved.id == REAL_ID
    assert await _send_off(router, lan) == [REAL_IP]


async def test_shadow_reply_with_broadcast_ip_sends_nothing_to_broadcast() -> None:
    sm, lan, router, mqtt, sock = await _bridge()
    _fast_status(lan)
    await _deliver(lan, _scan(REAL_TOPIC_ID, ip="255.255.255.255"))
    with patch.object(sm, "poll_device", AsyncMock(return_value=True)):
        await router.handle_light_command(REAL_TOPIC_ID, '{"state":"OFF"}')
    dests = [addr for _, addr in sock.sent]
    assert ("255.255.255.255", 4003) not in dests, dests


async def test_shadow_reply_does_not_overwrite_real_light_state() -> None:
    sm, lan, router, mqtt, _ = await _bridge()
    real = sm.get_device_by_id(REAL_ID)
    assert real is not None
    real.set_lan_device_status(
        LanDeviceStatus(
            on=True,
            brightness=80,
            color=DeviceColor(1, 2, 3),
            color_temperature_kelvin=0,
        )
    )
    _stub(
        lan,
        "query_status",
        AsyncMock(
            return_value=LanDeviceStatus(
                on=False, brightness=0, color=DeviceColor(), color_temperature_kelvin=0
            )
        ),
    )
    await _deliver(lan, _scan(REAL_TOPIC_ID))
    await router.notify_all_states()
    states = [
        json.loads(p)
        for t, p in mqtt.published
        if t == f"gv2mqtt/light/{REAL_TOPIC_ID}/state"
    ]
    assert all(s.get("state") == "ON" for s in states), states


# ---------------------------------------------------------------------------
# 3. Malformed datagrams: an exception escapes _handle_datagram
# ---------------------------------------------------------------------------

MALFORMED = {
    "json_list": b"[1]",
    "json_number": b"42",
    "deep_nesting": b"[" * 200000 + b"]" * 200000,
    "huge_int_digits": b'{"msg":{"cmd":"scan","data":{"x":' + b"9" * 5000 + b"}}}",
    "status_data_list": b'{"msg":{"cmd":"devStatus","data":[]}}',
    "status_brightness_str": b'{"msg":{"cmd":"devStatus","data":{"brightness":"x"}}}',
    "status_brightness_inf": b'{"msg":{"cmd":"devStatus","data":{"brightness":1e400}}}',
    "status_color_int": b'{"msg":{"cmd":"devStatus","data":{"color":5}}}',
}


async def test_control_non_json_and_bad_utf8_are_dropped() -> None:
    lan = LanClient()
    for raw in (b"not json", b"\xff\xfe\xfd", b"", b"{}", b'{"msg":"x"}'):
        lan._handle_datagram(raw, (ATTACKER_IP, 4002))


@pytest.mark.parametrize("name", list(MALFORMED))
async def test_malformed_datagram_does_not_raise(name: str) -> None:
    lan = LanClient()
    lan._handle_datagram(MALFORMED[name], (ATTACKER_IP, 4002))


async def test_real_listener_survives_malformed_datagrams() -> None:
    """Real asyncio UDP endpoint on 127.0.0.1 (isolated netns): does a raising
    datagram_received close the listener? Characterisation."""
    loop = asyncio.get_running_loop()
    seen: list[str] = []
    lan = LanClient()

    async def cb(dev: LanDevice) -> None:
        seen.append(dev.device)

    lan._on_device_discovered = cb
    transport, _ = await loop.create_datagram_endpoint(
        lambda: _LanProtocol(lan), local_addr=("127.0.0.1", 0)
    )
    port = transport.get_extra_info("sockname")[1]
    tx, _ = await loop.create_datagram_endpoint(
        asyncio.DatagramProtocol, remote_addr=("127.0.0.1", port)
    )
    try:
        for raw in (
            MALFORMED["json_list"],
            MALFORMED["status_data_list"],
            MALFORMED["huge_int_digits"],
        ):
            tx.sendto(raw)
            await asyncio.sleep(0.05)
        tx.sendto(json.dumps(_scan("DE:AD:BE:EF:00:00:00:01")).encode())
        await asyncio.sleep(0.2)
        assert not transport.is_closing()
        assert seen == ["DE:AD:BE:EF:00:00:00:01"]
    finally:
        tx.close()
        transport.close()


# ---------------------------------------------------------------------------
# 4. Flood: unbounded registry and per-cycle poll cost
# ---------------------------------------------------------------------------


async def test_control_repeated_real_device_reply_does_not_grow_registry() -> None:
    sm, lan, router, mqtt, _ = await _bridge()
    _fast_status(lan)
    for _ in range(2000):
        await _deliver(lan, _scan(REAL_ID, ip=REAL_IP), sender=REAL_IP)
    assert len(sm.all_devices()) == 1


async def test_flood_of_forged_ids_is_bounded() -> None:
    sm, lan, router, mqtt, _ = await _bridge()
    _fast_status(lan)
    for i in range(2000):
        await _deliver(lan, _scan(f"FF:FF:FF:FF:FF:FF:{i // 256:02X}:{i % 256:02X}"))
    assert len(sm.all_devices()) <= 1 + MAX_LAN_ONLY_DEVICES


async def test_lan_only_devices_are_capped() -> None:
    sm, lan, router, mqtt, _ = await _bridge()
    _fast_status(lan)
    for i in range(MAX_LAN_ONLY_DEVICES + 20):
        await _deliver(lan, _scan(f"FF:FF:FF:FF:FF:FF:00:{i:02X}"))
    assert len(sm.all_devices()) == 1 + MAX_LAN_ONLY_DEVICES


async def test_silent_lan_devices_do_not_stall_the_poll_cycle() -> None:
    """Devices that never answer cost one LAN wait per batch of polls, not one each."""
    sm, lan, router, mqtt, _ = await _bridge()
    _fast_status(lan)
    for i in range(MAX_LAN_ONLY_DEVICES):
        await _deliver(lan, _scan(f"FF:FF:FF:FF:FF:FF:00:{i:02X}"))
    wait = 0.2

    async def unanswered(lan_dev: LanDevice, timeout: float = 10.0) -> None:
        await asyncio.sleep(wait)

    _stub(lan, "query_status", unanswered)
    loop = asyncio.get_running_loop()
    started = loop.time()
    await sm.poll_all_devices()
    elapsed = loop.time() - started
    batches = -(-(MAX_LAN_ONLY_DEVICES + 1) // state_manager_mod.POLL_CONCURRENCY)
    assert elapsed < wait * (batches + 1), elapsed


async def test_known_device_answering_from_a_new_address_is_followed() -> None:
    sm, lan, router, mqtt, _ = await _bridge()
    _fast_status(lan)
    await _deliver(lan, _scan(REAL_ID), sender=REAL_IP)
    await _deliver(lan, _scan(REAL_ID), sender="10.0.0.10")
    real = sm.get_device_by_id(REAL_ID)
    assert real is not None and real.lan_device is not None
    assert real.lan_device.ip == "10.0.0.10"


async def test_reply_claiming_an_account_device_as_another_model_is_ignored() -> None:
    sm, lan, router, mqtt, _ = await _bridge()
    _fast_status(lan)
    await _deliver(lan, _scan(REAL_ID, sku="H7131"))
    real = sm.get_device_by_id(REAL_ID)
    assert real is not None and real.lan_device is not None
    assert real.lan_device.ip == REAL_IP


# ---------------------------------------------------------------------------
# 5. Reflection: a forged scan reply makes the bridge send to any address
# ---------------------------------------------------------------------------


async def test_scan_reply_cannot_point_the_bridge_at_another_host() -> None:
    sm, lan, router, mqtt, sock = await _bridge()  # real query_status: not stubbed here
    await _deliver(lan, _scan("FF:FF:FF:FF:FF:FF:00:01", ip="192.0.2.1"))
    await asyncio.sleep(1.0)
    dests = {addr for _, addr in sock.sent}
    assert dests <= {(ATTACKER_IP, 4003)}, dests


# ---------------------------------------------------------------------------
# 6. Forged status values are not range-checked (sender = waited IP, i.e. spoofed)
# ---------------------------------------------------------------------------


async def _status_flow(brightness: int) -> list[dict[str, Any]]:
    sm, lan, router, mqtt, sock = await _bridge()
    real = sm.get_device_by_id(REAL_ID)
    assert real is not None and real.lan_device is not None
    task = asyncio.create_task(lan.query_status(real.lan_device, timeout=1.0))
    await asyncio.sleep(0)
    await _deliver(
        lan,
        {
            "msg": {
                "cmd": "devStatus",
                "data": {
                    "onOff": 1,
                    "brightness": brightness,
                    "color": {"r": 1, "g": 2, "b": 3},
                    "colorTemInKelvin": 0,
                },
            }
        },
        sender=REAL_IP,
    )
    status = await task
    assert status is not None
    real.set_lan_device_status(status)
    await router.notify_device_state(real)
    return [json.loads(p) for t, p in mqtt.published if t.endswith("/state")]


async def test_control_in_range_status_published() -> None:
    states = await _status_flow(55)
    assert states[-1]["brightness"] == 55


async def test_out_of_range_status_brightness_clamped() -> None:
    states = await _status_flow(100000)
    assert 0 <= states[-1]["brightness"] <= 100, states
