"""LAN API protocol models and message builders."""

from __future__ import annotations

import ipaddress
import json
import math
import re
from dataclasses import dataclass
from typing import Any

from app.core.color import DeviceColor

# Protocol constants
MULTICAST_GROUP = "239.255.255.250"
SCAN_PORT = 4001
LISTEN_PORT = 4002
CMD_PORT = 4003

# A Govee device id is its MAC, 6 or 8 colon-separated hex bytes. A reply whose id
# is any other shape is not a Govee device. Both are for fullmatch: `$` would let a trailing
# newline through.
_DEVICE_ID_RE = re.compile(r"[0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5,7}")
_SKU_RE = re.compile(r"[A-Za-z0-9_-]{1,32}")
_VERSION_MAX = 32


def _str_field(data: dict[str, Any], key: str) -> str:
    value = data.get(key, "")
    return value[:_VERSION_MAX] if isinstance(value, str) else ""


def _int_field(data: dict[str, Any], key: str, low: int, high: int) -> int:
    """Read a numeric field as an int clamped to [low, high].

    Raises ValueError for a value that is not a finite number.
    """
    value = data.get(key, 0)
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return max(low, min(high, value))
    if isinstance(value, float) and math.isfinite(value):
        return max(low, min(high, int(value)))
    raise ValueError(f"{key} is not a number")


def _unicast_ipv4(ip: str) -> bool:
    try:
        addr = ipaddress.IPv4Address(ip)
    except ValueError:
        return False
    return not (
        addr.is_multicast
        or addr.is_unspecified
        or addr == ipaddress.IPv4Address("255.255.255.255")
    )


@dataclass
class LanDevice:
    """A device discovered via LAN multicast scan."""

    ip: str
    device: str  # device ID (e.g. "AA:BB:CC:DD:EE:FF:00:11")
    sku: str
    ble_version_hard: str = ""
    ble_version_soft: str = ""
    wifi_version_hard: str = ""
    wifi_version_soft: str = ""

    @classmethod
    def from_scan_response(
        cls, data: dict[str, Any], sender_ip: str
    ) -> LanDevice | None:
        """Parse a scan response ``data`` dict, or None when it is not a Govee device.

        The device is addressed at *sender_ip*, the UDP source of the reply: the
        reply's own ``ip`` field is not trusted, so a reply cannot point the
        bridge's commands at another host. The id must be a MAC and the SKU a short
        model code, since both flow into the registry, MQTT topics and the web UI.
        """
        device = data.get("device")
        sku = data.get("sku")
        if not isinstance(device, str) or not _DEVICE_ID_RE.fullmatch(device):
            return None
        if not isinstance(sku, str) or not _SKU_RE.fullmatch(sku):
            return None
        if not _unicast_ipv4(sender_ip):
            return None
        return cls(
            ip=sender_ip,
            device=device.upper(),  # ids are compared as the account spells them
            sku=sku,
            ble_version_hard=_str_field(data, "bleVersionHard"),
            ble_version_soft=_str_field(data, "bleVersionSoft"),
            wifi_version_hard=_str_field(data, "wifiVersionHard"),
            wifi_version_soft=_str_field(data, "wifiVersionSoft"),
        )


@dataclass
class LanDeviceStatus:
    """Status response from a LAN device."""

    on: bool
    brightness: int  # 0-100
    color: DeviceColor
    color_temperature_kelvin: int

    @classmethod
    def from_status_response(cls, data: dict[str, Any]) -> LanDeviceStatus:
        """Parse a ``devStatus`` response ``data`` dict.

        ``onOff`` can be int (0/1) or bool. Every value is coerced to an int and
        clamped to the protocol's range (brightness 0-100, colour 0-255, kelvin
        0-10000). Raises ValueError for a field that is not a number.
        """
        on = _int_field(data, "onOff", 0, 1) != 0

        color_data = data.get("color", {})
        if not isinstance(color_data, dict):
            raise ValueError("color is not an object")
        color = DeviceColor(
            r=_int_field(color_data, "r", 0, 255),
            g=_int_field(color_data, "g", 0, 255),
            b=_int_field(color_data, "b", 0, 255),
        )

        return cls(
            on=on,
            brightness=_int_field(data, "brightness", 0, 100),
            color=color,
            color_temperature_kelvin=_int_field(data, "colorTemInKelvin", 0, 10000),
        )


# ---------------------------------------------------------------------------
# Message builders — each returns bytes ready to send over UDP
# ---------------------------------------------------------------------------


def _encode(msg: dict[str, Any]) -> bytes:
    return json.dumps(msg, separators=(",", ":")).encode("utf-8")


def build_scan_message() -> bytes:
    return _encode({"msg": {"cmd": "scan", "data": {"account_topic": "reserve"}}})


def build_status_request() -> bytes:
    return _encode({"msg": {"cmd": "devStatus", "data": {}}})


def build_turn_command(on: bool) -> bytes:
    return _encode({"msg": {"cmd": "turn", "data": {"value": 1 if on else 0}}})


def build_brightness_command(percent: int) -> bytes:
    percent = max(0, min(100, percent))
    return _encode({"msg": {"cmd": "brightness", "data": {"value": percent}}})


def build_color_rgb_command(r: int, g: int, b: int) -> bytes:
    return _encode(
        {
            "msg": {
                "cmd": "colorwc",
                "data": {
                    "color": {"r": r, "g": g, "b": b},
                    "colorTemInKelvin": 0,
                },
            }
        }
    )


def build_color_temperature_command(kelvin: int) -> bytes:
    return _encode(
        {
            "msg": {
                "cmd": "colorwc",
                "data": {
                    "color": {"r": 0, "g": 0, "b": 0},
                    "colorTemInKelvin": kelvin,
                },
            }
        }
    )


def parse_lan_message(data: bytes) -> tuple[str, dict[str, Any]] | None:
    """Parse a raw UDP datagram into ``(cmd, data_dict)`` or *None*."""
    try:
        msg = json.loads(data.decode("utf-8"))
    except ValueError, RecursionError:
        # ValueError covers JSONDecodeError, UnicodeDecodeError and integers past
        # the digit limit.
        return None
    if not isinstance(msg, dict):
        return None
    inner = msg.get("msg")
    if not isinstance(inner, dict):
        return None
    cmd = inner.get("cmd")
    payload = inner.get("data", {})
    if not isinstance(cmd, str) or not cmd or not isinstance(payload, dict):
        return None
    return (cmd, payload)
