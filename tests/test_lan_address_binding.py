"""Which LAN address a known device's commands go to, when forged replies name it.

The LAN protocol is unauthenticated: any host can answer a scan with any device's
id and model. A device keeps its first address; it moves only when it has
stopped answering there, the reply claims the same model, and the new address
answers one status request itself. No real network: LanClient.start is replaced
and the sender socket is a recording mock.
"""

from __future__ import annotations

import asyncio
import json
import socket
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app.main as main_mod
from app.core.color import DeviceColor
from app.lan_api.client import LanClient
from app.lan_api.models import LanDeviceStatus
from app.platform_api.models import DeviceType, HttpDeviceInfo
from app.service.state_manager import StateManager

A_ID, A_IP = "AA:BB:CC:DD:EE:FF:00:01", "10.0.0.11"  # account light on the LAN
B_ID, B_IP = "AA:BB:CC:DD:EE:FF:00:02", "10.0.0.12"  # second account light on the LAN
LATE_ID, LATE_IP = (
    "AA:BB:CC:DD:EE:FF:00:04",
    "10.0.0.14",
)  # account light, powers on late
ATTACKER = "10.0.0.66"
SKU = "H6072"
STATUS = LanDeviceStatus(
    on=True, brightness=50, color=DeviceColor(), color_temperature_kelvin=0
)


def _info(dev: str, name: str) -> HttpDeviceInfo:
    return HttpDeviceInfo(
        sku=SKU,
        device=dev,
        device_name=name,
        device_type=DeviceType.LIGHT,
        capabilities=[],
    )


class Bridge:
    """The real start_lan_client callback and LanClient intake, with a recording socket."""

    def __init__(
        self, sm: StateManager, lan: LanClient, sent: list[tuple[bytes, str]]
    ) -> None:
        self.sm = sm
        self.lan = lan
        self.sent = sent
        # Which addresses answer a status request, as the stubbed query_status sees them
        self.answering: set[str] = set()

    async def reply(self, dev: str, sender: str, sku: str = SKU) -> None:
        raw = json.dumps(
            {"msg": {"cmd": "scan", "data": {"device": dev, "sku": sku}}}
        ).encode()
        self.lan._handle_datagram(raw, (sender, 4002))
        for _ in range(5):
            await asyncio.sleep(0)

    def ip_of(self, dev: str) -> str | None:
        device = self.sm.get_device_by_id(dev)
        assert device is not None
        return device.lan_device.ip if device.lan_device else None

    def went_quiet(self, dev: str) -> None:
        device = self.sm.get_device_by_id(dev)
        assert device is not None
        device.last_lan_device_status_update = datetime.now(UTC) - timedelta(minutes=5)


async def _bridge(monkeypatch: pytest.MonkeyPatch) -> Bridge:
    api = MagicMock()
    api.set_power_state = AsyncMock()
    sm = StateManager(api)
    for dev, name in ((A_ID, "A"), (B_ID, "B"), (LATE_ID, "Late")):
        sm.get_or_create_device(SKU, dev).set_http_device_info(_info(dev, name))
    sent: list[tuple[bytes, str]] = []
    sock = MagicMock(spec=socket.socket)
    sock.sendto.side_effect = lambda data, addr: sent.append((data, addr[0]))

    async def fake_start(self: LanClient, cb: Any) -> None:
        self._on_device_discovered = cb
        self._sender_sock = sock

    cfg = MagicMock(
        lan_enabled=True,
        lan_broadcast_all=False,
        lan_broadcast_global=False,
        lan_disco_timeout=0,
    )
    with patch.object(LanClient, "start", fake_start):
        lan = await main_mod.start_lan_client(cfg, sm)
    assert lan is not None
    sm.lan_client = lan
    bridge = Bridge(sm, lan, sent)

    async def query_status(
        lan_dev: Any, timeout: float = 10.0, retry_interval: float = 0.35
    ) -> LanDeviceStatus | None:
        return STATUS if lan_dev.ip in bridge.answering else None

    monkeypatch.setattr(lan, "query_status", query_status)
    bridge.answering = {A_IP, B_IP, LATE_IP}
    await bridge.reply(A_ID, A_IP)
    await bridge.reply(B_ID, B_IP)
    return bridge


