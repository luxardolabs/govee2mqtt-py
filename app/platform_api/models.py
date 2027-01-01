"""Pydantic models for the Govee Platform API v1 responses.

API docs: https://developer.govee.com/reference/get-you-devices
Server: https://openapi.api.govee.com
"""

from __future__ import annotations

import logging
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field, ValidationError, field_validator

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Enum types with forward-compat (unknown values stay as strings)
# ---------------------------------------------------------------------------


class DeviceType(StrEnum):
    LIGHT = "devices.types.light"
    AIR_PURIFIER = "devices.types.air_purifier"
    THERMOMETER = "devices.types.thermometer"
    SOCKET = "devices.types.socket"
    SENSOR = "devices.types.sensor"
    HEATER = "devices.types.heater"
    HUMIDIFIER = "devices.types.humidifier"
    DEHUMIDIFIER = "devices.types.dehumidifier"
    ICE_MAKER = "devices.types.ice_maker"
    AROMA_DIFFUSER = "devices.types.aroma_diffuser"
    FAN = "devices.types.fan"
    KETTLE = "devices.types.kettle"

    @classmethod
    def _missing_(cls, value: object) -> DeviceType:
        # Forward-compat: unknown device types become a member with that value
        member = str.__new__(cls, str(value))
        member._name_ = str(value)
        member._value_ = str(value)
        return member


class DeviceCapabilityKind(StrEnum):
    ON_OFF = "devices.capabilities.on_off"
    TOGGLE = "devices.capabilities.toggle"
    RANGE = "devices.capabilities.range"
    MODE = "devices.capabilities.mode"
    COLOR_SETTING = "devices.capabilities.color_setting"
    SEGMENT_COLOR_SETTING = "devices.capabilities.segment_color_setting"
    MUSIC_SETTING = "devices.capabilities.music_setting"
    DYNAMIC_SCENE = "devices.capabilities.dynamic_scene"
    WORK_MODE = "devices.capabilities.work_mode"
    DYNAMIC_SETTING = "devices.capabilities.dynamic_setting"
    TEMPERATURE_SETTING = "devices.capabilities.temperature_setting"
    ONLINE = "devices.capabilities.online"
    PROPERTY = "devices.capabilities.property"
    EVENT = "devices.capabilities.event"

    @classmethod
    def _missing_(cls, value: object) -> DeviceCapabilityKind:
        member = str.__new__(cls, str(value))
        member._name_ = str(value)
        member._value_ = str(value)
        return member


# Capability kinds that are on/off switches.
TOGGLE_KINDS = frozenset({DeviceCapabilityKind.TOGGLE, DeviceCapabilityKind.ON_OFF})

# Capabilities the light entity shows and sets: they get no switch of their own.
LIGHT_HANDLED_INSTANCES = frozenset(
    {"powerSwitch", "brightness", "colorRgb", "colorTemperatureK"}
)


# ---------------------------------------------------------------------------
# Parameter sub-models
# ---------------------------------------------------------------------------


class IntegerRange(BaseModel):
    min: int
    max: int
    precision: int


class EnumOption(BaseModel):
    name: str = ""
    value: Any = None
    model_config = {"extra": "allow"}


class ArraySize(BaseModel):
    min: int
    max: int


class ElementRange(BaseModel):
    min: int
    max: int


class ArrayOption(BaseModel):
    value: int


class StructField(BaseModel):
    """A field within a STRUCT parameter. The field_type is a nested DeviceParameters."""

    field_name: str = Field(alias="fieldName")
    data_type: str = Field(alias="dataType")
    # Flattened from the nested dataType-discriminated union
    options: list[EnumOption] | None = None
    range: IntegerRange | None = None
    fields: list[StructField] | None = None
    size: ArraySize | None = None
    element_range: ElementRange | None = Field(None, alias="elementRange")
    element_type: str | None = Field(None, alias="elementType")
    unit: str | None = None
    default_value: Any | None = Field(None, alias="defaultValue")
    required: bool = False

    model_config = {"populate_by_name": True}


class DeviceParameters(BaseModel):
    """Parameters block from a capability — discriminated by dataType."""

    data_type: str = Field(alias="dataType")

    # ENUM fields
    options: list[EnumOption] | None = None

    # INTEGER fields
    unit: str | None = None
    range: IntegerRange | None = None

    # STRUCT fields
    fields: list[StructField] | None = None

    # Array fields
    size: ArraySize | None = None
    element_range: ElementRange | None = Field(None, alias="elementRange")
    element_type: str | None = Field(None, alias="elementType")

    model_config = {"populate_by_name": True}

    @property
    def is_enum(self) -> bool:
        return self.data_type == "ENUM"

    @property
    def is_integer(self) -> bool:
        return self.data_type == "INTEGER"

    @property
    def is_struct(self) -> bool:
        return self.data_type == "STRUCT"

    @property
    def is_array(self) -> bool:
        return self.data_type == "Array"

    def enum_parameter_by_name(self, name: str) -> Any | None:
        """Find an enum option value by name (case-sensitive)."""
        if not self.options:
            return None
        for opt in self.options:
            if opt.name == name:
                return opt.value
        return None


