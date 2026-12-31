"""Models and state merge logic for AWS IoT MQTT messages."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field

from app.core.color import DeviceColor

logger = logging.getLogger(__name__)


@dataclass
class IotDeviceStatus:
    """Merged IoT device status (accumulated from push updates)."""

    on: bool = False
    brightness: int = 0
    color: DeviceColor = field(default_factory=DeviceColor)
    color_temperature_kelvin: int = 0


@dataclass
class IotStatePacket:
    """Parsed incoming IoT MQTT state update."""

    sku: str
    device: str
    on_off: int | None = None
    brightness: int | None = None
    color: DeviceColor | None = None
    color_tem_in_kelvin: int | None = None

    def has_light_value(self) -> bool:
        """Whether it says anything about the light; an acknowledgment does not."""
        return any(
            value is not None
            for value in (
                self.on_off,
                self.brightness,
                self.color,
                self.color_tem_in_kelvin,
            )
        )

    def is_complete(self) -> bool:
        """Whether it describes the light without anything known before it."""
        return (
            self.on_off is not None
            and self.brightness is not None
            and (self.color is not None or self.color_tem_in_kelvin is not None)
        )


def parse_iot_packet(payload: str) -> IotStatePacket | None:
    """Parse an IoT MQTT message payload into an IotStatePacket.

    The packet structure can have sku/device at the top level or inside
    the state sub-object. State fields are in the "state" dict.
    """
    try:
        data = json.loads(payload)
    except json.JSONDecodeError, TypeError:
        return None

    # Extract state — might be top-level or nested in "msg"
    state = data.get("state", {})

    # sku/device can be at top level OR inside state
    sku = data.get("sku") or state.get("sku") or ""
    device = data.get("device") or state.get("device") or ""

    if not sku and not device:
        return None

    # Parse color if present
    color = None
    color_data = state.get("color")
    if isinstance(color_data, dict):
        color = DeviceColor(
            r=int(color_data.get("r", 0)),
            g=int(color_data.get("g", 0)),
            b=int(color_data.get("b", 0)),
        )

    # Parse onOff — may be int or missing
    on_off = state.get("onOff")
    if on_off is not None:
        on_off = int(on_off)

    # Parse brightness
    brightness = state.get("brightness")
    if brightness is not None:
        brightness = int(brightness)

    # Parse color temperature
    kelvin = state.get("colorTemInKelvin")
    if kelvin is not None:
        kelvin = int(kelvin)

    return IotStatePacket(
        sku=sku,
        device=device,
        on_off=on_off,
        brightness=brightness,
        color=color,
        color_tem_in_kelvin=kelvin,
    )


def merge_iot_state(
    existing: IotDeviceStatus | None, packet: IotStatePacket
) -> IotDeviceStatus:
    """Apply an IoT state packet to the existing status.

    Merge order (critical — matches Rust):
    1. Start from existing status or defaults
    2. Apply brightness → sets on=True if brightness != 0
    3. Apply color → sets on=True, and ends white mode unless a kelvin follows
    4. Apply colorTemInKelvin → sets on=True
    5. Apply onOff LAST (can override synthesized on=True)
    """
    if existing is not None:
        status = IotDeviceStatus(
            on=existing.on,
            brightness=existing.brightness,
            color=DeviceColor(
                r=existing.color.r,
                g=existing.color.g,
                b=existing.color.b,
            ),
            color_temperature_kelvin=existing.color_temperature_kelvin,
        )
    else:
        status = IotDeviceStatus()

    # 1. Brightness (sets on=True if non-zero)
    if packet.brightness is not None:
        status.brightness = packet.brightness
        if packet.brightness != 0:
            status.on = True

    # 2. Color (sets on=True)
    if packet.color is not None:
        status.color = packet.color
        status.color_temperature_kelvin = 0  # a color ends white mode
        status.on = True

    # 3. Color temperature (sets on=True)
    if packet.color_tem_in_kelvin is not None:
        status.color_temperature_kelvin = packet.color_tem_in_kelvin
        status.on = True

    # 4. onOff LAST — can override the synthesized on=True above
    if packet.on_off is not None:
        status.on = packet.on_off != 0

    return status
