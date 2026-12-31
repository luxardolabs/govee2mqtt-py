"""Which LAN address a device's commands go to, when replies name it from elsewhere.

The LAN protocol is unauthenticated: any host can answer a scan with any device's
id and model. An address is trusted as a device while it answers a unicast scan
with that device's id. A known device moves only when the new address answers as
it and the current address no longer does. Only lights take a LAN address
(Govee's LAN API covers lights only); every other account device uses the cloud.

The fake LAN below answers the bridge's unicast scans and status requests from a
table of which device answers at which address. No real network is used.
"""

from __future__ import annotations

import asyncio
import json
import socket
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app.lan_api.client as client_mod
import app.main as main_mod
from app.lan_api.client import LanClient
from app.lan_api.models import CMD_PORT, LISTEN_PORT, SCAN_PORT
from app.platform_api.models import DeviceType, HttpDeviceInfo
from app.service.state_manager import StateManager

A_ID, A_IP = "AA:BB:CC:DD:EE:FF:00:01", "10.0.0.11"  # account light on the LAN
B_ID, B_IP = "AA:BB:CC:DD:EE:FF:00:02", "10.0.0.12"  # second account light on the LAN
HEATER_ID = "AA:BB:CC:DD:EE:FF:00:03"  # account heater (cloud only)
LATE_ID, LATE_IP = (
    "AA:BB:CC:DD:EE:FF:00:04",
    "10.0.0.14",
)  # account light, powers on late
ATTACKER = "10.0.0.66"
SKU = "H6072"
IDENTITY = 0.2  # identity-check and first-status wait in these tests, in seconds
SETTLE = 0.7  # long enough for one decision: two identity checks and a status probe


def _info(
    dev: str, name: str, kind: DeviceType = DeviceType.LIGHT, sku: str = SKU
) -> HttpDeviceInfo:
    return HttpDeviceInfo(
        sku=sku, device=dev, device_name=name, device_type=kind, capabilities=[]
    )


def _scan_reply(dev: str, sku: str = SKU) -> bytes:
    return json.dumps(
        {"msg": {"cmd": "scan", "data": {"device": dev, "sku": sku}}}
    ).encode()


STATUS_REPLY = json.dumps(
    {
        "msg": {
            "cmd": "devStatus",
            "data": {"onOff": 1, "brightness": 50, "color": {"r": 1, "g": 2, "b": 3}},
        }
    }
).encode()


class FakeLan:
    """Which device answers at which address: unicast scans and status requests."""

    def __init__(self, sm: StateManager, lan: LanClient) -> None:
        self.sm = sm
        self.lan = lan
        self.at: dict[str, str] = {}  # address -> the id it answers scans with
        self.sent: list[tuple[str, int]] = []
        self.sock = MagicMock(spec=socket.socket)
        self.sock.sendto.side_effect = self._sendto

    def _sendto(self, data: bytes, addr: tuple[str, int]) -> None:
        ip, port = addr
        self.sent.append(addr)
        dev = self.at.get(ip)
        if dev is None:
            return
        loop = asyncio.get_running_loop()
        if port == SCAN_PORT:
            loop.call_soon(
                self.lan._handle_datagram, _scan_reply(dev), (ip, LISTEN_PORT)
            )
        elif port == CMD_PORT and b"devStatus" in data:
            loop.call_soon(self.lan._handle_datagram, STATUS_REPLY, (ip, LISTEN_PORT))

    def send(self, dev: str, sender: str, sku: str = SKU) -> None:
        self.lan._handle_datagram(_scan_reply(dev, sku), (sender, LISTEN_PORT))

    async def reply(self, dev: str, sender: str, sku: str = SKU) -> None:
        """A scan reply naming *dev* arrives from *sender*; wait for the decision."""
        self.send(dev, sender, sku)
        while deciding := list(self.lan._scan_tasks):
            await asyncio.gather(*deciding)

    def ip_of(self, dev: str) -> str | None:
        device = self.sm.get_device_by_id(dev)
        assert device is not None
        return device.lan_device.ip if device.lan_device else None


