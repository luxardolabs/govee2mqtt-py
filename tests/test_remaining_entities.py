"""Tests for number, humidifier, temperature, segment, preset button, work mode select,
segment brightness, and temperature scale entities."""

import json
from pathlib import Path

import pytest

from app.device.device import Device
from app.hass.button import build_work_mode_preset_button_config
from app.hass.humidifier import (
    build_humidifier_discovery_config,
    build_humidifier_state_payload,
    build_humidifier_target_payload,
    get_humidity_range,
)
from app.hass.light import (
    build_segment_light_discovery_config,
    get_segment_brightness_range,
    get_segment_range,
)
from app.hass.number import (
    build_number_discovery_config,
    build_number_state_payload,
)
from app.hass.select import (
    build_work_mode_select_config,
    build_work_mode_select_state,
)
from app.hass.sensor import build_property_sensor_config
from app.hass.temperature import (
    build_temperature_number_config,
    build_temperature_state_payload,
    parse_temperature_constraints,
)
from app.platform_api.models import (
    ArraySize,
    DeviceCapability,
    DeviceCapabilityKind,
    DeviceCapabilityState,
    DeviceParameters,
    DeviceType,
    ElementRange,
    EnumOption,
    HttpDeviceInfo,
    HttpDeviceState,
    IntegerRange,
    StructField,
)

TEST_DATA = Path(__file__).parent / "test_data"


def _make_device(
    sku: str = "H7160",
    device_id: str = "AA:BB:CC:DD:EE:FF:00:11",
    name: str = "Test Device",
    device_type: DeviceType = DeviceType.LIGHT,
    capabilities: list[DeviceCapability] | None = None,
) -> Device:
    """Create a test device with the given capabilities."""
    caps = capabilities or []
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


# ==================================================================
# Number entity tests
# ==================================================================


class TestNumberDiscoveryConfig:
    def test_basic_config(self) -> None:
        device = _make_device()
        config = build_number_discovery_config(
            device,
            "Manual: Mist Level",
            "Manual",
            1,
            (1, 9),
        )
        assert config["unique_id"] == "gv2mqtt-AABBCCDDEEFF0011-number-Manual"
        assert config["name"] == "Manual: Mist Level"
        assert config["min"] == 1.0
        assert config["max"] == 9.0
        assert config["step"] == 1.0

    def test_command_topic(self) -> None:
        device = _make_device()
        config = build_number_discovery_config(
            device,
            "FanSpeed",
            "FanSpeed",
            1,
            (1, 8),
        )
        assert (
            config["command_topic"]
            == "gv2mqtt/number/AABBCCDDEEFF0011/command/FanSpeed/1"
        )

    def test_state_topic(self) -> None:
        device = _make_device()
        config = build_number_discovery_config(
            device,
            "FanSpeed",
            "FanSpeed",
            1,
            (1, 8),
        )
        assert config["state_topic"] == "gv2mqtt/number/AABBCCDDEEFF0011/state/FanSpeed"

    def test_device_info(self) -> None:
        device = _make_device()
        config = build_number_discovery_config(
            device,
            "Test",
            "Test",
            1,
            (0, 100),
        )
        assert config["device"]["name"] == "Test Device"
        assert config["device"]["model"] == "H7160"

    def test_origin(self) -> None:
        device = _make_device()
        config = build_number_discovery_config(
            device,
            "Test",
            "Test",
            1,
            (0, 100),
        )
        assert config["origin"]["name"] == "govee2mqtt-py"