async def test_known_light_keeps_its_address_against_a_forged_reply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge = await _bridge(monkeypatch)
    bridge.answering.add(ATTACKER)  # the attacker answers status requests too
    await bridge.reply(A_ID, ATTACKER)
    assert bridge.ip_of(A_ID) == A_IP


async def test_alternating_replies_never_hand_over_the_light(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge = await _bridge(monkeypatch)
    bridge.answering.add(ATTACKER)
    owners = []
    for _ in range(10):
        await bridge.reply(A_ID, A_IP)
        await bridge.reply(A_ID, ATTACKER)
        owners.append(bridge.ip_of(A_ID))
    assert owners == [A_IP] * 10


async def test_spoofed_source_cannot_point_one_light_at_another(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge = await _bridge(monkeypatch)
    await bridge.reply(A_ID, B_IP)
    assert bridge.ip_of(A_ID) == A_IP


async def test_light_that_moved_is_followed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A real move (a new DHCP lease): silent at the old address, answering at the new."""
    bridge = await _bridge(monkeypatch)
    bridge.went_quiet(A_ID)
    bridge.answering.discard(A_IP)
    bridge.answering.add("10.0.0.21")
    await bridge.reply(A_ID, "10.0.0.21")
    assert bridge.ip_of(A_ID) == "10.0.0.21"


async def test_move_needs_the_new_address_to_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge = await _bridge(monkeypatch)
    bridge.went_quiet(A_ID)
    await bridge.reply(A_ID, ATTACKER)  # the attacker does not answer status
    assert bridge.ip_of(A_ID) == A_IP


async def test_move_must_claim_the_same_model(monkeypatch: pytest.MonkeyPatch) -> None:
    bridge = await _bridge(monkeypatch)
    await bridge.reply("C0:FF:EE:00:00:00:00:01", "10.0.0.20", sku="H6008")
    bridge.went_quiet("C0:FF:EE:00:00:00:00:01")
    bridge.answering.add(ATTACKER)
    await bridge.reply("C0:FF:EE:00:00:00:00:01", ATTACKER, sku="H9999")
    assert bridge.ip_of("C0:FF:EE:00:00:00:00:01") == "10.0.0.20"


async def test_move_attempts_are_rate_limited(monkeypatch: pytest.MonkeyPatch) -> None:
    bridge = await _bridge(monkeypatch)
    bridge.went_quiet(A_ID)
    probes: list[str] = []

    async def counting_query(
        lan_dev: Any, timeout: float = 10.0, retry_interval: float = 0.35
    ) -> None:
        probes.append(lan_dev.ip)

    monkeypatch.setattr(bridge.lan, "query_status", counting_query)
    for k in range(200):
        await bridge.reply(A_ID, "192.0.2.1" if k % 2 else "192.0.2.2")
    assert len(probes) == 1, probes


async def test_refused_ids_do_not_lock_out_a_late_account_light(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge = await _bridge(monkeypatch)
    for i in range(300):
        await bridge.reply(f"FE:ED:00:00:00:00:{i // 256:02X}:{i % 256:02X}", ATTACKER)
    await bridge.reply(LATE_ID, LATE_IP)
    assert bridge.ip_of(LATE_ID) == LATE_IP


async def test_a_new_device_gets_one_status_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The sender may be forged: the bridge answers a reply with one datagram, not a stream."""
    bridge = await _bridge(monkeypatch)
    monkeypatch.setattr(
        bridge.lan, "query_status", LanClient.query_status.__get__(bridge.lan)
    )
    monkeypatch.setattr(main_mod, "LAN_PROBE_TIMEOUT", 0.05)
    bridge.sent.clear()
    await bridge.reply("C0:FF:EE:00:00:00:00:09", "192.0.2.9")
    await asyncio.sleep(0.2)
    assert [ip for _, ip in bridge.sent] == ["192.0.2.9"]