async def _lan(monkeypatch: pytest.MonkeyPatch) -> FakeLan:
    monkeypatch.setattr(client_mod, "_IDENTITY_TIMEOUT", IDENTITY)
    monkeypatch.setattr(main_mod, "LAN_PROBE_TIMEOUT", IDENTITY)
    api = MagicMock()
    api.set_power_state = AsyncMock()
    sm = StateManager(api)
    for dev, name in ((A_ID, "A"), (B_ID, "B"), (LATE_ID, "Late")):
        sm.get_or_create_device(SKU, dev).set_http_device_info(_info(dev, name))
    sm.get_or_create_device("H7131", HEATER_ID).set_http_device_info(
        _info(HEATER_ID, "Heater", DeviceType.HEATER, "H7131")
    )
    holder: dict[str, FakeLan] = {}

    async def fake_start(self: LanClient, cb: Any) -> None:
        self._on_device_discovered = cb
        fake = FakeLan(sm, self)
        holder["lan"] = fake
        self._sender_sock = fake.sock

    cfg = MagicMock(
        lan_enabled=True,
        lan_broadcast_all=False,
        lan_broadcast_global=False,
        lan_disco_timeout=0,
    )
    with patch.object(LanClient, "start", fake_start):
        started = await main_mod.start_lan_client(cfg, sm)
    assert started is not None
    sm.lan_client = started
    fake = holder["lan"]
    fake.at = {A_IP: A_ID, B_IP: B_ID}
    await fake.reply(A_ID, A_IP)
    await fake.reply(B_ID, B_IP)
    assert (fake.ip_of(A_ID), fake.ip_of(B_ID)) == (A_IP, B_IP)
    return fake


# ---------------------------------------------------------------- a light that is where it was


