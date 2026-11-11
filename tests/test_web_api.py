"""Tests for the web UI API."""

from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import web
from pytest_aiohttp import AiohttpClient

from app.device.device import Device
from app.device.state import DeviceColor, DeviceState
from app.lan_api.models import LanDevice
from app.platform_api.models import (
    DeviceCapability,
    DeviceCapabilityKind,
    DeviceParameters,
    DeviceType,
    EnumOption,
    HttpDeviceInfo,
)
from app.web.server import (
    STATE_MANAGER_KEY,
    _build_app,
    device_to_json,
    parse_color_hex,
)


def _make_device(
    sku: str = "H6072",
    device_id: str = "AA:BB:CC:DD:EE:FF:00:11",
    name: str = "Floor Lamp 1",
) -> Device:
    """Create a test device with HTTP info."""
    device = Device(sku, device_id)
    device.set_http_device_info(
        HttpDeviceInfo(
            sku=sku,
            device=device_id,
            device_name=name,
            device_type=DeviceType.LIGHT,
            capabilities=[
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
            ],
        )
    )
    return device


# ------------------------------------------------------------------
# device_to_json serialization
# ------------------------------------------------------------------


class TestDeviceToJson:
    def test_basic_shape(self) -> None:
        device = _make_device()
        data = device_to_json(device)
        assert data["sku"] == "H6072"
        assert data["id"] == "AA:BB:CC:DD:EE:FF:00:11"
        assert data["name"] == "Floor Lamp 1"
        assert data["ip"] is None
        assert data["has_lan"] is False
        assert data["state"] is None

    def test_with_lan_device(self) -> None:
        device = _make_device()
        device.set_lan_device(
            LanDevice(ip="10.10.7.54", device="AA:BB:CC:DD:EE:FF:00:11", sku="H6072")
        )
        data = device_to_json(device)
        assert data["ip"] == "10.10.7.54"
        assert data["has_lan"] is True

    def test_state_shape(self, monkeypatch: pytest.MonkeyPatch) -> None:
        device = _make_device()
        # Manually inject a mock state
        ts = datetime(2026, 3, 27, 5, 0, 0, tzinfo=UTC)

        def mock_state() -> DeviceState:
            return DeviceState(
                on=True,
                brightness=80,
                color=DeviceColor(r=255, g=128, b=0),
                kelvin=0,
                source="LAN",
                updated=ts,
            )

        monkeypatch.setattr(device, "device_state", mock_state)
        data = device_to_json(device)
        state = data["state"]
        assert state["on"] is True
        assert state["brightness"] == 80
        assert state["color"] == {"r": 255, "g": 128, "b": 0}
        assert state["kelvin"] == 0
        assert state["source"] == "LAN"
        assert "2026-03-27" in state["updated"]

    def test_no_state_returns_none(self) -> None:
        device = _make_device()
        data = device_to_json(device)
        assert data["state"] is None


# ------------------------------------------------------------------
# Color hex parsing
# ------------------------------------------------------------------


class TestParseColorHex:
    def test_valid_hex(self) -> None:
        assert parse_color_hex("FF8000") == (255, 128, 0)

    def test_with_hash(self) -> None:
        assert parse_color_hex("#00FF00") == (0, 255, 0)

    def test_lowercase(self) -> None:
        assert parse_color_hex("ab12cd") == (171, 18, 205)

    def test_black(self) -> None:
        assert parse_color_hex("000000") == (0, 0, 0)

    def test_white(self) -> None:
        assert parse_color_hex("FFFFFF") == (255, 255, 255)

    def test_invalid_length(self) -> None:
        with pytest.raises(ValueError, match="6 hex digits"):
            parse_color_hex("FFF")

    def test_invalid_chars(self) -> None:
        with pytest.raises(ValueError, match="non-hex"):
            parse_color_hex("GGHHII")

    def test_empty(self) -> None:
        with pytest.raises(ValueError, match="6 hex digits"):
            parse_color_hex("")


