"""Configuration loaded from environment variables with Docker secret support."""

from __future__ import annotations

import logging
import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)


def _get_config(name: str, default: str | None = None) -> str | None:
    """Get a config value, checking for _FILE suffix (Docker secrets) first.

    When ``{name}_FILE`` is set, that file is the value: a file that cannot be
    read is a configuration error, never a fallback to ``{name}`` or the default.
    """
    file_var = os.environ.get(f"{name}_FILE")
    if file_var:
        try:
            return Path(file_var).read_text().strip()
        except OSError as exc:
            raise RuntimeError(
                f"{name}_FILE is set but {file_var} cannot be read: {exc.strerror}"
            ) from exc
    return os.environ.get(name, default)


def _require_config(name: str) -> str:
    """Get a required config value or raise."""
    value = _get_config(name)
    if not value:
        raise RuntimeError(
            f"Missing required config: set {name} environment variable "
            f"or {name}_FILE for Docker secrets"
        )
    return value


def _get_flag(name: str, *, default: bool) -> bool:
    """Get a yes/no config value; a word that is neither is off, with a warning."""
    word = (_get_config(name) or "").strip().lower()
    if not word:
        return default
    if word not in {"true", "1", "yes", "on", "false", "0", "no", "off"}:
        logger.warning("%s=%r is neither true nor false: taken as false", name, word)
    return word in {"true", "1", "yes", "on"}


class Config:
    """Application configuration."""

    def __init__(self) -> None:
        self.api_key: str = _require_config("GOVEE_API_KEY")
        self.mqtt_host: str = _require_config("GOVEE_MQTT_HOST")
        self.mqtt_port: int = int(_get_config("GOVEE_MQTT_PORT", "1883") or "1883")
        self.mqtt_user: str | None = _get_config("GOVEE_MQTT_USER")
        self.mqtt_password: str | None = _get_config("GOVEE_MQTT_PASSWORD")
        self.hass_disco_prefix: str = (
            _get_config("GOVEE_HASS_DISCO_PREFIX", "homeassistant") or "homeassistant"
        )
        self.cache_dir: str = _get_config("GOVEE_CACHE_DIR", "/data") or "/data"

        # LAN API settings
        self.lan_enabled: bool = _get_flag("GOVEE_LAN_ENABLED", default=True)
        self.lan_broadcast_all: bool = _get_flag(
            "GOVEE_LAN_BROADCAST_ALL", default=False
        )
        self.lan_broadcast_global: bool = _get_flag(
            "GOVEE_LAN_BROADCAST_GLOBAL", default=True
        )
        self.lan_disco_timeout: int = int(
            _get_config("GOVEE_LAN_DISCO_TIMEOUT", "10") or "10"
        )

        # Web UI settings
        self.http_port: int = int(_get_config("GOVEE_HTTP_PORT", "8056") or "8056")
        # Extra host names the web UI answers to (IP literals, localhost and this machine's name
        # always work); comma-separated, e.g. "govee.lan,homeassistant.local".
        raw_hosts = _get_config("GOVEE_HTTP_ALLOWED_HOSTS", "") or ""
        self.http_allowed_hosts: frozenset[str] = frozenset(
            h.strip().lower() for h in raw_hosts.split(",") if h.strip()
        )

        # Temperature scale preference ("C" or "F", default: "C")
        raw_scale = (_get_config("GOVEE_TEMPERATURE_SCALE", "C") or "C").strip()
        if raw_scale.upper() in ("F", "FAHRENHEIT"):
            self.temperature_scale: str = "F"
        else:
            self.temperature_scale = "C"

        # IoT API settings (optional — enables real-time push state updates)
        self.govee_email: str | None = _get_config("GOVEE_EMAIL")
        self.govee_password: str | None = _get_config("GOVEE_PASSWORD")
        self.iot_enabled: bool = bool(self.govee_email and self.govee_password)
