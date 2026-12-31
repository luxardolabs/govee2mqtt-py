"""Switch entity: HA discovery config and state payload."""

from __future__ import annotations

import re
from typing import Any

from app.device.device import Device
from app.hass.discovery import device_info, finite_int, origin_info
from app.hass.light import AVAILABILITY_TOPIC


def camel_case_to_display(name: str) -> str:
    """Convert camelCase to display name: 'powerSwitch' -> 'Power Switch'."""
    # Insert space before uppercase letters that follow a lowercase letter
    spaced = re.sub(r"([a-z])([A-Z])", r"\1 \2", name)
    return spaced.title()


def build_switch_discovery_config(
    device: Device,
    instance: str,
) -> dict[str, Any]:
    """Build HA MQTT discovery config for a switch entity."""
    topic_id = device.topic_safe_id()

    return {
        "unique_id": f"gv2mqtt-{topic_id}-{instance}",
        "name": camel_case_to_display(instance),
        "command_topic": f"gv2mqtt/switch/{topic_id}/command/{instance}",
        "state_topic": f"gv2mqtt/switch/{topic_id}/state/{instance}",
        "availability_topic": AVAILABILITY_TOPIC,
        "payload_on": "ON",
        "payload_off": "OFF",
        "payload_available": "online",
        "device": device_info(
            name=device.name(),
            model=device.sku,
            identifiers=[f"gv2mqtt-{topic_id}"],
        ),
        "origin": origin_info(),
    }


def build_switch_state_payload(device: Device, instance: str) -> str | None:
    """'ON' or 'OFF' as the cloud last reported the toggle, or None until it has."""
    if device.http_device_state is None:
        return None
    cap = device.http_device_state.capability_by_instance(instance)
    value = cap.state.get("value") if cap and isinstance(cap.state, dict) else None
    if value is None or value == "":
        return None
    return "ON" if finite_int(value) else "OFF"
