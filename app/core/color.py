"""RGB colour: a plain value type shared by the device protocols (LAN, IoT) and the device model.

It depends on nothing in the app, so a protocol model can use it without importing the device
package.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class DeviceColor:
    """RGB color value."""

    r: int = 0
    g: int = 0
    b: int = 0

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, DeviceColor):
            return NotImplemented
        return self.r == other.r and self.g == other.g and self.b == other.b

    def to_dict(self) -> dict[str, int]:
        return {"r": self.r, "g": self.g, "b": self.b}

    @classmethod
    def from_packed(cls, packed: int) -> DeviceColor:
        """Decode a packed RGB integer: (r << 16) | (g << 8) | b."""
        return cls(
            r=(packed >> 16) & 0xFF,
            g=(packed >> 8) & 0xFF,
            b=packed & 0xFF,
        )

    def to_packed(self) -> int:
        """Encode to packed RGB integer."""
        return (self.r << 16) | (self.g << 8) | self.b
