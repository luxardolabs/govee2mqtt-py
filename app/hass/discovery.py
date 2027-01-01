"""Home Assistant MQTT discovery config builders."""

from __future__ import annotations

import math
from typing import Any

from app import __version__

# The bridge's own state: its last will sets this to "offline".
AVAILABILITY_TOPIC = "gv2mqtt/availability"


def device_availability_topic(topic_id: str) -> str:
    """Where the bridge says whether one device can be reached."""
    return f"{AVAILABILITY_TOPIC}/{topic_id}"


def device_availability(topic_id: str) -> dict[str, Any]:
    """Discovery fields of an entity that is available while the bridge and its device are."""
    return {
        "availability": [
            {"topic": AVAILABILITY_TOPIC, "payload_available": "online"},
            {
                "topic": device_availability_topic(topic_id),
                "payload_available": "online",
            },
        ],
        "availability_mode": "all",
    }


def device_info(name: str, model: str, identifiers: list[str]) -> dict[str, Any]:
    """Build the HA device registry block."""
    return {
        "name": name,
        "manufacturer": "Govee",
        "model": model,
        "identifiers": identifiers,
        "via_device": "gv2mqtt",
    }


def origin_info() -> dict[str, Any]:
    return {
        "name": "govee2mqtt-py",
        "sw_version": __version__,
    }


def kelvin_to_mired(kelvin: int) -> int:
    """Convert Kelvin to Mired. Returns 0 for 0 input."""
    if kelvin == 0:
        return 0
    return 1_000_000 // kelvin


def mired_to_kelvin(mired: int) -> int:
    """Convert Mired to Kelvin. Returns 0 for 0 input."""
    if mired == 0:
        return 0
    return 1_000_000 // mired


def finite_int(value: object) -> int | None:
    """*value* as an int when it is a finite number (not a bool), else None.

    Cloud state values are JSON numbers, which may be Infinity, NaN or strings.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return int(value)
