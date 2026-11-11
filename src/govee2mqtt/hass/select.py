"""Select entity: HA discovery configs for scene and work mode selection."""

from __future__ import annotations

from typing import Any

from govee2mqtt.device.device import Device
from govee2mqtt.hass.discovery import device_info, origin_info
from govee2mqtt.hass.light import AVAILABILITY_TOPIC


def build_scene_select_config(
    device: Device,
    scenes: list[str],
) -> dict[str, Any]:
    """Build HA MQTT discovery config for a scene select entity.

    Only created for non-Light devices that have scenes.
    """
    topic_id = device.topic_safe_id()

    # Filter out empty strings from options
    options = [s for s in scenes if s]

    return {
        "unique_id": f"gv2mqtt-{topic_id}-mode-scene",
        "name": "Scene",
        "command_topic": f"gv2mqtt/{topic_id}/set-mode-scene",
        "state_topic": f"gv2mqtt/{topic_id}/notify-mode-scene",
        "availability_topic": AVAILABILITY_TOPIC,
        "payload_available": "online",
        "options": options,
        "device": device_info(
            name=device.name(),
            model=device.sku,
            identifiers=[f"gv2mqtt-{topic_id}"],
        ),
        "origin": origin_info(),
    }


def build_work_mode_select_config(
    device: Device,
    mode_names: list[str],
) -> dict[str, Any]:
    """Build HA MQTT discovery config for a work mode select entity.

    Lets the user switch between work modes (e.g. Manual/Auto/Custom).
    """
    topic_id = device.topic_safe_id()

    return {
        "unique_id": f"gv2mqtt-{topic_id}-workMode",
        "name": "Mode",
        "command_topic": f"gv2mqtt/{topic_id}/set-work-mode",
        "state_topic": f"gv2mqtt/{topic_id}/notify-work-mode",
        "availability_topic": AVAILABILITY_TOPIC,
        "payload_available": "online",
        "options": mode_names,
        "device": device_info(
            name=device.name(),
            model=device.sku,
            identifiers=[f"gv2mqtt-{topic_id}"],
        ),
        "origin": origin_info(),
    }


def build_work_mode_select_state(device: Device) -> str:
    """Return the current work mode name, or empty string if unknown."""
    if not device.http_device_state:
        return ""

    cap_state = device.http_device_state.capability_by_instance("workMode")
    if not cap_state or not isinstance(cap_state.state, dict):
        return ""

    state_val = cap_state.state.get("value")
    if not isinstance(state_val, dict):
        return ""

    wm_val = state_val.get("workMode")
    if wm_val is None or not device.http_device_info:
        return ""

    # Look up mode name by value
    from govee2mqtt.hass.work_mode import ParsedWorkMode

    wm_cap = device.http_device_info.capability_by_instance("workMode")
    if not wm_cap:
        return ""

    parsed = ParsedWorkMode.from_capability(wm_cap)
    mode = parsed.mode_for_value(int(wm_val))
    return mode.name if mode else ""
