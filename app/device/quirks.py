"""SKU -> capability overrides. Ported from Rust quirks.rs.

When the Govee Platform API returns incorrect or incomplete metadata for a
device, these quirks provide the ground truth.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.platform_api.models import DeviceType

# Icon constants matching MDI identifiers
STRIP = "mdi:led-strip-variant"
STRIP_ALT = "mdi:led-strip"
FLOOD = "mdi:light-flood-down"
STRING = "mdi:string-lights"
BULB = "mdi:lightbulb"
FLOOR_LAMP = "mdi:floor-lamp"
TV_BACK = "mdi:television-ambient-light"
DESK = "mdi:desk-lamp"
HEX = "mdi:hexagon-multiple"
TRIANGLE = "mdi:triangle"
CEILING = "mdi:ceiling-light"
NIGHTLIGHT = "mdi:lightbulb-night"
WALL_SCONCE = "mdi:wall-sconce"
OUTDOOR_LAMP = "mdi:outdoor-lamp"
SPOTLIGHT = "mdi:lightbulb-spot"


@dataclass
class Quirk:
    """Per-SKU capability overrides."""

    sku: str
    device_type: DeviceType
    icon: str = BULB
    supports_rgb: bool = False
    supports_brightness: bool = False
    color_temp_range: tuple[int, int] | None = None
    avoid_platform_api: bool = False
    ble_only: bool = False
    lan_api_capable: bool = False
    iot_api_supported: bool = True


def _light(
    sku: str,
    icon: str = BULB,
    *,
    color_temp_range: tuple[int, int] | None = (2000, 9000),
    lan: bool = False,
    broken: bool = False,
    ble_only: bool = False,
    iot: bool = True,
) -> Quirk:
    return Quirk(
        sku=sku,
        device_type=DeviceType.LIGHT,
        icon=icon,
        supports_rgb=True,
        supports_brightness=True,
        color_temp_range=color_temp_range,
        lan_api_capable=lan,
        avoid_platform_api=broken,
        ble_only=ble_only,
        iot_api_supported=iot,
    )


def _lan_light(
    sku: str,
    icon: str = BULB,
    *,
    color_temp_range: tuple[int, int] | None = (2000, 9000),
    broken: bool = False,
    ble_only: bool = False,
) -> Quirk:
    return _light(
        sku,
        icon,
        color_temp_range=color_temp_range,
        lan=True,
        broken=broken,
        ble_only=ble_only,
    )


# ---------------------------------------------------------------------------
# Quirks table – ported from Rust service/quirks.rs
# ---------------------------------------------------------------------------

_QUIRKS_LIST: list[Quirk] = [
    # Lights with custom color temp ranges
    _lan_light("H60A1", CEILING, color_temp_range=(2200, 6500)),
    _lan_light("H6022", BULB, color_temp_range=(2700, 6500)),
    _lan_light("H610A", STRIP),
    # Lights with broken platform API
    _light("H6141", STRIP, broken=True),
    _light("H6159", STRIP, broken=True),
    _light("H6003", BULB, broken=True),
    # Lights without IoT support
    _light("H6121", STRIP, iot=False),
    _light("H6154", STRIP, iot=False),
    _light("H6176", STRIP, iot=False),
    # BLE-only lights
    _light("H6102", STRIP, broken=True, ble_only=True),
    _light("H6053", STRIP, broken=True, ble_only=True),
    _light("H617C", STRIP, broken=True, ble_only=True),
    _light("H617E", STRIP, broken=True, ble_only=True),
    _light("H617F", STRIP, broken=True, ble_only=True),
    _light("H6119", STRIP, broken=True, ble_only=True),
    # Mason jar lights (IoT only)
    _light("H6008", BULB),
    # Cone tree / seasonal lights
    _light("H6840", STRING),
    _lan_light("H6841", STRING),
    # LAN-capable lights
    _lan_light("H6072", FLOOR_LAMP),
    _lan_light("H619B", STRIP),
    _lan_light("H619C", STRIP),
    _lan_light("H619Z", STRIP),
    _lan_light("H7060", FLOOD),
    _lan_light("H6046", TV_BACK),
    _lan_light("H6047", TV_BACK),
    _lan_light("H6051", DESK),
    _lan_light("H6056", STRIP_ALT),
    _lan_light("H6059", NIGHTLIGHT),
    _lan_light("H6061", HEX),
    _lan_light("H6062", STRIP),
    _lan_light("H6065", STRIP),
    _lan_light("H6066", HEX),
    _lan_light("H6067", TRIANGLE),
    _lan_light("H6073", FLOOR_LAMP),
    _lan_light("H6076", FLOOR_LAMP),
    _lan_light("H6078", FLOOR_LAMP),
    _lan_light("H6087", WALL_SCONCE),
    _lan_light("H610B", STRIP),
    _lan_light("H6117", STRIP),
    _lan_light("H6159", STRIP),
    _lan_light("H615E", STRIP),
    _lan_light("H6163", STRIP),
    _lan_light("H6168", TV_BACK),
    _lan_light("H6172", STRIP),
    _lan_light("H6173", STRIP),
    _lan_light("H618A", STRIP),
    _lan_light("H618C", STRIP),
    _lan_light("H618E", STRIP),
    _lan_light("H618F", STRIP),
    _lan_light("H619A", STRIP),
    _lan_light("H619D", STRIP),
    _lan_light("H619E", STRIP),
    _lan_light("H61A0", STRIP),
    _lan_light("H61A1", STRIP),
    _lan_light("H61A2", STRIP),
    _lan_light("H61A3", STRIP),
    _lan_light("H61A5", STRIP),
    _lan_light("H61A8", STRIP),
    _lan_light("H61B2", TV_BACK),
    _lan_light("H61E1", STRIP),
    _lan_light("H7012", STRING),
    _lan_light("H7013", STRING),
    _lan_light("H7021", STRING),
    _lan_light("H7028", STRING),
    _lan_light("H7041", STRING),
    _lan_light("H7042", STRING),
    _lan_light("H7050", BULB),
    _lan_light("H7051", BULB),
    _lan_light("H7052", STRING),
    _lan_light("H7055", BULB),
    _lan_light("H705A", OUTDOOR_LAMP),
    _lan_light("H705B", OUTDOOR_LAMP),
    _lan_light("H7061", FLOOD),
    _lan_light("H7062", FLOOD),
    _lan_light("H7065", SPOTLIGHT),
]

# Build the lookup dict
QUIRKS: dict[str, Quirk] = {}
for _q in _QUIRKS_LIST:
    # Later entries override earlier ones (matches Rust HashMap behavior)
    QUIRKS[_q.sku] = _q


def resolve_quirk(sku: str) -> Quirk | None:
    """Look up a quirk by SKU string."""
    return QUIRKS.get(sku)
