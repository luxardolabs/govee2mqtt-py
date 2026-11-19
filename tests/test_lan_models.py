"""Test LAN API protocol models and message builders."""

import json

import pytest

from app.core.color import DeviceColor
from app.lan_api.models import (
    LanDevice,
    LanDeviceStatus,
    build_brightness_command,
    build_color_rgb_command,
    build_color_temperature_command,
    build_scan_message,
    build_status_request,
    build_turn_command,
    parse_lan_message,
)


class TestLanDevice:
    def test_from_scan_response_full(self) -> None:
        data = {
            "ip": "10.10.7.54",
            "device": "AA:BB:CC:DD:EE:FF:00:11",
            "sku": "H6072",
            "bleVersionHard": "3.01.01",
            "bleVersionSoft": "1.03.11",
            "wifiVersionHard": "1.00.10",
            "wifiVersionSoft": "1.02.03",
        }
        dev = LanDevice.from_scan_response(data, "10.10.7.54")
        assert dev is not None
        assert dev.ip == "10.10.7.54"
        assert dev.device == "AA:BB:CC:DD:EE:FF:00:11"
        assert dev.sku == "H6072"
        assert dev.ble_version_hard == "3.01.01"

    def test_from_scan_response_missing_ip(self) -> None:
        """Devices that omit 'ip' should use sender's IP."""
        data = {
            "device": "AA:BB:CC:DD:EE:FF:00:22",
            "sku": "H6841",
        }
        dev = LanDevice.from_scan_response(data, "10.10.30.196")
        assert dev is not None
        assert dev.ip == "10.10.30.196"
        assert dev.device == "AA:BB:CC:DD:EE:FF:00:22"
        assert dev.sku == "H6841"

    def test_from_scan_response_ip_field_is_not_trusted(self) -> None:
        """The device is addressed at the reply's source, whatever its ip field says."""
        data = {"ip": "192.0.2.1", "device": "AA:BB:CC:DD:EE:FF:00:33", "sku": "H6000"}
        dev = LanDevice.from_scan_response(data, "192.168.1.100")
        assert dev is not None
        assert dev.ip == "192.168.1.100"

    def test_from_scan_response_missing_fields(self) -> None:
        """Minimal response — only required fields."""
        data = {"device": "AA:BB:CC:DD:EE:FF:00:44", "sku": "H7000"}
        dev = LanDevice.from_scan_response(data, "10.0.0.1")
        assert dev is not None
        assert dev.ble_version_hard == ""
        assert dev.wifi_version_soft == ""

    def test_from_scan_response_accepts_six_byte_mac(self) -> None:
        dev = LanDevice.from_scan_response(
            {"device": "aa:bb:cc:dd:ee:ff", "sku": "H6159"}, "10.0.0.2"
        )
        assert dev is not None

    @pytest.mark.parametrize(
        "data",
        [
            {"device": "AABBCCDDEEFF0011", "sku": "H6072"},  # a topic id, not a MAC
            {"device": "D1", "sku": "H6000"},
            {"device": ["AA:BB:CC:DD:EE:FF:00:11"], "sku": "H6072"},
            {"device": "AA:BB:CC:DD:EE:FF:00:11", "sku": ["x"]},
            {"device": "AA:BB:CC:DD:EE:FF:00:11", "sku": "<img src=x>"},
            {"device": "AA:BB:CC:DD:EE:FF:00:11"},
            {"sku": "H6072"},
        ],
    )
    def test_from_scan_response_rejects_a_reply_that_is_not_a_govee_device(
        self, data: dict[str, object]
    ) -> None:
        assert LanDevice.from_scan_response(data, "10.0.0.1") is None

    @pytest.mark.parametrize(
        "sender", ["255.255.255.255", "239.255.255.250", "0.0.0.0", "not-an-ip"]
    )
    def test_from_scan_response_rejects_a_non_unicast_sender(self, sender: str) -> None:
        data = {"device": "AA:BB:CC:DD:EE:FF:00:11", "sku": "H6072"}
        assert LanDevice.from_scan_response(data, sender) is None