class TestNumberStatePayload:
    def test_matching_mode(self) -> None:
        device = _make_device()
        device.set_http_device_state(
            HttpDeviceState(
                sku="H7160",
                device="AA:BB:CC:DD:EE:FF:00:11",
                capabilities=[
                    DeviceCapabilityState(
                        kind=DeviceCapabilityKind.WORK_MODE,
                        instance="workMode",
                        state={"value": {"workMode": 1, "modeValue": 5}},
                    ),
                ],
            )
        )
        result = build_number_state_payload(device, "Manual", 1)
        assert result == "5"

    def test_non_matching_mode(self) -> None:
        device = _make_device()
        device.set_http_device_state(
            HttpDeviceState(
                sku="H7160",
                device="AA:BB:CC:DD:EE:FF:00:11",
                capabilities=[
                    DeviceCapabilityState(
                        kind=DeviceCapabilityKind.WORK_MODE,
                        instance="workMode",
                        state={"value": {"workMode": 3, "modeValue": 50}},
                    ),
                ],
            )
        )
        result = build_number_state_payload(device, "Manual", 1)
        assert result is None

    def test_no_state(self) -> None:
        device = _make_device()
        result = build_number_state_payload(device, "Manual", 1)
        assert result is None


# ==================================================================
# Humidifier entity tests
# ==================================================================


class TestHumidifierDiscoveryConfig:
    def test_humidifier_config(self) -> None:
        device = _make_device(device_type=DeviceType.HUMIDIFIER)
        config = build_humidifier_discovery_config(
            device,
            ["Auto", "Manual", "Sleep"],
            30,
            80,
        )
        assert config["unique_id"] == "gv2mqtt-AABBCCDDEEFF0011-humidifier"
        assert config["device_class"] == "humidifier"
        assert config["modes"] == ["Auto", "Manual", "Sleep"]
        assert config["min_humidity"] == 30
        assert config["max_humidity"] == 80

    @pytest.mark.parametrize("modes", [["Auto"], []], ids=["control", "no-modes"])
    def test_mode_topics_come_only_with_modes(self, modes: list[str]) -> None:
        """Home Assistant refuses the entity otherwise, and it does not appear at all."""
        device = _make_device(device_type=DeviceType.HUMIDIFIER)
        config = build_humidifier_discovery_config(device, modes, None, None)
        sent = {"modes", "mode_command_topic", "mode_state_topic"} & set(config)
        assert len(sent) == (3 if modes else 0)

    def test_dehumidifier_device_class(self) -> None:
        device = _make_device(device_type=DeviceType.DEHUMIDIFIER)
        config = build_humidifier_discovery_config(device, [], None, None)
        assert config["device_class"] == "dehumidifier"

    def test_command_topic_reuses_power_switch(self) -> None:
        device = _make_device(device_type=DeviceType.HUMIDIFIER)
        config = build_humidifier_discovery_config(device, [], None, None)
        assert (
            config["command_topic"]
            == "gv2mqtt/switch/AABBCCDDEEFF0011/command/powerSwitch"
        )

    def test_target_humidity_topics(self) -> None:
        device = _make_device(device_type=DeviceType.HUMIDIFIER)
        config = build_humidifier_discovery_config(device, [], None, None)
        assert (
            config["target_humidity_command_topic"]
            == "gv2mqtt/humidifier/AABBCCDDEEFF0011/set-target"
        )
        assert (
            config["target_humidity_state_topic"]
            == "gv2mqtt/humidifier/AABBCCDDEEFF0011/notify-target"
        )

    def test_mode_topics(self) -> None:
        device = _make_device(device_type=DeviceType.HUMIDIFIER)
        config = build_humidifier_discovery_config(device, ["Auto"], None, None)
        assert (
            config["mode_command_topic"]
            == "gv2mqtt/humidifier/AABBCCDDEEFF0011/set-mode"
        )
        assert (
            config["mode_state_topic"]
            == "gv2mqtt/humidifier/AABBCCDDEEFF0011/notify-mode"
        )

    def test_no_modes_omitted(self) -> None:
        device = _make_device(device_type=DeviceType.HUMIDIFIER)
        config = build_humidifier_discovery_config(device, [], None, None)
        assert "modes" not in config


class TestHumidifierStatePayload:
    def test_on_state(self) -> None:
        device = _make_device(device_type=DeviceType.HUMIDIFIER)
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
        assert build_humidifier_state_payload(device) == "ON"

    def test_off_state(self) -> None:
        device = _make_device(device_type=DeviceType.HUMIDIFIER)
        device.set_http_device_state(
            HttpDeviceState(
                sku="H7160",
                device="AA:BB:CC:DD:EE:FF:00:11",
                capabilities=[
                    DeviceCapabilityState(
                        kind=DeviceCapabilityKind.ON_OFF,
                        instance="powerSwitch",
                        state={"value": 0},
                    ),
                ],
            )
        )
        assert build_humidifier_state_payload(device) == "OFF"

    def test_no_state(self) -> None:
        device = _make_device(device_type=DeviceType.HUMIDIFIER)
        assert build_humidifier_state_payload(device) == "OFF"


