"""Tests for IoT API models and state merge logic."""

from __future__ import annotations

import json

from app.device.device import Device
from app.device.state import DeviceColor
from app.iot_api.models import (
    IotDeviceStatus,
    IotStatePacket,
    merge_iot_state,
    parse_iot_packet,
)


class TestParseIotPacket:
    def test_sku_device_at_top_level(self) -> None:
        payload = json.dumps(
            {
                "sku": "H6072",
                "device": "AA:BB:CC:DD:EE:FF:00:11",
                "state": {
                    "onOff": 1,
                    "brightness": 80,
                    "color": {"r": 255, "g": 128, "b": 0},
                    "colorTemInKelvin": 4000,
                },
            }
        )
        pkt = parse_iot_packet(payload)
        assert pkt is not None
        assert pkt.sku == "H6072"
        assert pkt.device == "AA:BB:CC:DD:EE:FF:00:11"
        assert pkt.on_off == 1
        assert pkt.brightness == 80
        assert pkt.color == DeviceColor(r=255, g=128, b=0)
        assert pkt.color_tem_in_kelvin == 4000

    def test_sku_device_in_state(self) -> None:
        payload = json.dumps(
            {
                "state": {
                    "sku": "H6008",
                    "device": "12:34:56:78:90:AB",
                    "onOff": 0,
                },
            }
        )
        pkt = parse_iot_packet(payload)
        assert pkt is not None
        assert pkt.sku == "H6008"
        assert pkt.device == "12:34:56:78:90:AB"
        assert pkt.on_off == 0

    def test_partial_state(self) -> None:
        payload = json.dumps(
            {
                "sku": "H6072",
                "device": "XX",
                "state": {
                    "brightness": 50,
                },
            }
        )
        pkt = parse_iot_packet(payload)
        assert pkt is not None
        assert pkt.brightness == 50
        assert pkt.on_off is None
        assert pkt.color is None
        assert pkt.color_tem_in_kelvin is None

    def test_invalid_json(self) -> None:
        assert parse_iot_packet("not-json") is None

    def test_no_sku_or_device(self) -> None:
        payload = json.dumps({"state": {"onOff": 1}})
        assert parse_iot_packet(payload) is None

    def test_empty_state(self) -> None:
        payload = json.dumps(
            {
                "sku": "H6072",
                "device": "XX",
                "state": {},
            }
        )
        pkt = parse_iot_packet(payload)
        assert pkt is not None
        assert pkt.on_off is None
        assert pkt.brightness is None


class TestMergeIotState:
    def test_from_no_existing_state(self) -> None:
        pkt = IotStatePacket(
            sku="H6072",
            device="XX",
            on_off=1,
            brightness=100,
            color=DeviceColor(r=255, g=0, b=0),
            color_tem_in_kelvin=0,
        )
        result = merge_iot_state(None, pkt)
        assert result.on is True
        assert result.brightness == 100
        assert result.color == DeviceColor(r=255, g=0, b=0)

    def test_brightness_sets_on_true(self) -> None:
        """Brightness != 0 should set on=True."""
        pkt = IotStatePacket(
            sku="H6072",
            device="XX",
            brightness=50,
        )
        result = merge_iot_state(None, pkt)
        assert result.on is True
        assert result.brightness == 50

    def test_brightness_zero_does_not_set_on(self) -> None:
        """Brightness == 0 should NOT set on=True."""
        existing = IotDeviceStatus(on=False)
        pkt = IotStatePacket(
            sku="H6072",
            device="XX",
            brightness=0,
        )
        result = merge_iot_state(existing, pkt)
        assert result.on is False
        assert result.brightness == 0

    def test_color_sets_on_true(self) -> None:
        """Setting color should set on=True."""
        pkt = IotStatePacket(
            sku="H6072",
            device="XX",
            color=DeviceColor(r=0, g=255, b=0),
        )
        result = merge_iot_state(None, pkt)
        assert result.on is True
        assert result.color == DeviceColor(r=0, g=255, b=0)

    def test_color_temp_sets_on_true(self) -> None:
        """Setting color temp should set on=True."""
        pkt = IotStatePacket(
            sku="H6072",
            device="XX",
            color_tem_in_kelvin=4500,
        )
        result = merge_iot_state(None, pkt)
        assert result.on is True
        assert result.color_temperature_kelvin == 4500

    def test_onoff_zero_overrides_synthesized_on(self) -> None:
        """onOff=0 should override the on=True from brightness/color/colorTemp.

        This is the critical merge order test: onOff is applied LAST.
        """
        pkt = IotStatePacket(
            sku="H6072",
            device="XX",
            brightness=100,
            color=DeviceColor(r=255, g=0, b=0),
            color_tem_in_kelvin=4000,
            on_off=0,  # Should override the on=True set by brightness/color/colorTemp
        )
        result = merge_iot_state(None, pkt)
        assert result.on is False  # onOff=0 wins
        assert result.brightness == 100
        assert result.color == DeviceColor(r=255, g=0, b=0)
        assert result.color_temperature_kelvin == 4000

    def test_preserves_existing_fields_when_not_in_packet(self) -> None:
        """Fields not in the packet should be preserved from existing state."""
        existing = IotDeviceStatus(
            on=True,
            brightness=75,
            color=DeviceColor(r=100, g=200, b=50),
            color_temperature_kelvin=3000,
        )
        pkt = IotStatePacket(
            sku="H6072",
            device="XX",
            brightness=90,  # Only brightness changes
        )
        result = merge_iot_state(existing, pkt)
        assert result.on is True
        assert result.brightness == 90
        # These should be preserved from existing
        assert result.color == DeviceColor(r=100, g=200, b=50)
        assert result.color_temperature_kelvin == 3000

    def test_merge_does_not_mutate_existing(self) -> None:
        """Ensure existing state is not mutated."""
        existing = IotDeviceStatus(
            on=True,
            brightness=50,
            color=DeviceColor(r=10, g=20, b=30),
        )
        pkt = IotStatePacket(
            sku="H6072",
            device="XX",
            brightness=100,
            color=DeviceColor(r=255, g=0, b=0),
        )
        merge_iot_state(existing, pkt)
        # existing should be unchanged
        assert existing.brightness == 50
        assert existing.color == DeviceColor(r=10, g=20, b=30)


class TestDeviceIotState:
    def test_compute_iot_device_state(self) -> None:
        device = Device("H6072", "AA:BB:CC:DD:EE:FF:00:11")
        status = IotDeviceStatus(
            on=True,
            brightness=80,
            color=DeviceColor(r=128, g=64, b=32),
            color_temperature_kelvin=4000,
        )
        device.set_iot_device_status(status)

        state = device.compute_iot_device_state()
        assert state is not None
        assert state.on is True
        assert state.light_on is True
        assert state.online is True
        assert state.brightness == 80
        assert state.color == DeviceColor(r=128, g=64, b=32)
        assert state.kelvin == 4000
        assert state.source == "IOT"

    def test_iot_state_used_in_device_state(self) -> None:
        """IoT state should be a candidate in device_state()."""
        device = Device("H6072", "XX")
        status = IotDeviceStatus(on=True, brightness=50)
        device.set_iot_device_status(status)

        state = device.device_state()
        assert state is not None
        assert state.source == "IOT"
        assert state.on is True

    def test_no_iot_state(self) -> None:
        device = Device("H6072", "XX")
        assert device.compute_iot_device_state() is None
