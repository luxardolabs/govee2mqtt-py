"""Test Device state merging and computed properties."""

import time

from app.device.device import Device
from app.device.state import DeviceColor
from app.lan_api.models import LanDevice, LanDeviceStatus
from app.platform_api.models import (
    DeviceCapabilityKind,
    DeviceCapabilityState,
    DeviceType,
    HttpDeviceInfo,
    HttpDeviceState,
)


class TestDeviceColor:
    def test_from_packed(self) -> None:
        color = DeviceColor.from_packed(16777215)  # 0xFFFFFF = white
        assert color.r == 255
        assert color.g == 255
        assert color.b == 255

    def test_from_packed_red(self) -> None:
        color = DeviceColor.from_packed(0xFF0000)
        assert color.r == 255
        assert color.g == 0
        assert color.b == 0

    def test_to_packed(self) -> None:
        color = DeviceColor(r=255, g=128, b=0)
        packed = color.to_packed()
        assert packed == (255 << 16) | (128 << 8) | 0

    def test_roundtrip(self) -> None:
        original = DeviceColor(r=42, g=128, b=255)
        packed = original.to_packed()
        decoded = DeviceColor.from_packed(packed)
        assert decoded == original

    def test_default(self) -> None:
        color = DeviceColor()
        assert color.r == 0
        assert color.g == 0
        assert color.b == 0


class TestDeviceName:
    def test_computed_name(self) -> None:
        device = Device("H6000", "AA:BB:CC:DD:EE:FF:42:2A")
        assert device.computed_name() == "H6000_422A"

    def test_computed_name_no_colons(self) -> None:
        device = Device("H6127", "cef142b0b354995f")
        assert device.computed_name() == "H6127_995F"

    def test_computed_name_short_id(self) -> None:
        device = Device("H6127", "ce")
        assert device.computed_name() == "H6127_CE"

    def test_name_from_http_info(self) -> None:
        device = Device("H6601", "AA:BB:CC:DD:EE:FF:00:11")
        device.set_http_device_info(
            HttpDeviceInfo(
                sku="H6601",
                device="AA:BB:CC:DD:EE:FF:00:11",
                device_name="Living Room Light",
                device_type=DeviceType.LIGHT,
                capabilities=[],
            )
        )
        assert device.name() == "Living Room Light"

    def test_name_fallback(self) -> None:
        device = Device("H6601", "AA:BB:CC:DD:EE:FF:00:11")
        # No http_device_info set
        assert device.name() == "H6601_0011"


class TestTopicSafeId:
    def test_removes_colons(self) -> None:
        device = Device("H6601", "AA:BB:CC:DD:EE:FF:00:11")
        assert device.topic_safe_id() == "AABBCCDDEEFF0011"

    def test_removes_spaces(self) -> None:
        device = Device("H6601", "AA BB CC")
        assert device.topic_safe_id() == "AABBCC"


class TestDeviceState:
    def _make_device_with_http_state(
        self,
        *,
        power: int = 1,
        brightness: int = 50,
        color_rgb: int = 0xFF0000,
        kelvin: int = 0,
        online: bool = True,
    ) -> Device:
        device = Device("H6601", "AA:BB:CC:DD:EE:FF:00:11")
        device.set_http_device_info(
            HttpDeviceInfo(
                sku="H6601",
                device="AA:BB:CC:DD:EE:FF:00:11",
                device_name="Test Light",
                device_type=DeviceType.LIGHT,
                capabilities=[],
            )
        )
        caps = [
            DeviceCapabilityState(
                kind=DeviceCapabilityKind.ONLINE,
                instance="online",
                state={"value": online},
            ),
            DeviceCapabilityState(
                kind=DeviceCapabilityKind.ON_OFF,
                instance="powerSwitch",
                state={"value": power},
            ),
            DeviceCapabilityState(
                kind=DeviceCapabilityKind.RANGE,
                instance="brightness",
                state={"value": brightness},
            ),
            DeviceCapabilityState(
                kind=DeviceCapabilityKind.COLOR_SETTING,
                instance="colorRgb",
                state={"value": color_rgb},
            ),
            DeviceCapabilityState(
                kind=DeviceCapabilityKind.COLOR_SETTING,
                instance="colorTemperatureK",
                state={"value": kelvin},
            ),
        ]
        device.set_http_device_state(
            HttpDeviceState(
                sku="H6601", device="AA:BB:CC:DD:EE:FF:00:11", capabilities=caps
            )
        )
        return device

    def test_device_on_rgb(self) -> None:
        device = self._make_device_with_http_state(
            power=1, brightness=75, color_rgb=0x00FF00, kelvin=0
        )
        state = device.device_state()
        assert state is not None
        assert state.on is True
        assert state.light_on is True
        assert state.brightness == 75
        assert state.color.r == 0
        assert state.color.g == 255
        assert state.color.b == 0
        assert state.kelvin == 0
        assert state.source == "PLATFORM API"

    def test_device_off(self) -> None:
        device = self._make_device_with_http_state(power=0)
        state = device.device_state()
        assert state is not None
        assert state.on is False
        assert state.light_on is False

    def test_device_color_temp(self) -> None:
        device = self._make_device_with_http_state(kelvin=4000)
        state = device.device_state()
        assert state is not None
        assert state.kelvin == 4000

    def test_no_state(self) -> None:
        device = Device("H6601", "AA:BB:CC:DD:EE:FF:00:11")
        assert device.device_state() is None


