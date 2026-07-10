"""Device class with state merging from multiple sources."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from govee2mqtt.device.state import DeviceColor, DeviceState
from govee2mqtt.lan_api.models import LanDevice, LanDeviceStatus
from govee2mqtt.platform_api.models import (
    DeviceCapability,
    DeviceType,
    HttpDeviceInfo,
    HttpDeviceState,
)

if TYPE_CHECKING:
    from govee2mqtt.iot_api.models import IotDeviceStatus

logger = logging.getLogger(__name__)


@dataclass
class ActiveSceneInfo:
    """Tracks the active scene plus the color/kelvin at time of activation."""

    name: str
    color: DeviceColor
    kelvin: int


class Device:
    """Represents a Govee device, tracking state from multiple sources."""

    def __init__(self, sku: str, device_id: str) -> None:
        self.sku = sku
        self.id = device_id

        # Platform API info
        self.http_device_info: HttpDeviceInfo | None = None
        self.last_http_device_update: datetime | None = None

        # Platform API state
        self.http_device_state: HttpDeviceState | None = None
        self.last_http_device_state_update: datetime | None = None

        # LAN API info
        self.lan_device: LanDevice | None = None
        self.last_lan_device_update: datetime | None = None

        # LAN API state
        self.lan_device_status: LanDeviceStatus | None = None
        self.last_lan_device_status_update: datetime | None = None

        # IoT API state
        self.iot_device_status: IotDeviceStatus | None = None
        self.last_iot_device_status_update: datetime | None = None
        self.undoc_device_topic: str | None = None

        # Polling
        self.last_polled: datetime | None = None

        # Active scene tracking
        self._active_scene: ActiveSceneInfo | None = None

        # Humidifier state
        self.target_humidity_percent: int | None = None
        self.humidifier_work_mode: int | None = None

    def __str__(self) -> str:
        return f"{self.name()} ({self.id} {self.sku})"

    # ------------------------------------------------------------------
    # Name resolution
    # ------------------------------------------------------------------

    def name(self) -> str:
        """Device name from Govee app, or computed fallback."""
        if self.http_device_info and self.http_device_info.device_name:
            return self.http_device_info.device_name
        return self.computed_name()

    def computed_name(self) -> str:
        """Compute name from SKU + last 4 hex chars of ID."""
        clean_id = self.id.replace(":", "").replace(" ", "").upper()
        suffix = clean_id[max(0, len(clean_id) - 4) :]
        return f"{self.sku}_{suffix}"

    # ------------------------------------------------------------------
    # Device type and capabilities
    # ------------------------------------------------------------------

    def device_type(self) -> DeviceType:
        if self.http_device_info:
            return self.http_device_info.device_type
        # Import here to avoid circular imports
        from govee2mqtt.device.quirks import resolve_quirk

        quirk = resolve_quirk(self.sku)
        if quirk:
            return quirk.device_type
        return DeviceType.LIGHT

    def supports_rgb(self) -> bool:
        from govee2mqtt.device.quirks import resolve_quirk

        quirk = resolve_quirk(self.sku)
        if quirk:
            return quirk.supports_rgb
        if self.http_device_info:
            return self.http_device_info.supports_rgb()
        return False

    def supports_brightness(self) -> bool:
        from govee2mqtt.device.quirks import resolve_quirk

        quirk = resolve_quirk(self.sku)
        if quirk:
            return quirk.supports_brightness
        if self.http_device_info:
            return self.http_device_info.supports_brightness()
        return False

    def get_color_temperature_range(self) -> tuple[int, int] | None:
        from govee2mqtt.device.quirks import resolve_quirk

        quirk = resolve_quirk(self.sku)
        if quirk:
            return quirk.color_temp_range
        if self.http_device_info:
            return self.http_device_info.get_color_temperature_range()
        return None

    def get_capability_by_instance(self, instance: str) -> DeviceCapability | None:
        if self.http_device_info:
            return self.http_device_info.capability_by_instance(instance)
        return None

    # ------------------------------------------------------------------
    # State updates
    # ------------------------------------------------------------------

    def set_http_device_info(self, info: HttpDeviceInfo) -> None:
        self.http_device_info = info
        self.last_http_device_update = datetime.now(timezone.utc)

    def set_http_device_state(self, state: HttpDeviceState) -> None:
        self.http_device_state = state
        self.last_http_device_state_update = datetime.now(timezone.utc)
        self._clear_scene_if_color_changed()

    def set_lan_device(self, lan_dev: LanDevice) -> None:
        self.lan_device = lan_dev
        self.last_lan_device_update = datetime.now(timezone.utc)

    def set_lan_device_status(self, status: LanDeviceStatus) -> bool:
        """Update LAN status. Returns True if state changed."""
        old = self.lan_device_status
        self.lan_device_status = status
        self.last_lan_device_status_update = datetime.now(timezone.utc)
        self._clear_scene_if_color_changed()
        if old is None:
            return True
        return (
            old.on != status.on
            or old.brightness != status.brightness
            or old.color != status.color
            or old.color_temperature_kelvin != status.color_temperature_kelvin
        )

    def set_iot_device_status(self, status: IotDeviceStatus) -> None:
        """Update IoT device status."""
        self.iot_device_status = status
        self.last_iot_device_status_update = datetime.now(timezone.utc)
        self._clear_scene_if_color_changed()

    @property
    def has_lan(self) -> bool:
        """True if this device was discovered via LAN."""
        return self.lan_device is not None

    def set_last_polled(self) -> None:
        self.last_polled = datetime.now(timezone.utc)

    # ------------------------------------------------------------------
    # Active scene tracking
    # ------------------------------------------------------------------

    def set_active_scene(self, scene: str | None) -> None:
        if scene is None:
            self._active_scene = None
            return
        state = self.device_state()
        color = state.color if state else DeviceColor()
        kelvin = state.kelvin if state else 0
        self._active_scene = ActiveSceneInfo(name=scene, color=color, kelvin=kelvin)

    def _clear_scene_if_color_changed(self) -> None:
        if self._active_scene is None:
            return
        state = self.device_state()
        if state is None:
            return
        if state.color != self._active_scene.color or state.kelvin != self._active_scene.kelvin:
            logger.info(
                "Clearing scene because color/kelvin changed: "
                "current=(%s, %d) scene=(%s, %d)",
                state.color,
                state.kelvin,
                self._active_scene.color,
                self._active_scene.kelvin,
            )
            self._active_scene = None

    # ------------------------------------------------------------------
    # State synthesis
    # ------------------------------------------------------------------

    def compute_http_device_state(self) -> DeviceState | None:
        """Build a DeviceState from the Platform API state response."""
        if not self.http_device_state or not self.last_http_device_state_update:
            return None

        on = False
        light_on = None
        online = None
        brightness = 0
        color = DeviceColor()
        kelvin = 0

        for cap in self.http_device_state.capabilities:
            state_val = cap.state
            if isinstance(state_val, dict):
                val = state_val.get("value")
            else:
                continue

            if cap.instance == "online":
                if isinstance(val, bool):
                    online = val
                continue

            if not isinstance(val, (int, float)):
                continue

            int_val = int(val)

            if cap.instance == "powerSwitch":
                on = int_val != 0
                # For light devices, powerSwitch controls the light
                if self.device_type() == DeviceType.LIGHT:
                    light_on = int_val != 0
            elif cap.instance == "colorRgb":
                color = DeviceColor.from_packed(int_val)
            elif cap.instance == "brightness":
                brightness = int_val
            elif cap.instance == "colorTemperatureK":
                kelvin = int_val

        scene_name = self._active_scene.name if self._active_scene else None

        return DeviceState(
            on=on,
            light_on=light_on,
            online=online,
            brightness=brightness,
            color=color,
            kelvin=kelvin,
            scene=scene_name,
            source="PLATFORM API",
            updated=self.last_http_device_state_update,
        )

    def compute_lan_device_state(self) -> DeviceState | None:
        """Build a DeviceState from the LAN status response."""
        if not self.lan_device_status or not self.last_lan_device_status_update:
            return None

        s = self.lan_device_status
        scene_name = self._active_scene.name if self._active_scene else None

        return DeviceState(
            on=s.on,
            light_on=s.on,
            online=True,  # LAN reachable implies online
            brightness=s.brightness,
            color=DeviceColor(r=s.color.r, g=s.color.g, b=s.color.b),
            kelvin=s.color_temperature_kelvin,
            scene=scene_name,
            source="LAN",
            updated=self.last_lan_device_status_update,
        )

    def compute_iot_device_state(self) -> DeviceState | None:
        """Build a DeviceState from the IoT push status."""
        if not self.iot_device_status or not self.last_iot_device_status_update:
            return None

        s = self.iot_device_status
        scene_name = self._active_scene.name if self._active_scene else None

        return DeviceState(
            on=s.on,
            light_on=s.on,
            online=True,  # IoT reachable implies online
            brightness=s.brightness,
            color=DeviceColor(r=s.color.r, g=s.color.g, b=s.color.b),
            kelvin=s.color_temperature_kelvin,
            scene=scene_name,
            source="IOT",
            updated=self.last_iot_device_status_update,
        )

    def device_state(self) -> DeviceState | None:
        """Return the most recently updated state from all sources."""
        candidates: list[DeviceState] = []

        http_state = self.compute_http_device_state()
        if http_state:
            candidates.append(http_state)

        lan_state = self.compute_lan_device_state()
        if lan_state:
            candidates.append(lan_state)

        iot_state = self.compute_iot_device_state()
        if iot_state:
            candidates.append(iot_state)

        if not candidates:
            return None

        # Return the most recent
        candidates.sort(key=lambda s: s.updated)
        return candidates[-1]

    # ------------------------------------------------------------------
    # Topic-safe ID
    # ------------------------------------------------------------------

    def topic_safe_id(self) -> str:
        """ID suitable for MQTT topics (no colons or spaces)."""
        return self.id.replace(":", "").replace(" ", "")