# ---------------------------------------------------------------------------
# Capability
# ---------------------------------------------------------------------------


class DeviceCapability(BaseModel):
    kind: DeviceCapabilityKind = Field(alias="type")
    instance: str
    parameters: DeviceParameters | None = None
    alarm_type: int | None = Field(None, alias="alarmType")
    event_state: Any | None = Field(None, alias="eventState")

    model_config = {"populate_by_name": True}

    def enum_parameter_by_name(self, name: str) -> Any | None:
        if self.parameters:
            return self.parameters.enum_parameter_by_name(name)
        return None

    def struct_field_by_name(self, name: str) -> StructField | None:
        if self.parameters and self.parameters.fields:
            for f in self.parameters.fields:
                if f.field_name == name:
                    return f
        return None


# ---------------------------------------------------------------------------
# Device info (from list-devices endpoint)
# ---------------------------------------------------------------------------


class HttpDeviceInfo(BaseModel):
    sku: str
    device: str
    device_name: str = Field("", alias="deviceName")
    device_type: DeviceType = Field(DeviceType.LIGHT, alias="type")
    capabilities: list[DeviceCapability] = Field(default_factory=list)

    model_config = {"populate_by_name": True}

    def capability_by_instance(self, instance: str) -> DeviceCapability | None:
        for c in self.capabilities:
            if c.instance.lower() == instance.lower():
                return c
        return None

    def supports_rgb(self) -> bool:
        return self.capability_by_instance("colorRgb") is not None

    def supports_brightness(self) -> bool:
        return self.capability_by_instance("brightness") is not None

    def supports_dynamic_scenes(self) -> bool:
        return any(
            c.kind == DeviceCapabilityKind.DYNAMIC_SCENE for c in self.capabilities
        )

    def get_color_temperature_range(self) -> tuple[int, int] | None:
        cap = self.capability_by_instance("colorTemperatureK")
        if (
            cap
            and cap.parameters
            and cap.parameters.is_integer
            and cap.parameters.range
        ):
            return (cap.parameters.range.min, cap.parameters.range.max)
        return None


# ---------------------------------------------------------------------------
# Device state (from get-device-state endpoint)
# ---------------------------------------------------------------------------


class DeviceCapabilityState(BaseModel):
    kind: DeviceCapabilityKind = Field(alias="type")
    instance: str
    state: Any

    model_config = {"populate_by_name": True}


class HttpDeviceState(BaseModel):
    sku: str
    device: str
    capabilities: list[DeviceCapabilityState] = Field(default_factory=list)

    def capability_by_instance(self, instance: str) -> DeviceCapabilityState | None:
        for c in self.capabilities:
            if c.instance.lower() == instance.lower():
                return c
        return None

    def says_offline(self) -> bool:
        """Whether the cloud calls the device offline; an absent or odd value does not."""
        cap = self.capability_by_instance("online")
        return (
            cap is not None
            and isinstance(cap.state, dict)
            and cap.state.get("value") is False
        )


# ---------------------------------------------------------------------------
# API response wrappers
# ---------------------------------------------------------------------------


class GetDevicesResponse(BaseModel):
    code: int
    message: str
    data: list[HttpDeviceInfo]

    @field_validator("data", mode="before")
    @classmethod
    def _skip_unreadable_devices(cls, entries: Any) -> Any:
        """Leave out an entry that is not a device, so one never hides the others."""
        if not isinstance(entries, list):
            return entries
        devices: list[HttpDeviceInfo] = []
        for number, entry in enumerate(entries):
            try:
                devices.append(HttpDeviceInfo.model_validate(entry))
            except ValidationError as exc:
                fields = {".".join(map(str, e["loc"])) for e in exc.errors()}
                logger.warning(
                    "Skipping device %d of the account's list: cannot read %s",
                    number + 1,
                    ", ".join(sorted(fields)),
                )
        return devices


class GetDeviceStateResponse(BaseModel):
    request_id: str = Field(alias="requestId")
    code: int
    message: str = Field(alias="msg")
    payload: HttpDeviceState

    model_config = {"populate_by_name": True}


class GetDeviceScenesResponsePayload(BaseModel):
    sku: str
    device: str
    capabilities: list[DeviceCapability]


class GetDeviceScenesResponse(BaseModel):
    request_id: str = Field(alias="requestId")
    code: int
    message: str = Field(alias="msg")
    payload: GetDeviceScenesResponsePayload

    model_config = {"populate_by_name": True}
