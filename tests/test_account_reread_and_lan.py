"""An account re-read is authoritative over what LAN replies claimed: the model,
whether the device may use LAN, and LAN reads that finish after it was unbound."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.device.device import Device
from app.lan_api.models import LISTEN_PORT
from app.platform_api.models import DeviceType
from app.service.state_manager import StateManager
from tests.test_lan_address_binding import (
    A_ID,
    A_IP,
    ATTACKER,
    LATE_ID,
    LATE_IP,
    SKU,
    STATUS_REPLY,
    _info,
    _lan,
)

PLUG_ID = "AA:BB:CC:DD:EE:FF:00:0A"


def _iot(sm: StateManager, dev: Device) -> MagicMock:
    iot = MagicMock()
    iot.send_power = AsyncMock()
    sm.iot_client = iot
    dev.undoc_device_topic = "GA/plugtopic"
    return iot


# ----------------------------------------------------------------- F1: LAN-chosen sku sticks


async def test_account_model_replaces_a_lan_claimed_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A LAN host answers first for an id the account lists later as a smart plug."""
    lan = await _lan(monkeypatch)
    await lan.reply(
        PLUG_ID, ATTACKER, sku="H6072"
    )  # LAN-only until the account lists it
    plug = _info(PLUG_ID, "Plug", DeviceType.SOCKET, "H5080")
    monkeypatch.setattr(
        lan.sm.api_client, "get_devices", AsyncMock(return_value=[plug])
    )
    await lan.sm.enumerate_devices()
    dev = lan.sm.get_device_by_id(PLUG_ID)
    assert dev is not None and dev.lan_device is None  # the fix's drop works
    iot = _iot(lan.sm, dev)
    await lan.sm.device_power_on(dev, True)
    assert dev.sku == "H5080"
    assert iot.send_power.await_args.args[2] == "H5080"


async def test_control_account_listed_first_keeps_its_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lan = await _lan(monkeypatch)
    plug = _info(PLUG_ID, "Plug", DeviceType.SOCKET, "H5080")
    monkeypatch.setattr(
        lan.sm.api_client, "get_devices", AsyncMock(return_value=[plug])
    )
    await lan.sm.enumerate_devices()
    await lan.reply(PLUG_ID, ATTACKER, sku="H6072")
    dev = lan.sm.get_device_by_id(PLUG_ID)
    assert dev is not None and dev.lan_device is None
    iot = _iot(lan.sm, dev)
    await lan.sm.device_power_on(dev, True)
    assert dev.sku == "H5080"
    assert iot.send_power.await_args.args[2] == "H5080"


async def test_dropped_other_model_light_does_not_rebind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Commit claim: a LAN-first device the account lists as another model loses LAN.
    It does, until the very next reply naming the LAN-chosen model."""
    lan = await _lan(monkeypatch)
    new_id = "AA:BB:CC:DD:EE:FF:00:0B"
    await lan.reply(new_id, ATTACKER, sku="H9999")
    light = _info(new_id, "New light", DeviceType.LIGHT, SKU)
    monkeypatch.setattr(
        lan.sm.api_client, "get_devices", AsyncMock(return_value=[light])
    )
    await lan.sm.enumerate_devices()
    assert lan.ip_of(new_id) is None
    await lan.reply(
        new_id, ATTACKER, sku="H9999"
    )  # the model the account does NOT list
    assert lan.ip_of(new_id) is None


# ------------------------------------------------- F2: drop racing an in-flight LAN status


async def test_lan_read_finishing_after_the_drop_is_discarded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lan = await _lan(monkeypatch)
    dev = lan.sm.get_device_by_id(A_ID)
    assert dev is not None
    lan.at.pop(A_IP)  # the status answer is delivered by hand below
    poll = asyncio.create_task(lan.sm.poll_device(dev))
    for _ in range(5):
        await asyncio.sleep(0)
    heater = _info(A_ID, "A", DeviceType.HEATER, SKU)
    monkeypatch.setattr(
        lan.sm.api_client, "get_devices", AsyncMock(return_value=[heater])
    )
    await lan.sm.enumerate_devices()
    assert dev.lan_device is None and dev.lan_device_status is None
    lan.lan._handle_datagram(STATUS_REPLY, (A_IP, LISTEN_PORT))
    await poll
    assert dev.lan_device_status is None


async def test_drop_during_the_first_probe_does_not_block_a_later_bind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Honest light binds; an account re-read during its 1 s first-status wait drops it
    (model listed differently); the account then lists it as the same light again:
    the light's honest replies never re-bind it."""
    lan = await _lan(monkeypatch)
    lan.send(LATE_ID, LATE_IP)  # LATE_IP not in lan.at: status answered by hand
    for _ in range(5):
        await asyncio.sleep(0)
    dev = lan.sm.get_device_by_id(LATE_ID)
    assert dev is not None and dev.lan_device is not None  # bound, awaiting status
    other = _info(LATE_ID, "Late", DeviceType.HEATER, SKU)
    monkeypatch.setattr(
        lan.sm.api_client, "get_devices", AsyncMock(return_value=[other])
    )
    await lan.sm.enumerate_devices()
    assert lan.ip_of(LATE_ID) is None
    lan.lan._handle_datagram(STATUS_REPLY, (LATE_IP, LISTEN_PORT))
    await asyncio.sleep(0.3)
    # account lists it as a light again
    light = _info(LATE_ID, "Late")
    monkeypatch.setattr(
        lan.sm.api_client, "get_devices", AsyncMock(return_value=[light])
    )
    await lan.sm.enumerate_devices()
    lan.at[LATE_IP] = LATE_ID
    await lan.reply(LATE_ID, LATE_IP)
    assert lan.ip_of(LATE_ID) == LATE_IP


async def test_control_drop_then_relist_rebinds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lan = await _lan(monkeypatch)
    lan.at[LATE_IP] = LATE_ID
    await lan.reply(LATE_ID, LATE_IP)
    assert lan.ip_of(LATE_ID) == LATE_IP
    other = _info(LATE_ID, "Late", DeviceType.HEATER, SKU)
    monkeypatch.setattr(
        lan.sm.api_client, "get_devices", AsyncMock(return_value=[other])
    )
    await lan.sm.enumerate_devices()
    assert lan.ip_of(LATE_ID) is None
    dev = lan.sm.get_device_by_id(LATE_ID)
    assert dev is not None and dev.lan_device_status is None
    light = _info(LATE_ID, "Late")
    monkeypatch.setattr(
        lan.sm.api_client, "get_devices", AsyncMock(return_value=[light])
    )
    await lan.sm.enumerate_devices()
    await lan.reply(LATE_ID, LATE_IP)
    assert lan.ip_of(LATE_ID) == LATE_IP
