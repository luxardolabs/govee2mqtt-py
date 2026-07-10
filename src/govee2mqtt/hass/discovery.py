"""Home Assistant MQTT discovery config builders."""

from __future__ import annotations

from typing import Any

from govee2mqtt import __version__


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
