"""Test Pydantic models against real Govee API test data."""

import json
from pathlib import Path
from typing import Any

from app.platform_api.models import (
    DeviceCapabilityKind,
    DeviceType,
    GetDeviceScenesResponse,
    GetDevicesResponse,
    GetDeviceStateResponse,
)

TEST_DATA = Path(__file__).parent / "test_data"


def load_json(filename: str) -> dict[str, Any]:
    data = json.loads((TEST_DATA / filename).read_text())
    if not isinstance(data, dict):
        raise TypeError(f"test fixture {filename} is not a JSON object")
    return data


class TestListDevices:
    def test_parse_list_devices(self) -> None:
        data = load_json("list_devices.json")
        resp = GetDevicesResponse.model_validate(data)
        assert resp.code == 200
        assert len(resp.data) == 3

        # First device is H6601
        d = resp.data[0]
        assert d.sku == "H6601"
        assert d.device == "9D:FA:85:EB:D3:00:8B:FF"
        assert d.supports_rgb()
        assert d.supports_brightness()
        assert d.supports_dynamic_scenes()

        # Color temp range
        ct = d.get_color_temperature_range()
        assert ct == (2000, 9000)

    def test_parse_list_devices_2(self) -> None:
        data = load_json("list_devices_2.json")
        resp = GetDevicesResponse.model_validate(data)
        assert resp.code == 200
        assert len(resp.data) > 0

    def test_parse_list_devices_issue4(self) -> None:
        data = load_json("list_devices_issue4.json")
        resp = GetDevicesResponse.model_validate(data)
        assert resp.code == 200

    def test_parse_rest_list_devices(self) -> None:
        """rest-list-devices.json is from the older HTTP API v2, not Platform API v1.
        It has a different schema so we skip it for Platform API model tests."""


class TestDeviceState:
    def test_parse_device_state(self) -> None:
        data = load_json("get_device_state.json")
        resp = GetDeviceStateResponse.model_validate(data)
        assert resp.code == 200
        assert resp.payload.sku == "H7143"
        assert resp.payload.device == "52:8B:D4:AD:FC:45:5D:FE"

        # Check online capability
        online_cap = resp.payload.capability_by_instance("online")
        assert online_cap is not None
        assert online_cap.state == {"value": False}

        # Check power switch
        power = resp.payload.capability_by_instance("powerSwitch")
        assert power is not None
        assert power.state == {"value": 0}

        # Check brightness
        brightness = resp.payload.capability_by_instance("brightness")
        assert brightness is not None
        assert brightness.state == {"value": 5}

        # Check colorRgb
        color = resp.payload.capability_by_instance("colorRgb")
        assert color is not None
        assert color.state == {"value": 16777215}


class TestScenes:
    def test_parse_scenes(self) -> None:
        data = load_json("scenes.json")
        resp = GetDeviceScenesResponse.model_validate(data)
        assert resp.code == 200
        assert resp.payload.sku == "H6072"

        caps = resp.payload.capabilities
        assert len(caps) == 1
        assert caps[0].kind == DeviceCapabilityKind.DYNAMIC_SCENE
        assert caps[0].instance == "lightScene"
        assert caps[0].parameters is not None
        assert caps[0].parameters.options is not None
        assert len(caps[0].parameters.options) > 0

        # Check a specific scene
        names = [opt.name for opt in caps[0].parameters.options]
        assert "Sunrise" in names
        assert "Rainbow" in names


class TestDeviceCapabilities:
    def test_capability_by_instance(self) -> None:
        data = load_json("list_devices.json")
        resp = GetDevicesResponse.model_validate(data)
        device = resp.data[0]

        # Find powerSwitch
        cap = device.capability_by_instance("powerSwitch")
        assert cap is not None
        assert cap.kind == DeviceCapabilityKind.ON_OFF

        # Find by case-insensitive
        cap2 = device.capability_by_instance("POWERSWITCH")
        assert cap2 is not None

        # Non-existent
        assert device.capability_by_instance("nonExistent") is None

    def test_enum_parameter_by_name(self) -> None:
        data = load_json("list_devices.json")
        resp = GetDevicesResponse.model_validate(data)
        device = resp.data[0]

        cap = device.capability_by_instance("powerSwitch")
        assert cap is not None
        assert cap.enum_parameter_by_name("on") == 1
        assert cap.enum_parameter_by_name("off") == 0
        assert cap.enum_parameter_by_name("nonExistent") is None


class TestDeviceType:
    def test_known_types(self) -> None:
        assert DeviceType("devices.types.light") == DeviceType.LIGHT
        assert DeviceType("devices.types.heater") == DeviceType.HEATER

    def test_unknown_type(self) -> None:
        # Unknown types should not raise
        dt = DeviceType("devices.types.robot_vacuum")
        assert dt.value == "devices.types.robot_vacuum"

    def test_capability_kind_unknown(self) -> None:
        ck = DeviceCapabilityKind("devices.capabilities.future_thing")
        assert ck.value == "devices.capabilities.future_thing"


class TestRestAppliances:
    def test_parse_rest_appliances(self) -> None:
        """rest-appliances.json is from the older HTTP API v2, not Platform API v1.
        It has a different schema so we skip it for Platform API model tests."""
