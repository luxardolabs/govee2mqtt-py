"""Tests for switch, sensor, button, and select entity types."""

import pytest

from app.device.device import Device
from app.hass.button import build_request_data_button_config
from app.hass.discovery import device_availability
from app.hass.select import build_scene_select_config
from app.hass.sensor import (
    build_property_sensor_config,
    build_property_sensor_state,
    build_status_sensor_config,
    build_status_sensor_state,
)
from app.hass.switch import (
    build_switch_discovery_config,
    build_switch_state_payload,
    camel_case_to_display,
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
)


def _make_device(
    sku: str = "H7160",
    device_id: str = "AA:BB:CC:DD:EE:FF:00:11",
    name: str = "Test Device",
    device_type: DeviceType = DeviceType.LIGHT,
    capabilities: list[DeviceCapability] | None = None,
) -> Device:
    """Create a test device with the given capabilities."""
    caps = capabilities or [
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
    ]
    device = Device(sku, device_id)
    device.set_http_device_info(
        HttpDeviceInfo(
            sku=sku,
            device=device_id,
            device_name=name,
            device_type=device_type,
            capabilities=caps,
        )
    )
    return device


class TestCamelCaseToDisplay:
    def test_power_switch(self) -> None:
        assert camel_case_to_display("powerSwitch") == "Power Switch"

    def test_single_word(self) -> None:
        assert camel_case_to_display("brightness") == "Brightness"

    def test_multiple_words(self) -> None:
        assert camel_case_to_display("colorTemperatureK") == "Color Temperature K"

    def test_already_capitalized(self) -> None:
        assert camel_case_to_display("LED") == "Led"

    def test_gradient_toggle(self) -> None:
        assert camel_case_to_display("gradientToggle") == "Gradient Toggle"


class TestSwitchDiscoveryConfig:
    def test_basic_config(self) -> None:
        device = _make_device()
        config = build_switch_discovery_config(device, "gradientToggle")

        assert config["unique_id"] == "gv2mqtt-AABBCCDDEEFF0011-gradientToggle"
        assert config["name"] == "Gradient Toggle"
        assert (
            config["command_topic"]
            == "gv2mqtt/switch/AABBCCDDEEFF0011/command/gradientToggle"
        )
        assert (
            config["state_topic"]
            == "gv2mqtt/switch/AABBCCDDEEFF0011/state/gradientToggle"
        )
        assert (
            config["availability"]
            == device_availability("AABBCCDDEEFF0011")["availability"]
        )
        assert config["payload_on"] == "ON"
        assert config["payload_off"] == "OFF"

    def test_device_info(self) -> None:
        device = _make_device()
        config = build_switch_discovery_config(device, "nightLight")

        dev_info = config["device"]
        assert dev_info["name"] == "Test Device"
        assert dev_info["manufacturer"] == "Govee"
        assert dev_info["model"] == "H7160"

    def test_origin_info(self) -> None:
        device = _make_device()
        config = build_switch_discovery_config(device, "nightLight")
        assert config["origin"]["name"] == "govee2mqtt-py"
        assert "sw_version" in config["origin"]


class TestSwitchStatePayload:
    def test_on_state(self) -> None:
        device = _make_device()
        device.set_http_device_state(
            HttpDeviceState(
                sku="H7160",
                device="AA:BB:CC:DD:EE:FF:00:11",
                capabilities=[
                    DeviceCapabilityState(
                        kind=DeviceCapabilityKind.TOGGLE,
                        instance="gradientToggle",
                        state={"value": 1},
                    ),
                ],
            )
        )
        assert build_switch_state_payload(device, "gradientToggle") == "ON"

    def test_off_state(self) -> None:
        device = _make_device()
        device.set_http_device_state(
            HttpDeviceState(
                sku="H7160",
                device="AA:BB:CC:DD:EE:FF:00:11",
                capabilities=[
                    DeviceCapabilityState(
                        kind=DeviceCapabilityKind.TOGGLE,
                        instance="gradientToggle",
                        state={"value": 0},
                    ),
                ],
            )
        )
        assert build_switch_state_payload(device, "gradientToggle") == "OFF"

    def test_no_state(self) -> None:
        device = _make_device()
        # No http_device_state set
        assert build_switch_state_payload(device, "gradientToggle") is None

    @pytest.mark.parametrize("value", [None, ""])
    def test_a_switch_the_cloud_does_not_report(self, value: object) -> None:
        device = _make_device()
        cap = DeviceCapabilityState(
            kind=DeviceCapabilityKind.TOGGLE,
            instance="gradientToggle",
            state={"value": value},
        )
        device.set_http_device_state(
            HttpDeviceState(sku="H7160", device=device.id, capabilities=[cap])
        )
        assert build_switch_state_payload(device, "gradientToggle") is None
        assert build_switch_state_payload(device, "nightlightToggle") is None


