"""Test HA discovery config generation."""

from app.device.device import Device
from app.hass.discovery import device_availability, kelvin_to_mired, mired_to_kelvin
from app.hass.light import (
    build_light_discovery_config,
    build_light_state_payload,
)
from app.platform_api.models import (
    DeviceCapability,
    DeviceCapabilityKind,
    DeviceCapabilityState,
    DeviceParameters,
    DeviceType,
    EnumOption,
    HttpDeviceInfo,
    HttpDeviceState,
    IntegerRange,
)


class TestKelvinMiredConversion:
    def test_kelvin_to_mired(self) -> None:
        assert kelvin_to_mired(2000) == 500
        assert kelvin_to_mired(9000) == 111
        assert kelvin_to_mired(4000) == 250
        assert kelvin_to_mired(0) == 0

    def test_mired_to_kelvin(self) -> None:
        assert mired_to_kelvin(500) == 2000
        assert mired_to_kelvin(111) == 9009  # integer division
        assert mired_to_kelvin(250) == 4000
        assert mired_to_kelvin(0) == 0


def _make_light_device() -> Device:
    """Create a test light device with full capabilities."""
    caps = [
        DeviceCapability(
            kind=DeviceCapabilityKind.ON_OFF,
            instance="powerSwitch",
            parameters=DeviceParameters(
                data_type="ENUM",
                options=[
                    EnumOption(name="on", value=1),
                    EnumOption(name="off", value=0),
                ],
            ),
        ),
        DeviceCapability(
            kind=DeviceCapabilityKind.RANGE,
            instance="brightness",
            parameters=DeviceParameters(
                data_type="INTEGER",
                unit="unit.percent",
                range=IntegerRange(min=1, max=100, precision=1),
            ),
        ),
        DeviceCapability(
            kind=DeviceCapabilityKind.COLOR_SETTING,
            instance="colorRgb",
            parameters=DeviceParameters(
                data_type="INTEGER",
                range=IntegerRange(min=0, max=16777215, precision=1),
            ),
        ),
        DeviceCapability(
            kind=DeviceCapabilityKind.COLOR_SETTING,
            instance="colorTemperatureK",
            parameters=DeviceParameters(
                data_type="INTEGER",
                range=IntegerRange(min=2000, max=9000, precision=1),
            ),
        ),
    ]

    device = Device("H6601", "AA:BB:CC:DD:EE:FF:00:11")
    device.set_http_device_info(
        HttpDeviceInfo(
            sku="H6601",
            device="AA:BB:CC:DD:EE:FF:00:11",
            device_name="Test Light",
            device_type=DeviceType.LIGHT,
            capabilities=caps,
        )
    )
    return device


class TestLightDiscoveryConfig:
    def test_basic_config(self) -> None:
        device = _make_light_device()
        config = build_light_discovery_config(device)

        assert config["schema"] == "json"
        assert config["unique_id"] == "gv2mqtt-AABBCCDDEEFF0011"
        assert config["command_topic"] == "gv2mqtt/light/AABBCCDDEEFF0011/command"
        assert config["state_topic"] == "gv2mqtt/light/AABBCCDDEEFF0011/state"
        assert (
            config["availability"]
            == device_availability("AABBCCDDEEFF0011")["availability"]
        )
        assert config["brightness"] is True
        assert config["brightness_scale"] == 100
        assert "rgb" in config["supported_color_modes"]
        assert "color_temp" in config["supported_color_modes"]
        assert config["effect"] is True

    def test_mired_range(self) -> None:
        device = _make_light_device()
        config = build_light_discovery_config(device)

        # 9000K -> 111 mired (min_mireds)
        # 2000K -> 500 mired (max_mireds)
        assert config["min_mireds"] == 111
        assert config["max_mireds"] == 500

    def test_device_info(self) -> None:
        device = _make_light_device()
        config = build_light_discovery_config(device)

        dev_info = config["device"]
        assert dev_info["name"] == "Test Light"
        assert dev_info["manufacturer"] == "Govee"
        assert dev_info["model"] == "H6601"
        assert "gv2mqtt-AABBCCDDEEFF0011" in dev_info["identifiers"]
        assert dev_info["via_device"] == "gv2mqtt"

    def test_origin_info(self) -> None:
        device = _make_light_device()
        config = build_light_discovery_config(device)

        origin = config["origin"]
        assert origin["name"] == "govee2mqtt-py"
        assert "sw_version" in origin

    def test_with_effects(self) -> None:
        device = _make_light_device()
        effects = ["", "Rainbow", "Sunset", "Party"]
        config = build_light_discovery_config(device, effects)
        assert config["effect_list"] == effects


class TestLightStatePayload:
    def test_no_state_until_the_light_is_read(self) -> None:
        assert build_light_state_payload(_make_light_device()) is None

    def test_off_state(self) -> None:
        device = _make_light_device()
        off = DeviceCapabilityState(
            kind=DeviceCapabilityKind.ON_OFF,
            instance="powerSwitch",
            state={"value": 0},
        )
        device.set_http_device_state(
            HttpDeviceState(sku="H6601", device=device.id, capabilities=[off])
        )
        assert build_light_state_payload(device) == {"state": "OFF"}

    def test_on_rgb(self) -> None:
        device = _make_light_device()
        caps = [
            DeviceCapabilityState(
                kind=DeviceCapabilityKind.ON_OFF,
                instance="powerSwitch",
                state={"value": 1},
            ),
            DeviceCapabilityState(
                kind=DeviceCapabilityKind.RANGE,
                instance="brightness",
                state={"value": 80},
            ),
            DeviceCapabilityState(
                kind=DeviceCapabilityKind.COLOR_SETTING,
                instance="colorRgb",
                state={"value": (255 << 16) | (128 << 8) | 64},
            ),
            DeviceCapabilityState(
                kind=DeviceCapabilityKind.COLOR_SETTING,
                instance="colorTemperatureK",
                state={"value": 0},
            ),
        ]
        device.set_http_device_state(
            HttpDeviceState(
                sku="H6601",
                device="AA:BB:CC:DD:EE:FF:00:11",
                capabilities=caps,
            )
        )

        payload = build_light_state_payload(device)
        assert payload is not None
        assert payload["state"] == "ON"
        assert payload["color_mode"] == "rgb"
        assert payload["color"]["r"] == 255
        assert payload["color"]["g"] == 128
        assert payload["color"]["b"] == 64
        assert payload["brightness"] == 80

    def test_on_color_temp(self) -> None:
        device = _make_light_device()
        caps = [
            DeviceCapabilityState(
                kind=DeviceCapabilityKind.ON_OFF,
                instance="powerSwitch",
                state={"value": 1},
            ),
            DeviceCapabilityState(
                kind=DeviceCapabilityKind.RANGE,
                instance="brightness",
                state={"value": 50},
            ),
            DeviceCapabilityState(
                kind=DeviceCapabilityKind.COLOR_SETTING,
                instance="colorRgb",
                state={"value": 0},
            ),
            DeviceCapabilityState(
                kind=DeviceCapabilityKind.COLOR_SETTING,
                instance="colorTemperatureK",
                state={"value": 4000},
            ),
        ]
        device.set_http_device_state(
            HttpDeviceState(
                sku="H6601",
                device="AA:BB:CC:DD:EE:FF:00:11",
                capabilities=caps,
            )
        )

        payload = build_light_state_payload(device)
        assert payload is not None
        assert payload["state"] == "ON"
        assert payload["color_mode"] == "color_temp"
        assert payload["color_temp"] == 250  # 1000000/4000
        assert payload["brightness"] == 50