class TestHumidifierTargetPayload:
    def test_explicit_target(self) -> None:
        device = _make_device(device_type=DeviceType.HUMIDIFIER)
        device.target_humidity_percent = 55
        assert build_humidifier_target_payload(device) == "55"

    def test_fallback_to_min(self) -> None:
        device = _make_device(device_type=DeviceType.HUMIDIFIER)
        assert build_humidifier_target_payload(device, 30) == "30"

    def test_from_capability_state(self) -> None:
        device = _make_device(device_type=DeviceType.HUMIDIFIER)
        device.set_http_device_state(
            HttpDeviceState(
                sku="H7160",
                device="AA:BB:CC:DD:EE:FF:00:11",
                capabilities=[
                    DeviceCapabilityState(
                        kind=DeviceCapabilityKind.RANGE,
                        instance="humidity",
                        state={"value": 60},
                    ),
                ],
            )
        )
        assert build_humidifier_target_payload(device) == "60"


class TestHumidityRange:
    def test_range_from_capability(self) -> None:
        device = _make_device(
            device_type=DeviceType.HUMIDIFIER,
            capabilities=[
                DeviceCapability(
                    kind=DeviceCapabilityKind.RANGE,
                    instance="humidity",
                    parameters=DeviceParameters(
                        data_type="INTEGER",
                        unit="unit.percent",
                        range=IntegerRange(min=30, max=80, precision=1),
                    ),
                ),
            ],
        )
        min_h, max_h = get_humidity_range(device)
        assert min_h == 30
        assert max_h == 80

    def test_no_humidity_cap(self) -> None:
        device = _make_device(device_type=DeviceType.HUMIDIFIER)
        min_h, max_h = get_humidity_range(device)
        assert min_h is None
        assert max_h is None


# ==================================================================
# Temperature entity tests
# ==================================================================


class TestTemperatureConstraints:
    def test_parse_celsius(self) -> None:
        cap = DeviceCapability(
            kind=DeviceCapabilityKind.TEMPERATURE_SETTING,
            instance="targetTemperature",
            parameters=DeviceParameters(
                data_type="STRUCT",
                fields=[
                    StructField(
                        field_name="temperature",
                        data_type="INTEGER",
                        range=IntegerRange(min=40, max=100, precision=1),
                    ),
                    StructField(
                        field_name="unit",
                        data_type="ENUM",
                        default_value="Celsius",
                    ),
                ],
            ),
        )
        result = parse_temperature_constraints(cap)
        assert result is not None
        min_t, max_t, unit = result
        assert min_t == 40
        assert max_t == 100
        assert unit == "C"

    def test_parse_fahrenheit(self) -> None:
        cap = DeviceCapability(
            kind=DeviceCapabilityKind.TEMPERATURE_SETTING,
            instance="targetTemperature",
            parameters=DeviceParameters(
                data_type="STRUCT",
                fields=[
                    StructField(
                        field_name="temperature",
                        data_type="INTEGER",
                        range=IntegerRange(min=100, max=212, precision=1),
                    ),
                    StructField(
                        field_name="unit",
                        data_type="ENUM",
                        default_value="Fahrenheit",
                    ),
                ],
            ),
        )
        result = parse_temperature_constraints(cap)
        assert result is not None
        _, _, unit = result
        assert unit == "F"

    def test_no_temperature_field(self) -> None:
        cap = DeviceCapability(
            kind=DeviceCapabilityKind.TEMPERATURE_SETTING,
            instance="targetTemperature",
            parameters=DeviceParameters(
                data_type="STRUCT",
                fields=[
                    StructField(
                        field_name="unit",
                        data_type="ENUM",
                        default_value="Celsius",
                    ),
                ],
            ),
        )
        assert parse_temperature_constraints(cap) is None