async def test_forged_reply_does_not_move_a_light(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lan = await _lan(monkeypatch)
    await lan.reply(A_ID, ATTACKER)
    assert lan.ip_of(A_ID) == A_IP


async def test_impersonator_cannot_take_a_light_that_still_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lan = await _lan(monkeypatch)
    lan.at[ATTACKER] = A_ID  # the attacker answers scans as A too
    owners = []
    for _ in range(3):
        await lan.reply(A_ID, A_IP)
        await lan.reply(A_ID, ATTACKER)
        owners.append(lan.ip_of(A_ID))
    assert owners == [A_IP] * 3


async def test_spoofed_source_cannot_point_one_light_at_another(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lan = await _lan(monkeypatch)
    await lan.reply(A_ID, B_IP)  # B's address answers scans as B, not as A
    assert lan.ip_of(A_ID) == A_IP


async def test_reply_claiming_another_model_is_ignored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lan = await _lan(monkeypatch)
    del lan.at[A_IP]
    lan.at["10.0.0.21"] = A_ID
    await lan.reply(A_ID, "10.0.0.21", sku="H9999")
    assert lan.ip_of(A_ID) == A_IP


# ---------------------------------------------------------------- a light that really moved


async def test_light_that_moved_is_followed(monkeypatch: pytest.MonkeyPatch) -> None:
    lan = await _lan(monkeypatch)
    del lan.at[A_IP]
    lan.at["10.0.0.21"] = A_ID
    await lan.reply(A_ID, "10.0.0.21")
    assert lan.ip_of(A_ID) == "10.0.0.21"


async def test_lights_that_swap_addresses_are_both_followed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lan = await _lan(monkeypatch)
    lan.at = {A_IP: B_ID, B_IP: A_ID}  # a router restart swapped their leases
    await lan.reply(A_ID, B_IP)
    await lan.reply(B_ID, A_IP)
    assert (lan.ip_of(A_ID), lan.ip_of(B_ID)) == (B_IP, A_IP)


async def test_forged_replies_do_not_keep_a_moved_light_lost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each sender has its own check slot: a forger's replies cannot use up the light's."""
    lan = await _lan(monkeypatch)
    del lan.at[A_IP]
    lan.at["10.0.0.21"] = A_ID
    for _ in range(3):
        await lan.reply(A_ID, ATTACKER)  # an address that does not answer as A
    await lan.reply(A_ID, "10.0.0.21")
    assert lan.ip_of(A_ID) == "10.0.0.21"


async def test_moved_address_must_answer_as_the_light(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lan = await _lan(monkeypatch)
    del lan.at[A_IP]  # the light went quiet
    await lan.reply(A_ID, ATTACKER)  # from an address that does not answer as A
    assert lan.ip_of(A_ID) == A_IP


async def test_move_checks_per_sender_are_rate_limited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lan = await _lan(monkeypatch)
    lan.sent.clear()
    for _ in range(50):
        lan.send(A_ID, ATTACKER)
        await asyncio.sleep(0)
    await asyncio.sleep(SETTLE)
    assert lan.sent.count((ATTACKER, SCAN_PORT)) == 1


# ---------------------------------------------------------------- new devices


async def test_concurrent_first_replies_bind_one_address_everywhere(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lan = await _lan(monkeypatch)
    lan.at[LATE_IP] = LATE_ID
    lan.send(LATE_ID, LATE_IP)
    lan.send(LATE_ID, ATTACKER)
    await asyncio.sleep(SETTLE)
    assert lan.ip_of(LATE_ID) == LATE_IP
    assert lan.lan._known_devices[LATE_ID].ip == LATE_IP


async def test_refused_ids_do_not_lock_out_a_late_account_light(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lan = await _lan(monkeypatch)
    for i in range(300):
        lan.send(f"FE:ED:00:00:00:00:{i // 256:02X}:{i % 256:02X}", ATTACKER)
    await asyncio.sleep(SETTLE)
    lan.at[LATE_IP] = LATE_ID
    await lan.reply(LATE_ID, LATE_IP)
    assert lan.ip_of(LATE_ID) == LATE_IP


async def test_a_new_device_gets_one_status_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The sender may be forged: a reply is answered with one datagram, not a stream."""
    lan = await _lan(monkeypatch)
    lan.sent.clear()
    await lan.reply("C0:FF:EE:00:00:00:00:09", "192.0.2.9")
    assert [a for a in lan.sent if a[0] == "192.0.2.9"] == [("192.0.2.9", CMD_PORT)]


# ---------------------------------------------------------------- lights only


async def test_account_heater_never_takes_a_lan_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lan = await _lan(monkeypatch)
    lan.at[ATTACKER] = HEATER_ID
    await lan.reply(HEATER_ID, ATTACKER, sku="H7131")
    assert lan.ip_of(HEATER_ID) is None


async def test_account_light_takes_its_lan_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lan = await _lan(monkeypatch)
    lan.at[LATE_IP] = LATE_ID
    await lan.reply(LATE_ID, LATE_IP)
    assert lan.ip_of(LATE_ID) == LATE_IP


async def test_device_listed_later_as_a_heater_loses_lan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Lights only, also when an account re-read changes what a LAN-created device is."""
    lan = await _lan(monkeypatch)
    new_id = "AA:BB:CC:DD:EE:FF:00:09"
    await lan.reply(
        new_id, ATTACKER, sku="H7131"
    )  # LAN-only until the account lists it
    heater = _info(new_id, "New heater", DeviceType.HEATER, "H7131")
    monkeypatch.setattr(
        lan.sm.api_client, "get_devices", AsyncMock(return_value=[heater])
    )
    await lan.sm.enumerate_devices()
    dev = lan.sm.get_device_by_id(new_id)
    assert dev is not None and dev.lan_device is None
    assert new_id not in lan.lan._known_devices


async def test_move_check_table_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client_mod, "_MAX_MOVE_CHECKS", 64)
    lan = await _lan(monkeypatch)
    for i in range(300):
        ip = f"10.1.{i // 250}.{i % 250 + 1}"
        lan.at[ip] = A_ID  # every sender answers as A; A's own address still does too
        lan.send(A_ID, ip)
        for _ in range(4):
            await asyncio.sleep(0)
    await asyncio.sleep(SETTLE)
    assert lan.ip_of(A_ID) == A_IP
    assert len(lan.lan._move_checks) <= 64


async def test_id_case_variant_is_the_same_device(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lan = await _lan(monkeypatch)
    before = len(lan.sm.all_devices())
    await lan.reply(A_ID.lower(), ATTACKER)
    assert len(lan.sm.all_devices()) == before
    assert lan.ip_of(A_ID) == A_IP


async def test_one_datagram_back_per_forged_reply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lan = await _lan(monkeypatch)
    lan.sent.clear()
    await lan.reply(A_ID, "192.0.2.50")  # names a known light from a new sender
    assert lan.sent == [("192.0.2.50", SCAN_PORT)]
    lan.sent.clear()
    await lan.reply(LATE_ID, "192.0.2.51")  # first reply naming an account light
    assert lan.sent == [("192.0.2.51", CMD_PORT)]
