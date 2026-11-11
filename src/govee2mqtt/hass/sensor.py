"""Sensor entity: HA discovery config and state payload."""

from __future__ import annotations

from typing import Any

from govee2mqtt.device.device import Device
from govee2mqtt.hass.discovery import device_info, origin_info
from govee2mqtt.hass.light import AVAILABILITY_TOPIC

# Map capability instances to HA device_class and unit
# Temperature unit is overridden by the configured scale at registration time
SENSOR_DEVICE_CLASSES: dict[str, dict[str, str]] = {
    "sensorTemperature": {
        "device_class": "temperature",
        "unit_of_measurement": "\u00b0C",
    },
    "sensorHumidity": {"device_class": "humidity", "unit_of_measurement": "%"},
}


def build_status_sensor_config(device: Device) -> dict[str, Any]:
    """Build HA MQTT discovery config for a diagnostic status sensor."""
    topic_id = device.topic_safe_id()
    unique_id = f"sensor-{topic_id}-gv2mqtt-status"

    return {
        "unique_id": unique_id,
        "name": "Status",
        "state_topic": f"gv2mqtt/sensor/{unique_id}/state",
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


def build_status_sensor_state(device: Device) -> str:
    """Return 'Available' if device has any state, 'Unavailable' otherwise."""
    if device.device_state() is not None:
        return "Available"
    return "Unavailable"


def build_property_sensor_config(
    device: Device,
    instance: str,
    temperature_scale: str = "C",
) -> dict[str, Any]:
    """Build HA MQTT discovery config for a property sensor (temp, humidity, etc).

    Args:
        temperature_scale: "C" or "F" — overrides the unit for temperature sensors.
    """
    topic_id = device.topic_safe_id()
    unique_id = f"gv2mqtt-{topic_id}-{instance}"

    config: dict[str, Any] = {
        "unique_id": unique_id,
        "name": instance,
        "state_topic": f"gv2mqtt/sensor/{unique_id}/state",
        "availability_topic": AVAILABILITY_TOPIC,
        "payload_available": "online",
        "device": device_info(
            name=device.name(),
            model=device.sku,
            identifiers=[f"gv2mqtt-{topic_id}"],
        ),
        "origin": origin_info(),
    }

    if instance in SENSOR_DEVICE_CLASSES:
        for key, val in SENSOR_DEVICE_CLASSES[instance].items():
            config[key] = val
        # Override temperature unit with user preference
        if instance == "sensorTemperature":
            config["unit_of_measurement"] = (
                "\u00b0F" if temperature_scale == "F" else "\u00b0C"
            )

    return config


def build_property_sensor_state(device: Device, instance: str) -> str:
    """Read property capability state value."""
    if device.http_device_state:
        cap_state = device.http_device_state.capability_by_instance(instance)
        if cap_state and isinstance(cap_state.state, dict):
            val = cap_state.state.get("value")
            if val is not None:
                return str(val)
    return ""