class TestTemperatureDiscoveryConfig:
    def test_basic_config(self) -> None:
        device = _make_device(device_type=DeviceType.HEATER)
        config = build_temperature_number_config(
            device,
            "targetTemperature",
            40,
            100,
            "C",
        )
        assert (
            config["unique_id"]
            == "gv2mqtt-AABBCCDDEEFF0011-temperature-targetTemperature"
        )
        assert config["name"] == "Target Temperature"
        assert config["device_class"] == "temperature"
        assert config["unit_of_measurement"] == "\u00b0C"
        assert config["min"] == 40.0
        assert config["max"] == 100.0
        assert config["icon"] == "mdi:thermometer"

    def test_fahrenheit_unit(self) -> None:
        device = _make_device(device_type=DeviceType.HEATER)
        config = build_temperature_number_config(
            device,
            "targetTemperature",
            100,
            212,
            "F",
        )
        assert config["unit_of_measurement"] == "\u00b0F"

    def test_command_topic(self) -> None:
        device = _make_device(device_type=DeviceType.HEATER)
        config = build_temperature_number_config(
            device,
            "targetTemperature",
            40,
            100,
            "C",
        )
        assert (
            config["command_topic"]
            == "gv2mqtt/AABBCCDDEEFF0011/set-temperature/targetTemperature/C"
        )

    def test_state_topic(self) -> None:
        device = _make_device(device_type=DeviceType.HEATER)
        config = build_temperature_number_config(
            device,
            "targetTemperature",
            40,
            100,
            "C",
        )
        assert (
            config["state_topic"] == "gv2mqtt/AABBCCDDEEFF0011/advise-set-temperature"
        )


class TestTemperatureStatePayload:
    def test_from_dict_state(self) -> None:
        device = _make_device(device_type=DeviceType.HEATER)
        device.set_http_device_state(
            HttpDeviceState(
                sku="H7160",
                device="AA:BB:CC:DD:EE:FF:00:11",
                capabilities=[
                    DeviceCapabilityState(
                        kind=DeviceCapabilityKind.TEMPERATURE_SETTING,
                        instance="targetTemperature",
                        state={"value": {"targetTemperature": 72}},
                    ),
                ],
            )
        )
        result = build_temperature_state_payload(device, "targetTemperature", "F")
        assert result == "72"

    def test_reported_unit_is_converted_to_the_entity_unit(self) -> None:
        device = _make_device(device_type=DeviceType.HEATER)
        device.set_http_device_state(
            HttpDeviceState(
                sku="H7160",
                device="AA:BB:CC:DD:EE:FF:00:11",
                capabilities=[
                    DeviceCapabilityState(
                        kind=DeviceCapabilityKind.TEMPERATURE_SETTING,
                        instance="targetTemperature",
                        state={"value": {"targetTemperature": 22, "unit": "Celsius"}},
                    ),
                ],
            )
        )
        assert build_temperature_state_payload(device, "targetTemperature", "F") == "72"
        assert build_temperature_state_payload(device, "targetTemperature", "C") == "22"

    def test_no_state(self) -> None:
        device = _make_device(device_type=DeviceType.HEATER)
        result = build_temperature_state_payload(device, "targetTemperature", "C")
        assert result is None


# ==================================================================
# Segment entity tests
# ==================================================================


