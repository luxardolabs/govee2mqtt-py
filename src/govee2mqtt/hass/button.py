"""Button entity: HA discovery configs."""

from __future__ import annotations

from typing import Any

from govee2mqtt.device.device import Device
from govee2mqtt.hass.discovery import device_info, origin_info
from govee2mqtt.hass.light import AVAILABILITY_TOPIC


def build_request_data_button_config(device: Device) -> dict[str, Any]:
    """Build HA MQTT discovery config for the 'Request Platform API State' button."""
    topic_id = device.topic_safe_id()

    return {
        "unique_id": f"gv2mqtt-{topic_id}-request-platform-data",
        "name": "Request Platform API State",
        "command_topic": f"gv2mqtt/{topic_id}/request-platform-data",
        "availability_topic": AVAILABILITY_TOPIC,
        "payload_available": "online",
        "entity_category": "diagnostic",
        "device": device_info(
            name=device.name(),
            model=device.sku,
            identifiers=[f"gv2mqtt-{topic_id}"],
        ),
        "origin": origin_info(),
    }


def _topic_safe_string(s: str) -> str:
    """Make a string safe for use in MQTT topics."""
    return s.replace(" ", "_").replace("/", "_").replace("+", "_").replace("#", "_")


def build_work_mode_preset_button_config(
    device: Device,
    label: str,
    mode_name: str,
    mode_num: int,
    value: int,
) -> dict[str, Any]:
    """Build HA MQTT discovery config for a work mode preset button.

    Preset buttons activate a specific work mode with a fixed value.
    The command topic reuses the number command topic so the same handler
    processes both slider changes and preset activations.

    Args:
        device: The device.
        label: Display label (e.g. "Activate Mode: Auto").
        mode_name: Work mode name (e.g. "Auto").
        mode_num: Numeric work_mode value (e.g. 3).
        value: The preset value to send when pressed.
    """
    topic_id = device.topic_safe_id()
    safe_mode = _topic_safe_string(mode_name)

    return {
        "unique_id": f"gv2mqtt-{topic_id}-preset-{safe_mode}-{mode_num}-{value}",
        "name": label,
        "command_topic": f"gv2mqtt/number/{topic_id}/command/{safe_mode}/{mode_num}",
        "payload_press": str(value),
        "availability_topic": AVAILABILITY_TOPIC,
        "payload_available": "online",
        "device": device_info(
            name=device.name(),
            model=device.sku,
            identifiers=[f"gv2mqtt-{topic_id}"],
        ),
        "origin": origin_info(),
    }
