"""Device class with state merging from multiple sources."""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from app.core.color import DeviceColor
from app.device.quirks import resolve_quirk
from app.device.state import DeviceState
from app.iot_api.models import IotDeviceStatus, IotStatePacket, merge_iot_state
from app.lan_api.models import LanDevice, LanDeviceStatus
from app.platform_api.models import (
    LIGHT_HANDLED_INSTANCES,
    TOGGLE_KINDS,
    DeviceCapability,
    DeviceCapabilityKind,
    DeviceCapabilityState,
    DeviceType,
    HttpDeviceInfo,
    HttpDeviceState,
)

logger = logging.getLogger(__name__)


@dataclass
class ActiveSceneInfo:
    """Tracks the active scene plus the color/kelvin at time of activation."""

    name: str
    color: DeviceColor
    kelvin: int


# How long the cloud may go on reporting the values from before a command.
CLOUD_SETTLE_TIME = timedelta(seconds=10)

# A device that answered over the LAN or IoT this recently (in seconds) is online, whatever the
# cloud says. Lights are asked every 30 seconds, so this is four answers missed.
HEARD_RECENTLY = 120.0


def _is_number(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _is_recent(at: float | None) -> bool:
    return at is not None and time.monotonic() - at < HEARD_RECENTLY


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
        # The cloud answer a light's own values come from: not every answer may change those
        self.http_light_state: HttpDeviceState | None = None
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
        self._humidifier_command_at: datetime | None = None

        # Polls in a row its LAN address has not answered
        self.silent_lan_polls = 0

        # Whether it can be reached, apart from its state; times are of the monotonic clock
        self.poll_tried = False  # a poll has ended, whether it could read it or not
        self.heard_at: float | None = None  # it last sent anything over the LAN or IoT
        self.reported_at: float | None = None  # ... that held its state
        self.cloud_read_at: float | None = None  # the cloud last answered about it
        self.cloud_says_offline = False  # in that answer
        # The cloud lookups of a light that stopped answering (StateManager)
        self.looked_up_at: float | None = None
        self.lookups_while_silent = 0
        self.lookup_requested = False

        # Account re-reads in a row that did not list it
        self.missed_account_reads = 0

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

        quirk = resolve_quirk(self.sku)
        if quirk:
            return quirk.device_type
        return DeviceType.LIGHT

    def supports_rgb(self) -> bool:

        quirk = resolve_quirk(self.sku)
        if quirk:
            return quirk.supports_rgb
        if self.http_device_info:
            return self.http_device_info.supports_rgb()
        return False

    def supports_brightness(self) -> bool:

        quirk = resolve_quirk(self.sku)
        if quirk:
            return quirk.supports_brightness
        if self.http_device_info:
            return self.http_device_info.supports_brightness()
        return False

    def get_color_temperature_range(self) -> tuple[int, int] | None:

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

    def extra_switches(self) -> list[str]:
        """Its switches besides the light's own: no transport but the cloud reports those."""
        if self.http_device_info is None:
            return []
        return [
            cap.instance
            for cap in self.http_device_info.capabilities
            if cap.kind in TOGGLE_KINDS and cap.instance not in LIGHT_HANDLED_INSTANCES
        ]

    def cloud_leaves_switches_empty(self) -> bool:
        """Whether the last cloud read had no value for any extra switch of a light it
        reached. Some models never have one; an offline light may have one later."""
        return self._reported("online") is not False and not any(
            _is_number(self._reported(instance)) for instance in self.extra_switches()
        )

    # ------------------------------------------------------------------
    # State updates
    # ------------------------------------------------------------------

    def set_http_device_info(self, info: HttpDeviceInfo) -> None:
        self.http_device_info = info
        self.last_http_device_update = datetime.now(UTC)

    def remember_humidity_target(self, percent: int) -> None:
        self.target_humidity_percent = percent
        self._humidifier_command_at = datetime.now(UTC)

    def remember_humidifier_mode(self, work_mode: int) -> None:
        self.humidifier_work_mode = work_mode
        self._humidifier_command_at = datetime.now(UTC)

    def _forget_humidifier_values_the_cloud_reports(self) -> None:
        """Let the cloud's own values show once it has had time to take the last command.

        A value it does not report (some models leave the target empty) stays as commanded.
        """
        commanded = self._humidifier_command_at
        if commanded and datetime.now(UTC) - commanded < CLOUD_SETTLE_TIME:
            return
        if _is_number(self._reported("humidity")):
            self.target_humidity_percent = None
        mode = self._reported("workMode")
        if isinstance(mode, dict) and _is_number(mode.get("workMode")):
            self.humidifier_work_mode = None

    def _reported(self, instance: str) -> object:
        if self.http_device_state is None:
            return None
        cap = self.http_device_state.capability_by_instance(instance)
        return cap.state.get("value") if cap and isinstance(cap.state, dict) else None

    def remember_switch(self, instance: str, on: bool) -> None:
        """Show an extra switch as commanded until the next cloud read."""
        if self.http_device_state is None:
            self.http_device_state = HttpDeviceState(sku=self.sku, device=self.id)
        cap = self.http_device_state.capability_by_instance(instance)
        if cap is None:
            cap = DeviceCapabilityState(
                kind=DeviceCapabilityKind.TOGGLE, instance=instance, state={}
            )
            self.http_device_state.capabilities.append(cap)
        cap.state = {"value": int(on)}

    def set_http_device_state(
        self, state: HttpDeviceState, *, switches_only: bool = False
    ) -> None:
        """Store a cloud read. With *switches_only* the light's own values keep coming from
        the LAN or IoT, which know them sooner than the cloud does."""
        self.http_device_state = state
        self.cloud_read_at = time.monotonic()
        self.cloud_says_offline = state.says_offline()
        if switches_only:
            return
        self.http_light_state = state
        self.last_http_device_state_update = datetime.now(UTC)
        self._forget_humidifier_values_the_cloud_reports()
        self._clear_scene_if_color_changed()

    def clear_lan_device(self) -> None:
        self.lan_device = None
        self.last_lan_device_update = None
        self.lan_device_status = None
        self.last_lan_device_status_update = None

    def set_lan_device(self, lan_dev: LanDevice) -> None:
        self.lan_device = lan_dev
        self.last_lan_device_update = datetime.now(UTC)

    def set_lan_device_status(self, status: LanDeviceStatus) -> bool:
        """Update LAN status. Returns True if state changed."""
        old = self.lan_device_status
        self.lan_device_status = status
        self.last_lan_device_status_update = datetime.now(UTC)
        self._note_reported()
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
        self.last_iot_device_status_update = datetime.now(UTC)
        self._note_reported()
        self._clear_scene_if_color_changed()

    def _note_reported(self) -> None:
        self.heard_at = self.reported_at = time.monotonic()
        self.lookups_while_silent = 0

    def heard_recently(self) -> bool:
        return _is_recent(self.heard_at)

    def reported_recently(self) -> bool:
        """Whether its state is its own and current. A push without one is not a report."""
        return _is_recent(self.reported_at)

    def has_own_report(self) -> bool:
        """Whether it holds a state the device itself gave, over the LAN or IoT."""
        return self.lan_device_status is not None or self.iot_device_status is not None

    def outranks(self, state: HttpDeviceState, asked_at: float) -> bool:
        """Whether what the light said itself stands against a cloud answer asked for then.

        It does when the cloud cannot reach it or has no power value for it, which makes the
        answer older or empty, and when the light reported while the cloud was being asked.
        """
        if self.device_type() != DeviceType.LIGHT or not self.has_own_report():
            return False
        power = state.capability_by_instance("powerSwitch")
        known = power is not None and isinstance(power.state, dict)
        value = power.state.get("value") if power is not None and known else None
        return (
            state.says_offline()
            or not _is_number(value)
            or (self.reported_at is not None and self.reported_at >= asked_at)
        )

    def is_online(self) -> bool:
        """False only when the cloud calls it offline and the device has not reported since."""
        if not self.cloud_says_offline or self.heard_recently():
            return True
        return (
            self.heard_at is not None
            and self.cloud_read_at is not None
            and self.heard_at > self.cloud_read_at
        )

    def reachability_is_known(self) -> bool:
        return self.heard_at is not None or self.cloud_read_at is not None

    def is_known(self) -> bool:
        """Whether its state has been read: a cloud answer may leave a light's power empty."""
        state = self.device_state()
        if state is None:
            return False
        return state.light_on is not None or self.device_type() != DeviceType.LIGHT

    def apply_iot_packet(self, packet: IotStatePacket) -> bool:
        """Apply an IoT push to the latest known state: a push may carry only what changed.

        Returns False, changing nothing, for one that says nothing about the light, or too
        little about a light not read yet. Any push shows that the device can be reached.
        """
        self.heard_at = time.monotonic()
        state = self.device_state() if self.is_known() else None
        if not packet.has_light_value() or (state is None and not packet.is_complete()):
            return False
        base = None
        if state is not None:
            base = IotDeviceStatus(
                on=state.on if state.light_on is None else state.light_on,
                brightness=state.brightness,
                color=state.color,
                color_temperature_kelvin=state.kelvin,
            )
        self.set_iot_device_status(merge_iot_state(base, packet))
        return True

    @property
    def has_lan(self) -> bool:
        """True if this device was discovered via LAN."""
        return self.lan_device is not None

    def set_last_polled(self) -> None:
        self.last_polled = datetime.now(UTC)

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
        if (
            state.color != self._active_scene.color
            or state.kelvin != self._active_scene.kelvin
        ):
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
        if not self.http_light_state or not self.last_http_device_state_update:
            return None

        on = False
        light_on = None
        online = None
        brightness = 0
        color = DeviceColor()
        kelvin = 0

        for cap in self.http_light_state.capabilities:
            state_val = cap.state
            if isinstance(state_val, dict):
                val = state_val.get("value")
            else:
                continue

            if cap.instance == "online":
                if isinstance(val, bool):
                    online = val
                continue

            if not isinstance(val, (int, float)) or not math.isfinite(val):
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
