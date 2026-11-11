"""Govee to MQTT bridge for Home Assistant."""

from importlib.metadata import PackageNotFoundError, version
from pathlib import Path


def _read_version() -> str:
    """The installed distribution's version (built from VERSION); the VERSION file in a checkout."""
    try:
        return version("govee2mqtt-py")
    except PackageNotFoundError:
        return (Path(__file__).resolve().parent.parent / "VERSION").read_text().strip()


__version__ = _read_version()
