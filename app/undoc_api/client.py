"""HTTP client for the undocumented Govee mobile app API."""

from __future__ import annotations

import logging
import time
import uuid

import httpx
from pydantic import ValidationError

from app.undoc_api.models import IotKey, LoginAccountResponse, UndocDeviceEntry

logger = logging.getLogger(__name__)

APP_VERSION = "6.5.02"
USER_AGENT = (
    "GoveeHome/6.5.02 (com.ihoment.GoVeeSensor; build:2; iOS 16.5.0) Alamofire/5.6.4"
)
BASE_URL = "https://app2.govee.com"

# Token cache TTL (seconds)
_TOKEN_TTL = 12 * 3600  # 12 hours


class GoveeUndocApi:
    """Client for the undocumented Govee app endpoints (login, IoT key, device list)."""

    def __init__(self, email: str, password: str) -> None:
        self._email = email
        self._password = password
        self._client_id = uuid.uuid5(uuid.NAMESPACE_DNS, email).hex
        self._http = httpx.AsyncClient(timeout=30.0)

        # Cached login
        self._cached_login: LoginAccountResponse | None = None
        self._login_timestamp: float = 0.0

    def _build_headers(self, token: str | None = None) -> dict[str, str]:
        headers = {
            "appVersion": APP_VERSION,
            "clientId": self._client_id,
            "clientType": "1",
            "iotVersion": "0",
            "timestamp": str(int(time.time() * 1000)),
            "User-Agent": USER_AGENT,
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    async def login(self) -> LoginAccountResponse:
        """Login to the Govee app API. Returns cached result if still valid."""
        now = time.time()
        if (
            self._cached_login is not None
            and (now - self._login_timestamp) < _TOKEN_TTL
        ):
            return self._cached_login

        logger.info("Logging in to Govee undocumented API")
        resp = await self._http.post(
            f"{BASE_URL}/account/rest/account/v1/login",
            headers=self._build_headers(),
            json={
                "email": self._email,
                "password": self._password,
                "client": self._client_id,
            },
        )
        resp.raise_for_status()
        data = resp.json()

        # Response wraps in a "client" or "data" envelope
        if "client" in data:
            data = data["client"]
        elif "data" in data:
            data = data["data"]

        result = LoginAccountResponse.model_validate(data)
        self._cached_login = result
        self._login_timestamp = now
        logger.info(
            "Login successful: account_id=%d, topic=%s",
            result.account_id,
            result.topic,
        )
        return result

    async def get_iot_key(self, token: str) -> IotKey:
        """Retrieve IoT MQTT connection credentials (P12 cert + endpoint)."""
        logger.info("Fetching IoT key from Govee API")
        resp = await self._http.get(
            f"{BASE_URL}/app/v1/account/iot/key",
            headers=self._build_headers(token),
        )
        resp.raise_for_status()
        data = resp.json()

        if "data" in data:
            data = data["data"]

        return IotKey.model_validate(data)

    async def get_device_list(self, token: str) -> list[UndocDeviceEntry]:
        """Retrieve the device list from the undocumented API."""
        logger.info("Fetching device list from undocumented API")
        resp = await self._http.post(
            f"{BASE_URL}/device/rest/devices/v1/list",
            headers=self._build_headers(token),
            json={},
        )
        resp.raise_for_status()
        data = resp.json()

        devices_raw = data.get("devices") if isinstance(data, dict) else None
        if not isinstance(devices_raw, list):
            logger.warning("Undocumented API device list has no devices array")
            devices_raw = []
        devices: list[UndocDeviceEntry] = []
        for entry in devices_raw:
            try:
                devices.append(UndocDeviceEntry.model_validate(entry))
            except ValidationError:
                logger.warning("Skipping unparseable device entry", exc_info=True)

        logger.info("Undocumented API returned %d devices", len(devices))
        return devices

    async def close(self) -> None:
        await self._http.aclose()
