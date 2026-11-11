"""A failing transport in the LAN → Platform cascade is reported, not silently dropped."""

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.lan_api.models import LanDevice
from app.service.state_manager import StateManager


async def test_lan_failure_is_logged_with_traceback_before_falling_back(
    caplog: pytest.LogCaptureFixture,
) -> None:
    api = MagicMock()
    api.set_power_state = AsyncMock()
    sm = StateManager(api)
    lan = MagicMock()
    lan.send_turn = AsyncMock(side_effect=OSError("LAN unreachable"))
    sm.lan_client = lan
    device = sm.get_or_create_device("H6072", "AA:BB:CC:DD:EE:FF:00:11")
    device.set_lan_device(LanDevice(ip="10.0.0.9", device=device.id, sku="H6072"))
    device.http_device_info = MagicMock()

    with caplog.at_level(logging.INFO):
        await sm.device_power_on(device, True)

    api.set_power_state.assert_awaited_once()  # the cascade still fell back to the Platform API
    warnings = [
        r
        for r in caplog.records
        if r.levelno == logging.WARNING and "LAN" in r.getMessage()
    ]
    assert len(warnings) == 1, [r.getMessage() for r in caplog.records]
    assert warnings[0].exc_info is not None
    assert "falling back" in warnings[0].getMessage()
