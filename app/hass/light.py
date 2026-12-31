"""Light entity: HA discovery config, state publishing, and command handling."""

from __future__ import annotations

import logging
from typing import Any

from app.device.device import Device
from app.device.quirks import resolve_quirk
from app.hass.discovery import (
    device_info,
    kelvin_to_mired,
    origin_info,
)
from app.platform_api.client import GoveeApiClient
from app.platform_api.models import DeviceCapabilityKind, DeviceType

logger = logging.getLogger(__name__)

AVAILABILITY_TOPIC = "gv2mqtt/availability"


def build_light_discovery_config(
    device: Device,
    effect_list: list[str] | None = None,
) -> dict[str, Any]:
    """Build the HA MQTT discovery config for a light entity."""
    topic_id = device.topic_safe_id()

    supported_color_modes: list[str] = []
    if device.supports_rgb():
        supported_color_modes.append("rgb")

    min_mireds: int | None = None
    max_mireds: int | None = None
    color_temp_range = device.get_color_temperature_range()
    if color_temp_range:
        min_k, max_k = color_temp_range
        supported_color_modes.append("color_temp")
        # Note: min/max are swapped in kelvin-to-mired conversion
        min_mireds = kelvin_to_mired(max_k)
        max_mireds = kelvin_to_mired(min_k)

    config: dict[str, Any] = {
        "schema": "json",
        "unique_id": f"gv2mqtt-{topic_id}",
        "command_topic": f"gv2mqtt/light/{topic_id}/command",
        "state_topic": f"gv2mqtt/light/{topic_id}/state",
        "availability_topic": AVAILABILITY_TOPIC,
        "brightness": device.supports_brightness(),
        "brightness_scale": 100,
        "supported_color_modes": supported_color_modes,
        "effect": True,
        "payload_available": "online",
        "device": device_info(
            name=device.name(),
            model=device.sku,
            identifiers=[f"gv2mqtt-{topic_id}"],
        ),
        "origin": origin_info(),
    }

    if effect_list:
        config["effect_list"] = effect_list

    if min_mireds is not None:
        config["min_mireds"] = min_mireds
    if max_mireds is not None:
        config["max_mireds"] = max_mireds

    # Icon from quirks

    if device.device_type() == DeviceType.LIGHT:
        quirk = resolve_quirk(device.sku)
        if quirk:
            config["icon"] = quirk.icon

    return config


def build_light_state_payload(device: Device) -> dict[str, Any] | None:
    """Build the HA state payload for a light entity, or None until the light is read."""
    state = device.device_state()
    if state is None or not device.is_known():
        return None

    is_on = state.light_on if state.light_on is not None else state.on

    if not is_on:
        return {"state": "OFF"}

    payload: dict[str, Any] = {
        "state": "ON",
        "brightness": state.brightness,
    }

    if state.scene:
        payload["effect"] = state.scene

    if state.kelvin == 0:
        payload["color_mode"] = "rgb"
        payload["color"] = {
            "r": state.color.r,
            "g": state.color.g,
            "b": state.color.b,
        }
    else:
        payload["color_mode"] = "color_temp"
        payload["color_temp"] = kelvin_to_mired(state.kelvin)

    return payload


# Each segment is an entity in Home Assistant; the longest strips have a few dozen.
MAX_SEGMENTS = 128


def get_segment_range(device: Device) -> range | None:
    """Detect segmented LED strip support and return the segment index range.

    Looks for a segmentedColorRgb capability with a segment STRUCT field
    that has ArraySize (display count) and ElementRange (actual indices).
    Returns a range object (e.g. range(0, 15)) or None.
    """
    if not device.http_device_info:
        return None

    cap = device.http_device_info.capability_by_instance("segmentedColorRgb")
    if cap is None or cap.kind != DeviceCapabilityKind.SEGMENT_COLOR_SETTING:
        return None
    if not cap.parameters or not cap.parameters.fields:
        return None

    for f in cap.parameters.fields:
        if f.field_name == "segment":
            # Method 1: ArraySize + ElementRange (explicit range info)
            if f.size is not None and f.element_range is not None:
                num_segments = (1 + f.size.max) - f.size.min
                first = f.element_range.min
                last = min(first + num_segments - 1, f.element_range.max)
                return range(first, min(last + 1, first + MAX_SEGMENTS))

            # Method 2: options array listing segment values
            if f.options:
                values = sorted(
                    int(opt.value)
                    for opt in f.options
                    if isinstance(opt.value, (int, float))
                )
                if values:
                    first = values[0]
                    return range(first, min(values[-1] + 1, first + MAX_SEGMENTS))

    return None


def get_segment_brightness_range(device: Device) -> tuple[int, int] | None:
    """Detect segmented brightness support and return (min, max) range.

    Looks for a segmentedBrightness capability with a brightness INTEGER field.
    """
    if not device.http_device_info:
        return None

    cap = device.http_device_info.capability_by_instance("segmentedBrightness")
    if cap is None or not cap.parameters or not cap.parameters.fields:
        return None

    for f in cap.parameters.fields:
        if f.field_name == "brightness" and f.range is not None:
            return (f.range.min, f.range.max)

    return None


def build_segment_light_discovery_config(
    device: Device,
    segment_num: int,
) -> dict[str, Any]:
    """Build HA MQTT discovery config for a single segment light entity.

    Each segment is a separate HA light entity with:
    - RGB color only (no color_temp, no effects)
    - Optimistic mode (no state feedback per-segment)
    - Brightness support
    """
    topic_id = device.topic_safe_id()
    seg_label = f"{segment_num + 1:03d}"  # 1-based display, zero-padded

    return {
        "schema": "json",
        "unique_id": f"gv2mqtt-{topic_id}-{segment_num}",
        "name": f"Segment {seg_label}",
        "command_topic": f"gv2mqtt/light/{topic_id}/command/{segment_num}",
        "state_topic": f"gv2mqtt/light/{topic_id}/state/{segment_num}",
        "availability_topic": AVAILABILITY_TOPIC,
        "brightness": True,
        "brightness_scale": 100,
        "supported_color_modes": ["rgb"],
        "optimistic": True,
        "payload_available": "online",
        "device": device_info(
            name=device.name(),
            model=device.sku,
            identifiers=[f"gv2mqtt-{topic_id}"],
        ),
        "origin": origin_info(),
    }


async def get_effect_list(device: Device, api_client: GoveeApiClient) -> list[str]:
    """Fetch the list of scene/effect names for a device."""
    if not device.http_device_info:
        return []
    try:
        return await api_client.list_scene_names(device.http_device_info)
    except Exception as exc:
        logger.exception("Failed to list scenes for %s: %s", device, exc)
        return []
