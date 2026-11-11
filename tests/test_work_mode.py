"""Tests for work mode parser."""

import json
from pathlib import Path

from app.hass.work_mode import ParsedWorkMode, WorkMode, WorkModeValue
from app.platform_api.models import DeviceCapability

TEST_DATA = Path(__file__).parent / "test_data"


def _load_cap(filename: str) -> DeviceCapability:
    """Load a DeviceCapability from a test data JSON file."""
    data = json.loads((TEST_DATA / filename).read_text())
    return DeviceCapability.model_validate(data)


class TestWorkModeParserIssue81:
    """Tests from work-mode-issue-81.json (humidifier: Manual/Custom/Auto)."""

    def setup_method(self) -> None:
        self.cap = _load_cap("work-mode-issue-81.json")
        self.parsed = ParsedWorkMode.from_capability(self.cap)

    def test_mode_count(self) -> None:
        assert len(self.parsed.modes) == 3

    def test_mode_names(self) -> None:
        assert set(self.parsed.modes.keys()) == {"Manual", "Custom", "Auto"}

    def test_manual_contiguous_range(self) -> None:
        manual = self.parsed.mode_by_name("Manual")
        assert manual is not None
        assert manual.contiguous_value_range() == (1, 9)

    def test_auto_contiguous_range(self) -> None:
        auto = self.parsed.mode_by_name("Auto")
        assert auto is not None
        assert auto.contiguous_value_range() == (40, 80)

    def test_custom_is_preset(self) -> None:
        custom = self.parsed.mode_by_name("Custom")
        assert custom is not None
        assert custom.should_show_as_preset()
        assert custom.default_value == 0

    def test_manual_value(self) -> None:
        manual = self.parsed.mode_by_name("Manual")
        assert manual is not None
        assert manual.value == 1

    def test_auto_value(self) -> None:
        auto = self.parsed.mode_by_name("Auto")
        assert auto is not None
        assert auto.value == 3


class TestWorkModeParserIssue93:
    """Tests from work-mode-issue-93.json (fan: FanSpeed/Custom/Auto/Sleep/Nature/Storm)."""

    def setup_method(self) -> None:
        self.cap = _load_cap("work-mode-issue-93.json")
        self.parsed = ParsedWorkMode.from_capability(self.cap)

    def test_mode_count(self) -> None:
        assert len(self.parsed.modes) == 6

    def test_fan_speed_contiguous(self) -> None:
        fs = self.parsed.mode_by_name("FanSpeed")
        assert fs is not None
        assert fs.contiguous_value_range() == (1, 8)
        assert not fs.should_show_as_preset()

    def test_auto_is_preset(self) -> None:
        auto = self.parsed.mode_by_name("Auto")
        assert auto is not None
        assert auto.should_show_as_preset()
        assert auto.default_value == 0

    def test_sleep_is_preset(self) -> None:
        sleep = self.parsed.mode_by_name("Sleep")
        assert sleep is not None
        assert sleep.should_show_as_preset()


class TestWorkModeParserIssue100:
    """Tests from work-mode-issue-100.json (kettle: DIY/Boiling/Tea/Coffee)."""

    def setup_method(self) -> None:
        self.cap = _load_cap("work-mode-issue-100.json")
        self.parsed = ParsedWorkMode.from_capability(self.cap)

    def test_mode_count(self) -> None:
        assert len(self.parsed.modes) == 4

    def test_boiling_is_preset(self) -> None:
        boiling = self.parsed.mode_by_name("Boiling")
        assert boiling is not None
        assert boiling.should_show_as_preset()
        assert boiling.default_value == 0

    def test_tea_contiguous(self) -> None:
        tea = self.parsed.mode_by_name("Tea")
        assert tea is not None
        assert tea.contiguous_value_range() == (1, 4)

    def test_coffee_contiguous(self) -> None:
        coffee = self.parsed.mode_by_name("Coffee")
        assert coffee is not None
        assert coffee.contiguous_value_range() == (1, 4)

    def test_diy_contiguous(self) -> None:
        diy = self.parsed.mode_by_name("DIY")
        assert diy is not None
        assert diy.contiguous_value_range() == (1, 4)

    def test_boiling_default_value(self) -> None:
        boiling = self.parsed.mode_by_name("Boiling")
        assert boiling is not None
        assert boiling.get_default_value() == 0

    def test_diy_default_value(self) -> None:
        diy = self.parsed.mode_by_name("DIY")
        assert diy is not None
        assert diy.get_default_value() == 1  # first value of range


class TestDeviceLabelOverrides:
    def test_h7160_manual_label(self) -> None:
        cap = _load_cap("work-mode-issue-81.json")
        parsed = ParsedWorkMode.from_capability(cap)
        parsed.adjust_for_device("H7160")
        manual = parsed.mode_by_name("Manual")
        assert manual is not None
        assert manual.get_label() == "Manual: Mist Level"

    def test_h7173_default_labels(self) -> None:
        cap = _load_cap("work-mode-issue-100.json")
        parsed = ParsedWorkMode.from_capability(cap)
        parsed.adjust_for_device("H7173")
        tea = parsed.mode_by_name("Tea")
        assert tea is not None
        # H7173 doesn't have gearMode in this fixture, so labels go to default
        assert tea.get_label() == "Tea"

    def test_unknown_device_uses_name_as_label(self) -> None:
        cap = _load_cap("work-mode-issue-93.json")
        parsed = ParsedWorkMode.from_capability(cap)
        parsed.adjust_for_device("H9999")
        fs = parsed.mode_by_name("FanSpeed")
        assert fs is not None
        assert fs.get_label() == "FanSpeed"


class TestModeForValue:
    def test_lookup_by_value(self) -> None:
        cap = _load_cap("work-mode-issue-81.json")
        parsed = ParsedWorkMode.from_capability(cap)
        mode = parsed.mode_for_value(3)
        assert mode is not None
        assert mode.name == "Auto"

    def test_lookup_nonexistent(self) -> None:
        cap = _load_cap("work-mode-issue-81.json")
        parsed = ParsedWorkMode.from_capability(cap)
        assert parsed.mode_for_value(99) is None


class TestGetModeNames:
    def test_sorted_names(self) -> None:
        cap = _load_cap("work-mode-issue-81.json")
        parsed = ParsedWorkMode.from_capability(cap)
        names = parsed.get_mode_names()
        assert names == ["Auto", "Custom", "Manual"]


class TestContiguousDetection:
    def test_non_contiguous_gap(self) -> None:
        """Values with a gap should not be contiguous."""
        mode = WorkMode(
            name="Test",
            value=1,
            values=[
                WorkModeValue(value=1),
                WorkModeValue(value=2),
                WorkModeValue(value=4),  # gap at 3
            ],
        )
        assert mode.contiguous_value_range() is None

    def test_named_values_not_contiguous(self) -> None:
        """Named values are presets, not sliders."""
        mode = WorkMode(
            name="Test",
            value=1,
            values=[
                WorkModeValue(value=1, name="Low"),
                WorkModeValue(value=2, name="Medium"),
                WorkModeValue(value=3, name="High"),
            ],
        )
        assert mode.contiguous_value_range() is None

    def test_empty_values(self) -> None:
        mode = WorkMode(name="Test", value=1)
        assert mode.contiguous_value_range() is None

    def test_explicit_range_overrides(self) -> None:
        mode = WorkMode(name="Test", value=1, value_range=(10, 20))
        assert mode.contiguous_value_range() == (10, 20)
