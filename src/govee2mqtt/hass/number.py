"""Number entity: HA discovery config and state for work mode sliders."""

from __future__ import annotations

from typing import Any

from govee2mqtt.device.device import Device
from govee2mqtt.hass.discovery import device_info, origin_info
from govee2mqtt.hass.light import AVAILABILITY_TOPIC


def _topic_safe_string(s: str) -> str:
    """Make a string safe for use in MQTT topics."""
    return s.replace(" ", "_").replace("/", "_").replace("+", "_").replace("#", "_")


def build_number_discovery_config(
    device: Device,
    label: str,
    mode_name: str,
    work_mode_value: int,
    value_range: tuple[int, int],
) -> dict[str, Any]:
    """Build HA MQTT discovery config for a number entity (work mode slider).

    Args:
        device: The device this number belongs to.
        label: Display label (e.g. "Manual: Mist Level").
        mode_name: Raw mode name (e.g. "Manual").
        work_mode_value: Numeric work_mode value (e.g. 1).
        value_range: (min, max) inclusive range for the slider.
    """
    topic_id = device.topic_safe_id()
    safe_mode = _topic_safe_string(mode_name)

    return {
        "unique_id": f"gv2mqtt-{topic_id}-number-{safe_mode}",
        "name": label,
        "command_topic": f"gv2mqtt/number/{topic_id}/command/{safe_mode}/{work_mode_value}",
        "state_topic": f"gv2mqtt/number/{topic_id}/state/{safe_mode}",
        "availability_topic": AVAILABILITY_TOPIC,
        "payload_available": "online",
        "min": float(value_range[0]),
        "max": float(value_range[1]),
        "step": 1.0,
        "device": device_info(
            name=device.name(),
            model=device.sku,
            identifiers=[f"gv2mqtt-{topic_id}"],
        ),
        "origin": origin_info(),
    }


def build_number_state_payload(
    device: Device,
    mode_name: str,
    work_mode_value: int,
) -> str | None:
    """Return the current slider value if the device is in this work mode.

    Returns the modeValue as a string if the device's current workMode matches
    work_mode_value, or None if no match / no state.
    """
    if not device.http_device_state:
        return None

    cap_state = device.http_device_state.capability_by_instance("workMode")
    if not cap_state or not isinstance(cap_state.state, dict):
        return None

    state_val = cap_state.state.get("value")
    if not isinstance(state_val, dict):
        return None

    current_wm = state_val.get("workMode")
    if current_wm is None:
        return None

    if int(current_wm) != work_mode_value:
        return None

    mode_val = state_val.get("modeValue")
    if mode_val is not None:
        return str(int(mode_val))

    return None
