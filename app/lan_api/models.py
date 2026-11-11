"""LAN API protocol models and message builders."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from app.device.state import DeviceColor

# Protocol constants
MULTICAST_GROUP = "239.255.255.250"
SCAN_PORT = 4001
LISTEN_PORT = 4002
CMD_PORT = 4003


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
    def from_scan_response(cls, data: dict[str, Any], sender_ip: str) -> LanDevice:
        """Parse a scan response ``data`` dict.

        Some devices omit the ``ip`` field — fall back to *sender_ip* (the
        source address of the UDP packet).
        """
        ip = data.get("ip") or sender_ip
        return cls(
            ip=ip,
            device=data.get("device", ""),
            sku=data.get("sku", ""),
            ble_version_hard=data.get("bleVersionHard", ""),
            ble_version_soft=data.get("bleVersionSoft", ""),
            wifi_version_hard=data.get("wifiVersionHard", ""),
            wifi_version_soft=data.get("wifiVersionSoft", ""),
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

        ``onOff`` can be int (0/1) or bool — handle both.
        """
        raw_on = data.get("onOff", 0)
        on = raw_on if isinstance(raw_on, bool) else int(raw_on) != 0

        color_data = data.get("color", {})
        color = DeviceColor(
            r=color_data.get("r", 0),
            g=color_data.get("g", 0),
            b=color_data.get("b", 0),
        )

        return cls(
            on=on,
            brightness=int(data.get("brightness", 0)),
            color=color,
            color_temperature_kelvin=int(data.get("colorTemInKelvin", 0)),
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
    except json.JSONDecodeError, UnicodeDecodeError:
        return None
    inner = msg.get("msg")
    if not isinstance(inner, dict):
        return None
    cmd = inner.get("cmd")
    payload = inner.get("data", {})
    if not cmd:
        return None
    return (cmd, payload)
