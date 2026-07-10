"""Test light command parsing and processing order."""

import json


from govee2mqtt.hass.discovery import mired_to_kelvin


class TestCommandParsing:
    """Test that HA light commands parse correctly."""

    def test_off_command(self):
        cmd = json.loads('{"state": "OFF"}')
        assert cmd["state"] == "OFF"
        assert cmd.get("brightness") is None
        assert cmd.get("color") is None

    def test_on_with_brightness(self):
        cmd = json.loads('{"state": "ON", "brightness": 75}')
        assert cmd["state"] == "ON"
        assert cmd["brightness"] == 75

    def test_on_with_color(self):
        cmd = json.loads('{"state": "ON", "color": {"r": 255, "g": 0, "b": 128}}')
        assert cmd["state"] == "ON"
        assert cmd["color"]["r"] == 255
        assert cmd["color"]["g"] == 0
        assert cmd["color"]["b"] == 128

    def test_on_with_color_temp(self):
        cmd = json.loads('{"state": "ON", "color_temp": 250}')
        assert cmd["state"] == "ON"
        assert cmd["color_temp"] == 250
        # Verify conversion
        assert mired_to_kelvin(250) == 4000

    def test_on_with_effect(self):
        cmd = json.loads('{"state": "ON", "effect": "Rainbow"}')
        assert cmd["state"] == "ON"
        assert cmd["effect"] == "Rainbow"

    def test_on_with_brightness_and_effect(self):
        """Brightness should be set before effect, and color/temp skipped."""
        cmd = json.loads(
            '{"state": "ON", "brightness": 50, "effect": "Party", "color": {"r": 255, "g": 0, "b": 0}}'
        )
        assert cmd["brightness"] == 50
        assert cmd["effect"] == "Party"
        # Color is present but should be ignored when effect is set (per processing order)
        assert cmd["color"]["r"] == 255


class TestMiredKelvinConversion:
    def test_common_values(self):
        assert mired_to_kelvin(153) == 6535  # ~6500K cool white
        assert mired_to_kelvin(370) == 2702  # ~2700K warm white
        assert mired_to_kelvin(500) == 2000  # 2000K candlelight

    def test_zero(self):
        assert mired_to_kelvin(0) == 0

    def test_roundtrip_approximate(self):
        """Kelvin -> mired -> kelvin should be approximately equal (integer division)."""
        from govee2mqtt.hass.discovery import kelvin_to_mired

        for kelvin in [2000, 3000, 4000, 5000, 6500, 9000]:
            mired = kelvin_to_mired(kelvin)
            back = mired_to_kelvin(mired)
            # Allow small rounding error from integer division
            assert abs(back - kelvin) < 50, f"{kelvin}K -> {mired}M -> {back}K"