class TestLanDeviceState:
    def test_lan_status_produces_state(self) -> None:
        device = Device("H6072", "AA:BB:CC:DD:EE:FF:00:11")
        device.set_lan_device(
            LanDevice(ip="10.10.7.54", device="AA:BB:CC:DD:EE:FF:00:11", sku="H6072")
        )
        device.set_lan_device_status(
            LanDeviceStatus(
                on=True,
                brightness=80,
                color=DeviceColor(r=255, g=0, b=0),
                color_temperature_kelvin=0,
            )
        )
        state = device.device_state()
        assert state is not None
        assert state.source == "LAN"
        assert state.on is True
        assert state.brightness == 80
        assert state.color.r == 255
        assert state.online is True  # LAN implies online

    def test_lan_status_off(self) -> None:
        device = Device("H6072", "AA:BB:CC:DD:EE:FF:00:11")
        device.set_lan_device(
            LanDevice(ip="10.10.7.54", device="AA:BB:CC:DD:EE:FF:00:11", sku="H6072")
        )
        device.set_lan_device_status(
            LanDeviceStatus(
                on=False,
                brightness=0,
                color=DeviceColor(),
                color_temperature_kelvin=0,
            )
        )
        state = device.device_state()
        assert state is not None
        assert state.on is False
        assert state.light_on is False

    def test_has_lan(self) -> None:
        device = Device("H6072", "AA:BB:CC:DD:EE:FF:00:11")
        assert device.has_lan is False
        device.set_lan_device(
            LanDevice(ip="10.10.7.54", device="AA:BB:CC:DD:EE:FF:00:11", sku="H6072")
        )
        assert device.has_lan is True

    def test_set_lan_status_returns_changed(self) -> None:
        device = Device("H6072", "AA:BB:CC:DD:EE:FF:00:11")
        status1 = LanDeviceStatus(
            on=True,
            brightness=50,
            color=DeviceColor(r=100, g=100, b=100),
            color_temperature_kelvin=0,
        )
        # First set always returns True
        assert device.set_lan_device_status(status1) is True
        # Same state returns False
        status2 = LanDeviceStatus(
            on=True,
            brightness=50,
            color=DeviceColor(r=100, g=100, b=100),
            color_temperature_kelvin=0,
        )
        assert device.set_lan_device_status(status2) is False
        # Different state returns True
        status3 = LanDeviceStatus(
            on=True,
            brightness=75,
            color=DeviceColor(r=100, g=100, b=100),
            color_temperature_kelvin=0,
        )
        assert device.set_lan_device_status(status3) is True