class TestSegmentRange:
    def test_detect_segments(self) -> None:
        """Test segment detection from list_devices.json."""
        data = json.loads((TEST_DATA / "list_devices.json").read_text())
        devices = data["data"]
        # Find a device with segmentedColorRgb
        for dev_data in devices:
            info = HttpDeviceInfo.model_validate(dev_data)
            device = Device(info.sku, info.device)
            device.set_http_device_info(info)
            seg_range = get_segment_range(device)
            if seg_range is not None:
                assert len(seg_range) > 0
                assert seg_range.start >= 0
                return
        # At least one device in the fixture should have segments
        pytest.fail("No segmented device found in test data")

    def test_no_segments(self) -> None:
        device = _make_device()
        assert get_segment_range(device) is None

    def test_segment_from_capability(self) -> None:
        """Test segment range from a hand-crafted capability."""
        device = _make_device(
            capabilities=[
                DeviceCapability(
                    kind=DeviceCapabilityKind.SEGMENT_COLOR_SETTING,
                    instance="segmentedColorRgb",
                    parameters=DeviceParameters(
                        data_type="STRUCT",
                        fields=[
                            StructField(
                                field_name="segment",
                                data_type="Array",
                                size=ArraySize(min=0, max=14),
                                element_range=ElementRange(min=0, max=14),
                            ),
                            StructField(
                                field_name="rgb",
                                data_type="INTEGER",
                                range=IntegerRange(min=0, max=16777215, precision=1),
                            ),
                        ],
                    ),
                ),
            ],
        )
        seg_range = get_segment_range(device)
        assert seg_range is not None
        assert list(seg_range) == list(range(15))


class TestSegmentLightConfig:
    def test_basic_config(self) -> None:
        device = _make_device()
        config = build_segment_light_discovery_config(device, 0)

        assert config["unique_id"] == "gv2mqtt-AABBCCDDEEFF0011-0"
        assert config["name"] == "Segment 001"
        assert config["optimistic"] is True
        assert config["supported_color_modes"] == ["rgb"]
        assert config["brightness"] is True

    def test_no_effects(self) -> None:
        device = _make_device()
        config = build_segment_light_discovery_config(device, 5)
        assert "effect" not in config
        assert "effect_list" not in config

    def test_segment_command_topic(self) -> None:
        device = _make_device()
        config = build_segment_light_discovery_config(device, 3)
        assert config["command_topic"] == "gv2mqtt/light/AABBCCDDEEFF0011/command/3"

    def test_segment_state_topic(self) -> None:
        device = _make_device()
        config = build_segment_light_discovery_config(device, 3)
        assert config["state_topic"] == "gv2mqtt/light/AABBCCDDEEFF0011/state/3"

    def test_higher_segment_numbering(self) -> None:
        device = _make_device()
        config = build_segment_light_discovery_config(device, 14)
        assert config["name"] == "Segment 015"
        assert config["unique_id"] == "gv2mqtt-AABBCCDDEEFF0011-14"

    def test_device_info(self) -> None:
        device = _make_device()
        config = build_segment_light_discovery_config(device, 0)
        assert config["device"]["name"] == "Test Device"
        assert config["device"]["model"] == "H7160"


# ==================================================================
# Work mode select entity tests
# ==================================================================


class TestWorkModeSelectConfig:
    def test_basic_config(self) -> None:
        device = _make_device(device_type=DeviceType.HUMIDIFIER)
        config = build_work_mode_select_config(device, ["Auto", "Manual", "Sleep"])

        assert config["unique_id"] == "gv2mqtt-AABBCCDDEEFF0011-workMode"
        assert config["name"] == "Mode"
        assert config["options"] == ["Auto", "Manual", "Sleep"]

    def test_topics(self) -> None:
        device = _make_device()
        config = build_work_mode_select_config(device, ["Low", "High"])

        assert config["command_topic"] == "gv2mqtt/AABBCCDDEEFF0011/set-work-mode"
        assert config["state_topic"] == "gv2mqtt/AABBCCDDEEFF0011/notify-work-mode"

    def test_device_info(self) -> None:
        device = _make_device()
        config = build_work_mode_select_config(device, ["Mode1"])
        assert config["device"]["name"] == "Test Device"


