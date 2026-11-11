"""Humidifier entity: HA discovery config and state payloads."""

from __future__ import annotations

from typing import Any

from govee2mqtt.device.device import Device
from govee2mqtt.hass.discovery import device_info, origin_info
from govee2mqtt.hass.light import AVAILABILITY_TOPIC
from govee2mqtt.platform_api.models import DeviceType


def build_humidifier_discovery_config(
    device: Device,
    modes: list[str],
    min_humidity: int | None = None,
    max_humidity: int | None = None,
) -> dict[str, Any]:
    """Build HA MQTT discovery config for a humidifier entity."""
    topic_id = device.topic_safe_id()

    device_class = "humidifier"
    if device.device_type() == DeviceType.DEHUMIDIFIER:
        device_class = "dehumidifier"

    config: dict[str, Any] = {
        "unique_id": f"gv2mqtt-{topic_id}-humidifier",
        "name": None,  # Use device name
        "command_topic": f"gv2mqtt/switch/{topic_id}/command/powerSwitch",
        "state_topic": f"gv2mqtt/humidifier/{topic_id}/state",
        "target_humidity_command_topic": f"gv2mqtt/humidifier/{topic_id}/set-target",
        "target_humidity_state_topic": f"gv2mqtt/humidifier/{topic_id}/notify-target",
        "mode_command_topic": f"gv2mqtt/humidifier/{topic_id}/set-mode",
        "mode_state_topic": f"gv2mqtt/humidifier/{topic_id}/notify-mode",
        "availability_topic": AVAILABILITY_TOPIC,
        "payload_available": "online",
        "payload_on": "ON",
        "payload_off": "OFF",
        "device_class": device_class,
        "optimistic": True,
        "device": device_info(
            name=device.name(),
            model=device.sku,
            identifiers=[f"gv2mqtt-{topic_id}"],
        ),
        "origin": origin_info(),
    }

    if modes:
        config["modes"] = modes

    if min_humidity is not None:
        config["min_humidity"] = min_humidity
    if max_humidity is not None:
        config["max_humidity"] = max_humidity

    return config


def build_humidifier_state_payload(device: Device) -> str:
    """Return 'ON' or 'OFF' based on powerSwitch state."""
    if device.http_device_state:
        cap_state = device.http_device_state.capability_by_instance("powerSwitch")
        if cap_state and isinstance(cap_state.state, dict):
            val = cap_state.state.get("value")
            if isinstance(val, (int, float)) and int(val) != 0:
                return "ON"
    return "OFF"


def build_humidifier_target_payload(device: Device, min_humidity: int = 0) -> str:
    """Return the target humidity percentage as a string."""
    if device.target_humidity_percent is not None:
        return str(device.target_humidity_percent)
    # If no target set yet, try from capability state
    if device.http_device_state:
        cap_state = device.http_device_state.capability_by_instance("humidity")
        if cap_state and isinstance(cap_state.state, dict):
            val = cap_state.state.get("value")
            if isinstance(val, (int, float)):
                return str(int(val))
    return str(min_humidity)


def build_humidifier_mode_payload(
    device: Device,
    mode_names: list[str],
) -> str:
    """Return the current work mode name."""
    if device.humidifier_work_mode is not None and mode_names:
        # Look up mode name by value
        from govee2mqtt.hass.work_mode import ParsedWorkMode

        if device.http_device_info:
            cap = device.http_device_info.capability_by_instance("workMode")
            if cap:
                parsed = ParsedWorkMode.from_capability(cap)
                mode = parsed.mode_for_value(device.humidifier_work_mode)
                if mode:
                    return mode.name

    # Try from current device state
    if device.http_device_state:
        cap_state = device.http_device_state.capability_by_instance("workMode")
        if cap_state and isinstance(cap_state.state, dict):
            state_val = cap_state.state.get("value")
            if isinstance(state_val, dict):
                wm_val = state_val.get("workMode")
                if isinstance(wm_val, (int, float)) and device.http_device_info:
                    cap = device.http_device_info.capability_by_instance("workMode")
                    if cap:
                        from govee2mqtt.hass.work_mode import ParsedWorkMode

                        parsed = ParsedWorkMode.from_capability(cap)
                        mode = parsed.mode_for_value(int(wm_val))
                        if mode:
                            return mode.name

    return mode_names[0] if mode_names else ""


def get_humidity_range(device: Device) -> tuple[int | None, int | None]:
    """Extract min/max humidity from the device's humidity RANGE capability."""
    if not device.http_device_info:
        return (None, None)

    cap = device.http_device_info.capability_by_instance("humidity")
    if not cap or not cap.parameters:
        return (None, None)

    if cap.parameters.is_integer and cap.parameters.range:
        return (cap.parameters.range.min, cap.parameters.range.max)

    return (None, None)