class TestMultiSourceMerge:
    """Test that device_state() picks the most recently updated source."""

    def _make_device_with_both_sources(self) -> Device:
        device = Device("H6072", "AA:BB:CC:DD:EE:FF:00:11")
        device.set_http_device_info(
            HttpDeviceInfo(
                sku="H6072",
                device="AA:BB:CC:DD:EE:FF:00:11",
                device_name="Floor Lamp",
                device_type=DeviceType.LIGHT,
                capabilities=[],
            )
        )
        device.set_lan_device(
            LanDevice(ip="10.10.7.54", device="AA:BB:CC:DD:EE:FF:00:11", sku="H6072")
        )
        return device

    def test_lan_wins_when_newer(self) -> None:
        device = self._make_device_with_both_sources()

        # Set HTTP state first (older)
        caps = [
            DeviceCapabilityState(
                kind=DeviceCapabilityKind.ON_OFF,
                instance="powerSwitch",
                state={"value": 1},
            ),
            DeviceCapabilityState(
                kind=DeviceCapabilityKind.RANGE,
                instance="brightness",
                state={"value": 30},
            ),
            DeviceCapabilityState(
                kind=DeviceCapabilityKind.COLOR_SETTING,
                instance="colorRgb",
                state={"value": 0x0000FF},
            ),
            DeviceCapabilityState(
                kind=DeviceCapabilityKind.COLOR_SETTING,
                instance="colorTemperatureK",
                state={"value": 0},
            ),
        ]
        device.set_http_device_state(
            HttpDeviceState(
                sku="H6072", device="AA:BB:CC:DD:EE:FF:00:11", capabilities=caps
            )
        )

        # Small delay so LAN timestamp is definitively later
        time.sleep(0.01)

        # Set LAN state (newer)
        device.set_lan_device_status(
            LanDeviceStatus(
                on=True,
                brightness=80,
                color=DeviceColor(r=255, g=0, b=0),
                color_temperature_kelvin=0,
            )
        )

        state = device.device_state()
        assert state is not None
        assert state.source == "LAN"
        assert state.brightness == 80

    def test_http_wins_when_newer(self) -> None:
        device = self._make_device_with_both_sources()

        # Set LAN state first (older)
        device.set_lan_device_status(
            LanDeviceStatus(
                on=True,
                brightness=50,
                color=DeviceColor(r=0, g=255, b=0),
                color_temperature_kelvin=0,
            )
        )

        time.sleep(0.01)

        # Set HTTP state (newer)
        caps = [
            DeviceCapabilityState(
                kind=DeviceCapabilityKind.ON_OFF,
                instance="powerSwitch",
                state={"value": 0},
            ),
            DeviceCapabilityState(
                kind=DeviceCapabilityKind.RANGE,
                instance="brightness",
                state={"value": 100},
            ),
            DeviceCapabilityState(
                kind=DeviceCapabilityKind.COLOR_SETTING,
                instance="colorRgb",
                state={"value": 0},
            ),
            DeviceCapabilityState(
                kind=DeviceCapabilityKind.COLOR_SETTING,
                instance="colorTemperatureK",
                state={"value": 0},
            ),
        ]
        device.set_http_device_state(
            HttpDeviceState(
                sku="H6072", device="AA:BB:CC:DD:EE:FF:00:11", capabilities=caps
            )
        )

        state = device.device_state()
        assert state is not None
        assert state.source == "PLATFORM API"
        assert state.on is False

    def test_lan_only_device(self) -> None:
        """Device with LAN but no HTTP info still produces state."""
        device = Device("H6072", "AA:BB:CC:DD:EE:FF:00:11")
        device.set_lan_device(
            LanDevice(ip="10.10.7.54", device="AA:BB:CC:DD:EE:FF:00:11", sku="H6072")
        )
        device.set_lan_device_status(
            LanDeviceStatus(
                on=True,
                brightness=100,
                color=DeviceColor(r=255, g=255, b=255),
                color_temperature_kelvin=6500,
            )
        )
        state = device.device_state()
        assert state is not None
        assert state.source == "LAN"
        assert state.kelvin == 6500


class TestActiveScene:
    def test_set_and_get_scene(self) -> None:
        device = Device("H6601", "AA:BB:CC:DD:EE:FF:00:11")
        device.set_active_scene("Rainbow")
        # Without a state source, scene should still be tracked
        assert device._active_scene is not None
        assert device._active_scene.name == "Rainbow"

    def test_clear_scene(self) -> None:
        device = Device("H6601", "AA:BB:CC:DD:EE:FF:00:11")
        device.set_active_scene("Rainbow")
        device.set_active_scene(None)
        assert device._active_scene is None