class TestWorkModeSelectState:
    def _make_wm_device(self) -> Device:
        """Create a device with workMode capability and matching state."""
        cap = DeviceCapability(
            kind=DeviceCapabilityKind.WORK_MODE,
            instance="workMode",
            parameters=DeviceParameters(
                data_type="STRUCT",
                fields=[
                    StructField(
                        field_name="workMode",
                        data_type="ENUM",
                        options=[
                            EnumOption(name="Manual", value=1),
                            EnumOption(name="Auto", value=3),
                        ],
                    ),
                    StructField(field_name="modeValue", data_type="ENUM"),
                ],
            ),
        )
        device = _make_device(
            device_type=DeviceType.HUMIDIFIER,
            capabilities=[cap],
        )
        return device

    def test_state_from_capability(self) -> None:
        device = self._make_wm_device()
        device.set_http_device_state(
            HttpDeviceState(
                sku="H7160",
                device="AA:BB:CC:DD:EE:FF:00:11",
                capabilities=[
                    DeviceCapabilityState(
                        kind=DeviceCapabilityKind.WORK_MODE,
                        instance="workMode",
                        state={"value": {"workMode": 3, "modeValue": 50}},
                    ),
                ],
            )
        )
        assert build_work_mode_select_state(device) == "Auto"

    def test_no_state(self) -> None:
        device = self._make_wm_device()
        assert build_work_mode_select_state(device) == ""


# ==================================================================
# Preset button tests
# ==================================================================


class TestPresetButtonConfig:
    def test_basic_config(self) -> None:
        device = _make_device()
        config = build_work_mode_preset_button_config(
            device,
            "Activate Mode: Auto",
            "Auto",
            3,
            0,
        )
        assert config["unique_id"] == "gv2mqtt-AABBCCDDEEFF0011-preset-Auto-3-0"
        assert config["name"] == "Activate Mode: Auto"
        assert config["payload_press"] == "0"

    def test_command_topic_reuses_number(self) -> None:
        device = _make_device()
        config = build_work_mode_preset_button_config(
            device,
            "Test",
            "Sleep",
            5,
            0,
        )
        assert (
            config["command_topic"] == "gv2mqtt/number/AABBCCDDEEFF0011/command/Sleep/5"
        )

    def test_preset_with_value(self) -> None:
        device = _make_device()
        config = build_work_mode_preset_button_config(
            device,
            "Activate Normal Preset 2",
            "Normal",
            1,
            2,
        )
        assert config["payload_press"] == "2"
        assert config["unique_id"] == "gv2mqtt-AABBCCDDEEFF0011-preset-Normal-1-2"

    def test_device_info(self) -> None:
        device = _make_device()
        config = build_work_mode_preset_button_config(
            device,
            "Test",
            "Auto",
            3,
            0,
        )
        assert config["device"]["name"] == "Test Device"
        assert "origin" in config


# ==================================================================
# Segment brightness range tests
# ==================================================================


class TestSegmentBrightnessRange:
    def test_detect_brightness_range(self) -> None:
        device = _make_device(
            capabilities=[
                DeviceCapability(
                    kind=DeviceCapabilityKind.SEGMENT_COLOR_SETTING,
                    instance="segmentedBrightness",
                    parameters=DeviceParameters(
                        data_type="STRUCT",
                        fields=[
                            StructField(
                                field_name="segment",
                                data_type="Array",
                            ),
                            StructField(
                                field_name="brightness",
                                data_type="INTEGER",
                                range=IntegerRange(min=0, max=100, precision=1),
                            ),
                        ],
                    ),
                ),
            ],
        )
        result = get_segment_brightness_range(device)
        assert result == (0, 100)

    def test_no_brightness_cap(self) -> None:
        device = _make_device()
        assert get_segment_brightness_range(device) is None


# ==================================================================
# Temperature scale preference tests
# ==================================================================


class TestTemperatureScalePreference:
    def test_celsius_sensor(self) -> None:
        device = _make_device()
        config = build_property_sensor_config(device, "sensorTemperature", "C")
        assert config["unit_of_measurement"] == "\u00b0C"

    def test_fahrenheit_sensor(self) -> None:
        device = _make_device()
        config = build_property_sensor_config(device, "sensorTemperature", "F")
        assert config["unit_of_measurement"] == "\u00b0F"

    def test_humidity_unaffected(self) -> None:
        device = _make_device()
        config = build_property_sensor_config(device, "sensorHumidity", "F")
        assert config["unit_of_measurement"] == "%"

    def test_default_is_celsius(self) -> None:
        device = _make_device()
        config = build_property_sensor_config(device, "sensorTemperature")
        assert config["unit_of_measurement"] == "\u00b0C"