class TestLanDeviceStatus:
    def test_from_status_int_on(self) -> None:
        data = {
            "onOff": 1,
            "brightness": 75,
            "color": {"r": 255, "g": 128, "b": 0},
            "colorTemInKelvin": 0,
        }
        status = LanDeviceStatus.from_status_response(data)
        assert status.on is True
        assert status.brightness == 75
        assert status.color == DeviceColor(r=255, g=128, b=0)
        assert status.color_temperature_kelvin == 0

    def test_from_status_int_off(self) -> None:
        data = {
            "onOff": 0,
            "brightness": 50,
            "color": {"r": 0, "g": 0, "b": 0},
            "colorTemInKelvin": 4000,
        }
        status = LanDeviceStatus.from_status_response(data)
        assert status.on is False
        assert status.color_temperature_kelvin == 4000

    def test_from_status_bool_on(self) -> None:
        """Some firmware sends onOff as true/false bool."""
        data = {
            "onOff": True,
            "brightness": 100,
            "color": {"r": 0, "g": 255, "b": 0},
            "colorTemInKelvin": 0,
        }
        status = LanDeviceStatus.from_status_response(data)
        assert status.on is True

    def test_from_status_bool_off(self) -> None:
        data = {"onOff": False, "brightness": 0, "color": {}, "colorTemInKelvin": 0}
        status = LanDeviceStatus.from_status_response(data)
        assert status.on is False

    def test_from_status_missing_color(self) -> None:
        """Missing color dict should default to 0,0,0."""
        data = {"onOff": 1, "brightness": 50}
        status = LanDeviceStatus.from_status_response(data)
        assert status.color == DeviceColor(r=0, g=0, b=0)
        assert status.color_temperature_kelvin == 0

    def test_from_status_clamps_to_protocol_ranges(self) -> None:
        data = {
            "onOff": 7,
            "brightness": 100000,
            "color": {"r": -5, "g": 256, "b": 12.9},
            "colorTemInKelvin": 99999999,
        }
        status = LanDeviceStatus.from_status_response(data)
        assert status.on is True
        assert status.brightness == 100
        assert status.color == DeviceColor(r=0, g=255, b=12)
        assert status.color_temperature_kelvin == 10000

    @pytest.mark.parametrize(
        "data",
        [
            {"color": {"r": '"><img src=x onerror=alert(1)>'}},
            {"color": 5},
            {"brightness": "x"},
            {"brightness": float("inf")},
            {"colorTemInKelvin": None},
        ],
    )
    def test_from_status_rejects_non_numeric_fields(
        self, data: dict[str, object]
    ) -> None:
        with pytest.raises(ValueError):
            LanDeviceStatus.from_status_response(data)


class TestMessageBuilders:
    def test_scan_message(self) -> None:
        msg = json.loads(build_scan_message())
        assert msg["msg"]["cmd"] == "scan"
        assert msg["msg"]["data"]["account_topic"] == "reserve"

    def test_status_request(self) -> None:
        msg = json.loads(build_status_request())
        assert msg["msg"]["cmd"] == "devStatus"
        assert msg["msg"]["data"] == {}

    def test_turn_on(self) -> None:
        msg = json.loads(build_turn_command(True))
        assert msg["msg"]["cmd"] == "turn"
        assert msg["msg"]["data"]["value"] == 1

    def test_turn_off(self) -> None:
        msg = json.loads(build_turn_command(False))
        assert msg["msg"]["data"]["value"] == 0

    def test_brightness(self) -> None:
        msg = json.loads(build_brightness_command(75))
        assert msg["msg"]["cmd"] == "brightness"
        assert msg["msg"]["data"]["value"] == 75

    def test_brightness_clamp_high(self) -> None:
        msg = json.loads(build_brightness_command(150))
        assert msg["msg"]["data"]["value"] == 100

    def test_brightness_clamp_low(self) -> None:
        msg = json.loads(build_brightness_command(-5))
        assert msg["msg"]["data"]["value"] == 0

    def test_color_rgb(self) -> None:
        msg = json.loads(build_color_rgb_command(255, 128, 0))
        data = msg["msg"]["data"]
        assert data["color"] == {"r": 255, "g": 128, "b": 0}
        assert data["colorTemInKelvin"] == 0

    def test_color_temperature(self) -> None:
        msg = json.loads(build_color_temperature_command(4000))
        data = msg["msg"]["data"]
        assert data["color"] == {"r": 0, "g": 0, "b": 0}
        assert data["colorTemInKelvin"] == 4000


class TestParseLanMessage:
    def test_parse_scan_response(self) -> None:
        raw = json.dumps(
            {
                "msg": {
                    "cmd": "scan",
                    "data": {
                        "ip": "10.10.7.54",
                        "device": "AA:BB:CC:DD:EE:FF:00:11",
                        "sku": "H6072",
                    },
                }
            }
        ).encode()
        result = parse_lan_message(raw)
        assert result is not None
        cmd, data = result
        assert cmd == "scan"
        assert data["sku"] == "H6072"

    def test_parse_status_response(self) -> None:
        raw = json.dumps(
            {
                "msg": {
                    "cmd": "devStatus",
                    "data": {
                        "onOff": 1,
                        "brightness": 50,
                        "color": {"r": 0, "g": 0, "b": 0},
                        "colorTemInKelvin": 4000,
                    },
                }
            }
        ).encode()
        result = parse_lan_message(raw)
        assert result is not None
        cmd, data = result
        assert cmd == "devStatus"
        assert data["brightness"] == 50

    def test_parse_invalid_json(self) -> None:
        assert parse_lan_message(b"not json") is None

    def test_parse_no_cmd(self) -> None:
        raw = json.dumps({"msg": {"data": {}}}).encode()
        assert parse_lan_message(raw) is None

    def test_parse_no_msg(self) -> None:
        raw = json.dumps({"other": "thing"}).encode()
        assert parse_lan_message(raw) is None
