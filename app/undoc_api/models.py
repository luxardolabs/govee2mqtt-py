"""Pydantic models for the undocumented Govee mobile app API."""

from __future__ import annotations

import json

from pydantic import BaseModel, ConfigDict, Field


class LoginAccountResponse(BaseModel):
    """Response from the Govee login endpoint."""

    model_config = ConfigDict(extra="ignore")

    token: str
    account_id: int = Field(alias="accountId")
    topic: str  # MQTT subscription topic for this account
    token_expire_cycle: int = Field(alias="tokenExpireCycle")


class IotKey(BaseModel):
    """IoT MQTT connection credentials (P12 cert + endpoint)."""

    model_config = ConfigDict(extra="ignore")

    endpoint: str
    p12: str  # Base64-encoded PKCS#12 certificate
    p12_pass: str = Field(alias="p12Pass")


class UndocDeviceEntry(BaseModel):
    """A device from the undocumented device list."""

    model_config = ConfigDict(extra="ignore")

    device: str  # Device ID (may be empty for BLE-only)
    sku: str
    device_name: str = Field(alias="deviceName")
    device_ext: UndocDeviceExt = Field(alias="deviceExt")


class UndocDeviceExt(BaseModel):
    """The deviceExt block — deviceSettings is a JSON string."""

    model_config = ConfigDict(extra="ignore")

    device_settings: str = Field(alias="deviceSettings")

    def get_topic(self) -> str | None:
        """Extract the MQTT topic from the deviceSettings JSON string."""
        try:
            settings = json.loads(self.device_settings)
        except json.JSONDecodeError, TypeError:
            return None
        # Valid JSON is not necessarily an object (a string, list, number or null would make
        # `.get` raise AttributeError and abort the whole undoc device enumeration).
        if not isinstance(settings, dict):
            return None
        topic = settings.get("topic")
        return topic if isinstance(topic, str) and topic else None


# Forward ref resolution
UndocDeviceEntry.model_rebuild()
