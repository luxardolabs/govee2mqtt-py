"""Device state types."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime

from app.core.color import DeviceColor


@dataclass
class DeviceState:
    """Synthesized device state snapshot from a single source."""

    on: bool = False
    light_on: bool | None = None
    online: bool | None = None
    kelvin: int = 0
    color: DeviceColor = field(default_factory=DeviceColor)
    brightness: int = 0
    scene: str | None = None
    source: str = ""
    updated: datetime = field(default_factory=lambda: datetime.now(UTC))
