"""Temperature entity: HA Number entity with device_class=temperature.

The Rust code uses a Number entity (not HA Climate) for TEMPERATURE_SETTING
capabilities. Temperature value + unit are parsed from the STRUCT fields.
"""

from __future__ import annotations

from typing import Any

from govee2mqtt.device.device import Device
from govee2mqtt.hass.discovery import device_info, origin_info
from govee2mqtt.hass.light import AVAILABILITY_TOPIC
from govee2mqtt.platform_api.models import DeviceCapability


def parse_temperature_constraints(
    cap: DeviceCapability,
) -> tuple[int, int, str] | None:
    """Parse min/max temperature and unit from a TEMPERATURE_SETTING capability.

    Returns (min_temp, max_temp, unit_str) or None if unparseable.
    unit_str is "C" for Celsius, "F" for Fahrenheit.
    """
    if not cap.parameters or not cap.parameters.fields:
        return None

    # Find unit field — defaultValue tells us the scale
    unit_str = "F"  # Default to Fahrenheit like Rust
    for f in cap.parameters.fields:
        if f.field_name == "unit" and f.default_value is not None:
            dv = str(f.default_value)
            if "celsius" in dv.lower():
                unit_str = "C"
            elif "fahrenheit" in dv.lower():
                unit_str = "F"

    # Find temperature field — INTEGER range gives min/max
    for f in cap.parameters.fields:
        if f.field_name == "temperature":
            if f.range is not None:
                return (f.range.min, f.range.max, unit_str)

    return None


def build_temperature_number_config(
    device: Device,
    instance: str,
    min_temp: int,
    max_temp: int,
    unit: str,
) -> dict[str, Any]:
    """Build HA MQTT discovery config for a temperature number entity.

    Args:
        device: The device.
        instance: Capability instance name (e.g. "targetTemperature").
        min_temp: Minimum temperature value.
        max_temp: Maximum temperature value.
        unit: "C" or "F".
    """
    topic_id = device.topic_safe_id()
    unit_label = "\u00b0C" if unit == "C" else "\u00b0F"

    return {
        "unique_id": f"gv2mqtt-{topic_id}-temperature-{instance}",
        "name": "Target Temperature",
        "command_topic": f"gv2mqtt/{topic_id}/set-temperature/{instance}/{unit}",
        "state_topic": f"gv2mqtt/{topic_id}/advise-set-temperature",
        "availability_topic": AVAILABILITY_TOPIC,
        "payload_available": "online",
        "min": float(min_temp),
        "max": float(max_temp),
        "step": 1.0,
        "device_class": "temperature",
        "unit_of_measurement": unit_label,
        "icon": "mdi:thermometer",
        "device": device_info(
            name=device.name(),
            model=device.sku,
            identifiers=[f"gv2mqtt-{topic_id}"],
        ),
        "origin": origin_info(),
    }


def build_temperature_state_payload(
    device: Device,
    instance: str,
) -> str | None:
    """Return the current target temperature as a string, or None."""
    if not device.http_device_state:
        return None

    cap_state = device.http_device_state.capability_by_instance(instance)
    if not cap_state or not isinstance(cap_state.state, dict):
        return None

    state_val = cap_state.state.get("value")
    if isinstance(state_val, dict):
        temp = state_val.get("targetTemperature")
        if temp is not None:
            return str(int(temp))
    elif isinstance(state_val, (int, float)):
        return str(int(state_val))

    return None
