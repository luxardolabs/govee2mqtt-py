"""REST client for the Govee Platform API v1.

Server: https://openapi.api.govee.com
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from functools import partial
from typing import Any

import httpx

from app.platform_api.models import (
    DeviceCapability,
    DeviceCapabilityKind,
    GetDeviceScenesResponse,
    GetDevicesResponse,
    GetDeviceStateResponse,
    HttpDeviceInfo,
    HttpDeviceState,
)

logger = logging.getLogger(__name__)


class GoveeListRefusedError(Exception):
    """The cloud answered the device list with HTTP 200 and an error code in the body."""


class GoveeCommandRefusedError(Exception):
    """The cloud answered a command with HTTP 200 and an error code in the body."""


SERVER = "https://openapi.api.govee.com"
TIMEOUT = 60.0
# A device's scene list costs two Govee cloud calls (scenes + DIY scenes) against the account's
# daily quota, and anything can ask for it (the web UI, Home Assistant, any LAN page that loads
# the URL). Cached per device: scene lists change rarely, a failed fetch is retried sooner.
SCENE_CACHE_SECONDS = 600.0
SCENE_RETRY_SECONDS = 60.0


def _clock() -> float:
    """Seconds on a monotonic clock (the scene cache's time source)."""
    return time.monotonic()


def _json_object(resp: httpx.Response, path: str) -> dict[str, Any]:
    """The response body as a JSON object; every Platform API endpoint answers with one."""
    data = resp.json()
    if not isinstance(data, dict):
        raise ValueError(
            f"Govee Platform API {path} returned {type(data).__name__}, not a JSON object"
        )
    return data


class GoveeApiClient:
    """Async REST client for the Govee Platform API."""

    def __init__(self, api_key: str) -> None:
        self._api_key = api_key
        self._client = httpx.AsyncClient(
            base_url=SERVER,
            headers={"Govee-API-Key": api_key},
            timeout=TIMEOUT,
        )
        # Every id in the last device list, an entry the bridge could not read included
        self.listed_device_ids: frozenset[str] = frozenset()
        # device id -> (monotonic expiry, scene names)
        self._scene_cache: dict[str, tuple[float, list[str]]] = {}
        # device id -> the fetch in flight, which concurrent callers await instead of starting their own
        self._scene_fetches: dict[str, asyncio.Task[list[str]]] = {}

    async def close(self) -> None:
        await self._client.aclose()

    # ------------------------------------------------------------------
    # Low-level helpers
    # ------------------------------------------------------------------

    async def _get(self, path: str) -> dict[str, Any]:
        resp = await self._client.get(path)
        resp.raise_for_status()
        return _json_object(resp, path)

    async def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        resp = await self._client.post(path, json=body)
        resp.raise_for_status()
        return _json_object(resp, path)

    @staticmethod
    def _request_id() -> str:
        return str(uuid.uuid4())

    # ------------------------------------------------------------------
    # Device list
    # ------------------------------------------------------------------

    async def get_devices(self) -> list[HttpDeviceInfo]:
        data = await self._get("/router/api/v1/user/devices")
        parsed = GetDevicesResponse.model_validate(data)
        if parsed.code != 200:  # its list may be empty: that is not an empty account
            raise GoveeListRefusedError(
                f"Govee refused the device list: code {parsed.code}"
            )
        entries = data.get("data")
        self.listed_device_ids = frozenset(
            str(entry.get("device"))
            for entry in (entries if isinstance(entries, list) else [])
            if isinstance(entry, dict)
        )
        return parsed.data

    # ------------------------------------------------------------------
    # Device state
    # ------------------------------------------------------------------

    async def get_device_state(self, device: HttpDeviceInfo) -> HttpDeviceState:
        data = await self._post(
            "/router/api/v1/device/state",
            {
                "requestId": self._request_id(),
                "payload": {"sku": device.sku, "device": device.device},
            },
        )
        parsed = GetDeviceStateResponse.model_validate(data)
        if parsed.code != 200:
            raise RuntimeError(f"state query refused: {parsed.code} {parsed.message}")
        return parsed.payload

    # ------------------------------------------------------------------
    # Device control
    # ------------------------------------------------------------------

    async def control_device(
        self,
        device: HttpDeviceInfo,
        capability: DeviceCapability,
        value: Any,
    ) -> dict[str, Any]:
        data = await self._post(
            "/router/api/v1/device/control",
            {
                "requestId": self._request_id(),
                "payload": {
                    "sku": device.sku,
                    "device": device.device,
                    "capability": {
                        "type": capability.kind.value,
                        "instance": capability.instance,
                        "value": value,
                    },
                },
            },
        )
        logger.info("control_device result: %s", data)
        code = data.get("code")
        if code is not None and code != 200:
            raise GoveeCommandRefusedError(
                f"Govee refused {capability.instance} for {device.device}: code {code}"
            )
        return data

    # ------------------------------------------------------------------
    # Scenes
    # ------------------------------------------------------------------

    async def get_device_scenes(self, device: HttpDeviceInfo) -> list[DeviceCapability]:
        if not device.supports_dynamic_scenes():
            return []
        data = await self._post(
            "/router/api/v1/device/scenes",
            {
                "requestId": self._request_id(),
                "payload": {"sku": device.sku, "device": device.device},
            },
        )
        parsed = GetDeviceScenesResponse.model_validate(data)
        return parsed.payload.capabilities

    async def get_device_diy_scenes(
        self, device: HttpDeviceInfo
    ) -> list[DeviceCapability]:
        if not device.supports_dynamic_scenes():
            return []
        data = await self._post(
            "/router/api/v1/device/diy-scenes",
            {
                "requestId": self._request_id(),
                "payload": {"sku": device.sku, "device": device.device},
            },
        )
        parsed = GetDeviceScenesResponse.model_validate(data)
        return parsed.payload.capabilities

    async def list_scene_names(self, device: HttpDeviceInfo) -> list[str]:
        """Return a sorted, deduplicated list of scene names for a device (cached per device).

        Concurrent callers for one device share a single fetch, so N simultaneous page loads
        still cost one round of cloud calls.
        """
        cached = self._scene_cache.get(device.device)
        if cached is not None and cached[0] > _clock():
            return list(cached[1])
        fetch = self._scene_fetches.get(device.device)
        if fetch is None:
            fetch = asyncio.create_task(self._fetch_scene_names(device))
            self._scene_fetches[device.device] = fetch
            fetch.add_done_callback(partial(self._forget_scene_fetch, device.device))
        return list(await asyncio.shield(fetch))

    def _forget_scene_fetch(
        self, device_id: str, _fetch: asyncio.Task[list[str]]
    ) -> None:
        """Drop a finished fetch, so the next miss starts a new one."""
        self._scene_fetches.pop(device_id, None)

    async def _fetch_scene_names(self, device: HttpDeviceInfo) -> list[str]:
        """Fetch a device's scene names from the cloud and cache them."""
        result: list[str] = []
        fetched_all = True
        all_caps: list[DeviceCapability] = []
        all_caps.extend(device.capabilities)
        try:
            all_caps.extend(await self.get_device_scenes(device))
        except Exception:
            fetched_all = False
            logger.warning(
                "get_device_scenes failed for %s", device.device, exc_info=True
            )
        try:
            all_caps.extend(await self.get_device_diy_scenes(device))
        except Exception:
            fetched_all = False
            logger.warning(
                "get_device_diy_scenes failed for %s", device.device, exc_info=True
            )

        for cap in all_caps:
            if cap.kind not in (
                DeviceCapabilityKind.DYNAMIC_SCENE,
                DeviceCapabilityKind.DYNAMIC_SETTING,
                DeviceCapabilityKind.MODE,
            ):
                continue
            if cap.parameters and cap.parameters.options:
                for opt in cap.parameters.options:
                    result.append(opt.name)

        # Add music modes
        music_cap = device.capability_by_instance("musicMode")
        if music_cap and music_cap.parameters and music_cap.parameters.fields:
            for f in music_cap.parameters.fields:
                if f.field_name == "musicMode" and f.options:
                    for opt in f.options:
                        result.append(f"Music: {opt.name}")

        # Deduplicate preserving order, then sort
        seen: set[str] = set()
        unique: list[str] = []
        for name in result:
            if name not in seen:
                seen.add(name)
                unique.append(name)
        unique.sort()

        # Prepend empty string (represents "no scene")
        if unique:
            unique.insert(0, "")

        # The window runs from the end of the fetch: a cloud that hangs to the timeout would
        # otherwise leave an entry that is already expired, and retries unbounded in an outage.
        ttl = SCENE_CACHE_SECONDS if fetched_all else SCENE_RETRY_SECONDS
        self._scene_cache[device.device] = (_clock() + ttl, unique)
        return unique

    # ------------------------------------------------------------------
    # Convenience control methods
    # ------------------------------------------------------------------

    async def set_toggle_state(
        self, device: HttpDeviceInfo, instance: str, on: bool
    ) -> dict[str, Any]:
        """Set any Toggle/OnOff capability by instance name."""
        cap = device.capability_by_instance(instance)
        if not cap:
            raise ValueError(f"Device has no {instance} capability")
        value = cap.enum_parameter_by_name("on" if on else "off")
        if value is None:
            raise ValueError(f"{instance} has no on/off options")
        return await self.control_device(device, cap, value)

    async def set_power_state(self, device: HttpDeviceInfo, on: bool) -> dict[str, Any]:
        cap = device.capability_by_instance("powerSwitch")
        if not cap:
            raise ValueError("Device has no powerSwitch capability")
        value = cap.enum_parameter_by_name("on" if on else "off")
        if value is None:
            raise ValueError("powerSwitch has no on/off options")
        return await self.control_device(device, cap, value)

    async def set_brightness(
        self, device: HttpDeviceInfo, percent: int
    ) -> dict[str, Any]:
        cap = device.capability_by_instance("brightness")
        if not cap:
            raise ValueError("Device has no brightness capability")
        if cap.parameters and cap.parameters.range:
            percent = max(
                cap.parameters.range.min, min(cap.parameters.range.max, percent)
            )
        return await self.control_device(device, cap, percent)

    async def set_color_rgb(
        self, device: HttpDeviceInfo, r: int, g: int, b: int
    ) -> dict[str, Any]:
        cap = device.capability_by_instance("colorRgb")
        if not cap:
            raise ValueError("Device has no colorRgb capability")
        packed = (r << 16) | (g << 8) | b
        return await self.control_device(device, cap, packed)

    async def set_color_temperature(
        self, device: HttpDeviceInfo, kelvin: int
    ) -> dict[str, Any]:
        cap = device.capability_by_instance("colorTemperatureK")
        if not cap:
            raise ValueError("Device has no colorTemperatureK capability")
        if cap.parameters and cap.parameters.range:
            kelvin = max(
                cap.parameters.range.min, min(cap.parameters.range.max, kelvin)
            )
        return await self.control_device(device, cap, kelvin)

    async def set_scene_by_name(
        self, device: HttpDeviceInfo, scene: str
    ) -> dict[str, Any]:
        if not scene:
            raise ValueError("Cannot set scene to empty string")

        # Check for music mode
        if scene.startswith("Music: "):
            music_mode_name = scene[7:]  # len("Music: ") == 7
            music_cap = device.capability_by_instance("musicMode")
            if music_cap:
                field = music_cap.struct_field_by_name("musicMode")
                if field and field.options:
                    for opt in field.options:
                        if opt.name == music_mode_name:
                            value = {
                                "musicMode": opt.value,
                                "sensitivity": 100,
                                "autoColor": 1,
                            }
                            return await self.control_device(device, music_cap, value)

        # Search scene capabilities
        all_caps: list[DeviceCapability] = list(device.capabilities)
        try:
            all_caps.extend(await self.get_device_scenes(device))
        except Exception:
            logger.warning(
                "Fetching scenes for %s failed; searching without them",
                device.sku,
                exc_info=True,
            )
        try:
            all_caps.extend(await self.get_device_diy_scenes(device))
        except Exception:
            logger.warning(
                "Fetching DIY scenes for %s failed; searching without them",
                device.sku,
                exc_info=True,
            )

        offered = [
            (cap, opt)
            for cap in all_caps
            if cap.kind
            in (
                DeviceCapabilityKind.DYNAMIC_SCENE,
                DeviceCapabilityKind.DYNAMIC_SETTING,
                DeviceCapabilityKind.MODE,
            )
            and cap.parameters
            and cap.parameters.options
            for opt in cap.parameters.options
        ]
        matches = [(c, o) for c, o in offered if o.name.lower() == scene.lower()]
        if matches:
            # Two scenes may differ only in case: the exact name wins.
            cap, opt = min(matches, key=lambda match: match[1].name != scene)
            return await self.control_device(device, cap, opt.value)

        raise ValueError(f"Scene '{scene}' not available for this device")

    async def set_work_mode(
        self, device: HttpDeviceInfo, work_mode: int, value: int
    ) -> dict[str, Any]:
        """Set a work mode with a value (for number sliders, humidifier modes, etc)."""
        cap = device.capability_by_instance("workMode")
        if not cap:
            raise ValueError("Device has no workMode capability")
        return await self.control_device(
            device, cap, {"workMode": work_mode, "modeValue": value}
        )

    async def set_humidity(
        self, device: HttpDeviceInfo, percent: int
    ) -> dict[str, Any]:
        """Set target humidity percentage."""
        cap = device.capability_by_instance("humidity")
        if not cap:
            raise ValueError("Device has no humidity capability")
        if cap.parameters and cap.parameters.range:
            percent = max(
                cap.parameters.range.min, min(cap.parameters.range.max, percent)
            )
        return await self.control_device(device, cap, percent)

    async def set_target_temperature(
        self, device: HttpDeviceInfo, instance: str, value: int, unit: str
    ) -> dict[str, Any]:
        """Set target temperature for a TEMPERATURE_SETTING capability.

        The capability is a STRUCT whose required fields are the temperature and
        its unit, so the value is sent as that struct, *value* in *unit* ("C" or "F").
        """
        cap = device.capability_by_instance(instance)
        if not cap:
            raise ValueError(f"Device has no {instance} capability")
        struct = {
            "temperature": value,
            "unit": "Fahrenheit" if unit == "F" else "Celsius",
        }
        return await self.control_device(device, cap, struct)

    async def set_segment_rgb(
        self, device: HttpDeviceInfo, segment: int, r: int, g: int, b: int
    ) -> dict[str, Any]:
        """Set RGB color for a single segment on an addressable LED strip."""
        cap = device.capability_by_instance("segmentedColorRgb")
        if not cap:
            raise ValueError("Device has no segmentedColorRgb capability")
        packed = (r << 16) | (g << 8) | b
        return await self.control_device(
            device, cap, {"segment": [segment], "rgb": packed}
        )

    async def set_segment_brightness(
        self, device: HttpDeviceInfo, segment: int, percent: int
    ) -> dict[str, Any]:
        """Set brightness for a single segment on an addressable LED strip."""
        cap = device.capability_by_instance("segmentedBrightness")
        if not cap:
            raise ValueError("Device has no segmentedBrightness capability")
        # Validate against brightness range if available
        if cap.parameters and cap.parameters.fields:
            for f in cap.parameters.fields:
                if f.field_name == "brightness" and f.range is not None:
                    percent = max(f.range.min, min(f.range.max, percent))
                    break
        return await self.control_device(
            device, cap, {"segment": [segment], "brightness": percent}
        )