# ------------------------------------------------------------------
# Device list sorting
# ------------------------------------------------------------------


class TestDeviceSorting:
    def test_sorted_by_name(self) -> None:
        devices = [
            _make_device(name="Zzz Lamp", device_id="DD:00:00:00:00:00:00:01"),
            _make_device(name="Alpha Light", device_id="DD:00:00:00:00:00:00:02"),
            _make_device(name="Middle Bulb", device_id="DD:00:00:00:00:00:00:03"),
        ]
        sorted_devices = sorted(devices, key=lambda d: d.name().lower())
        names = [d.name() for d in sorted_devices]
        assert names == ["Alpha Light", "Middle Bulb", "Zzz Lamp"]


# ------------------------------------------------------------------
# aiohttp route tests
# ------------------------------------------------------------------


def _make_test_app(assets_path: Path) -> web.Application:
    """Build a test aiohttp app with mock state manager and router."""
    sm = MagicMock()
    sm.all_devices.return_value = [
        _make_device(name="Lamp A", device_id="DD:00:00:00:00:00:00:01"),
        _make_device(name="Lamp B", device_id="DD:00:00:00:00:00:00:02"),
    ]
    sm.resolve_device.return_value = _make_device()
    sm.device_power_on = AsyncMock()
    sm.poll_device = AsyncMock()

    router = MagicMock()
    router.notify_device_state = AsyncMock()

    # An empty per-test assets dir (no static files needed for API tests)
    return _build_app(sm, router, assets_path)


@pytest.fixture
def app(tmp_path: Path) -> web.Application:
    return _make_test_app(tmp_path)


class TestWebRoutes:
    async def test_root_redirects(
        self, aiohttp_client: AiohttpClient, app: web.Application
    ) -> None:
        client = await aiohttp_client(app)
        resp = await client.get("/", allow_redirects=False)
        assert resp.status == 302
        assert resp.headers["Location"] == "/index.html"

    async def test_devices_endpoint(
        self, aiohttp_client: AiohttpClient, app: web.Application
    ) -> None:
        client = await aiohttp_client(app)
        resp = await client.get("/api/devices")
        assert resp.status == 200
        data = await resp.json()
        assert len(data) == 2
        # Sorted by name
        assert data[0]["name"] == "Lamp A"
        assert data[1]["name"] == "Lamp B"

    async def test_power_on(
        self, aiohttp_client: AiohttpClient, app: web.Application
    ) -> None:
        client = await aiohttp_client(app)
        resp = await client.get("/api/device/AA:BB:CC:DD:EE:FF:00:11/power/on")
        assert resp.status == 200
        sm = app[STATE_MANAGER_KEY]
        sm.device_power_on.assert_called_once()
        assert sm.device_power_on.call_args[0][1] is True

    async def test_power_off(
        self, aiohttp_client: AiohttpClient, app: web.Application
    ) -> None:
        client = await aiohttp_client(app)
        resp = await client.get("/api/device/AA:BB:CC:DD:EE:FF:00:11/power/off")
        assert resp.status == 200
        sm = app[STATE_MANAGER_KEY]
        sm.device_power_on.assert_called_once()
        assert sm.device_power_on.call_args[0][1] is False

    async def test_power_invalid_action(
        self, aiohttp_client: AiohttpClient, app: web.Application
    ) -> None:
        client = await aiohttp_client(app)
        resp = await client.get("/api/device/AA:BB:CC:DD:EE:FF:00:11/power/toggle")
        assert resp.status == 400

    async def test_device_not_found(
        self, aiohttp_client: AiohttpClient, tmp_path: Path
    ) -> None:
        app = _make_test_app(tmp_path)
        app[STATE_MANAGER_KEY].resolve_device.return_value = None
        client = await aiohttp_client(app)
        resp = await client.get("/api/device/NONEXISTENT/power/on")
        assert resp.status == 404