class TestStatusSensorConfig:
    def test_basic_config(self) -> None:
        device = _make_device()
        config = build_status_sensor_config(device)

        assert config["unique_id"] == "sensor-AABBCCDDEEFF0011-gv2mqtt-status"
        assert config["name"] == "Status"
        assert (
            config["state_topic"]
            == "gv2mqtt/sensor/sensor-AABBCCDDEEFF0011-gv2mqtt-status/state"
        )
        assert config["entity_category"] == "diagnostic"
        assert config["availability_topic"] == "gv2mqtt/availability"
        assert config["payload_available"] == "online"

    def test_device_info(self) -> None:
        device = _make_device()
        config = build_status_sensor_config(device)
        assert config["device"]["name"] == "Test Device"

    def test_origin(self) -> None:
        device = _make_device()
        config = build_status_sensor_config(device)
        assert config["origin"]["name"] == "govee2mqtt-py"


class TestStatusSensorState:
    def test_available_with_state(self) -> None:
        device = _make_device()
        device.set_http_device_state(
            HttpDeviceState(
                sku="H7160",
                device="AA:BB:CC:DD:EE:FF:00:11",
                capabilities=[
                    DeviceCapabilityState(
                        kind=DeviceCapabilityKind.ON_OFF,
                        instance="powerSwitch",
                        state={"value": 1},
                    ),
                ],
            )
        )
        assert build_status_sensor_state(device) == "Available"

    def test_unavailable_no_state(self) -> None:
        device = _make_device()
        assert build_status_sensor_state(device) == "Unavailable"


class TestPropertySensorConfig:
    def test_temperature_sensor(self) -> None:
        device = _make_device()
        config = build_property_sensor_config(device, "sensorTemperature")

        assert config["unique_id"] == "gv2mqtt-AABBCCDDEEFF0011-sensorTemperature"
        assert config["name"] == "sensorTemperature"
        assert config["device_class"] == "temperature"
        assert config["unit_of_measurement"] == "\u00b0C"

    def test_humidity_sensor(self) -> None:
        device = _make_device()
        config = build_property_sensor_config(device, "sensorHumidity")

        assert config["device_class"] == "humidity"
        assert config["unit_of_measurement"] == "%"

    def test_unknown_property(self) -> None:
        device = _make_device()
        config = build_property_sensor_config(device, "somethingElse")

        # No device_class for unknown properties
        assert "device_class" not in config
        assert "unit_of_measurement" not in config

    def test_property_state(self) -> None:
        device = _make_device()
        device.set_http_device_state(
            HttpDeviceState(
                sku="H7160",
                device="AA:BB:CC:DD:EE:FF:00:11",
                capabilities=[
                    DeviceCapabilityState(
                        kind=DeviceCapabilityKind.PROPERTY,
                        instance="sensorTemperature",
                        state={"value": 23.5},
                    ),
                ],
            )
        )
        assert build_property_sensor_state(device, "sensorTemperature") == "23.5"

    def test_property_state_missing(self) -> None:
        device = _make_device()
        assert build_property_sensor_state(device, "sensorTemperature") == ""


class TestButtonConfig:
    def test_basic_config(self) -> None:
        device = _make_device()
        config = build_request_data_button_config(device)

        assert config["unique_id"] == "gv2mqtt-AABBCCDDEEFF0011-request-platform-data"
        assert config["name"] == "Request Platform API State"
        assert (
            config["command_topic"] == "gv2mqtt/AABBCCDDEEFF0011/request-platform-data"
        )
        assert config["entity_category"] == "diagnostic"
        assert config["availability_topic"] == "gv2mqtt/availability"
        assert config["payload_available"] == "online"

    def test_device_info(self) -> None:
        device = _make_device()
        config = build_request_data_button_config(device)
        assert config["device"]["name"] == "Test Device"
        assert config["device"]["model"] == "H7160"


class TestSceneSelectConfig:
    def test_basic_config(self) -> None:
        device = _make_device(device_type=DeviceType.AIR_PURIFIER)
        scenes = ["", "Sleep", "Auto", "Manual"]
        config = build_scene_select_config(device, scenes)

        assert config["unique_id"] == "gv2mqtt-AABBCCDDEEFF0011-mode-scene"
        assert config["name"] == "Scene"
        assert config["command_topic"] == "gv2mqtt/AABBCCDDEEFF0011/set-mode-scene"
        assert config["state_topic"] == "gv2mqtt/AABBCCDDEEFF0011/notify-mode-scene"
        # Empty string should be filtered out
        assert config["options"] == ["Sleep", "Auto", "Manual"]

    def test_no_empty_options(self) -> None:
        device = _make_device(device_type=DeviceType.HUMIDIFIER)
        scenes = ["Low", "Medium", "High"]
        config = build_scene_select_config(device, scenes)
        assert config["options"] == ["Low", "Medium", "High"]
