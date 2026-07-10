"""Work mode parser: extracts structured modes from workMode STRUCT capabilities."""

from __future__ import annotations

from dataclasses import dataclass, field

from govee2mqtt.platform_api.models import DeviceCapability


@dataclass
class WorkModeValue:
    """A single value option within a work mode."""

    value: int
    name: str | None = None


@dataclass
class WorkMode:
    """One parsed work mode with its value options or range."""

    name: str
    value: int
    label: str = ""
    values: list[WorkModeValue] = field(default_factory=list)
    value_range: tuple[int, int] | None = None  # (min, max) inclusive
    default_value: int | None = None

    def get_label(self) -> str:
        """Return label if set, otherwise name."""
        return self.label if self.label else self.name

    def contiguous_value_range(self) -> tuple[int, int] | None:
        """Return (min, max) inclusive if values form a contiguous sequence.

        Returns the already-set value_range if present, otherwise checks
        if self.values form a contiguous 1,2,3,...,n sequence with no names.
        """
        if self.value_range is not None:
            return self.value_range

        if not self.values:
            return None

        nums: list[int] = []
        for v in self.values:
            if v.name is not None:
                return None  # named values are presets, not sliders
            nums.append(v.value)

        nums.sort()
        min_v = nums[0]
        max_v = nums[-1]

        expected = min_v
        for n in nums:
            if n != expected:
                return None
            expected += 1

        return (min_v, max_v)

    def should_show_as_preset(self) -> bool:
        """True if this mode has no values and no contiguous range (activate-only)."""
        return self.contiguous_value_range() is None and not self.values

    def get_default_value(self) -> int:
        """Return best default: explicit default, first value, or range start."""
        if self.default_value is not None:
            return self.default_value
        if self.values:
            return self.values[0].value
        if self.value_range is not None:
            return self.value_range[0]
        return 0


@dataclass
class ParsedWorkMode:
    """Container for all parsed work modes from a capability."""

    modes: dict[str, WorkMode] = field(default_factory=dict)

    @classmethod
    def from_capability(cls, cap: DeviceCapability) -> ParsedWorkMode:
        """Parse a workMode STRUCT capability into structured data."""
        parsed = cls()

        if not cap.parameters or not cap.parameters.fields:
            return parsed

        # Find the workMode ENUM field
        wm_field = None
        mv_field = None
        for f in cap.parameters.fields:
            if f.field_name == "workMode":
                wm_field = f
            elif f.field_name == "modeValue":
                mv_field = f

        if wm_field is None or not wm_field.options:
            return parsed

        # Add modes from workMode enum
        for opt in wm_field.options:
            if not opt.name:
                continue
            value = opt.value
            if not isinstance(value, (int, float)):
                continue
            parsed.modes[opt.name] = WorkMode(
                name=opt.name,
                value=int(value),
            )

        # Add values from modeValue enum
        if mv_field and mv_field.options:
            for opt in mv_field.options:
                mode_name = opt.name
                if not mode_name or mode_name not in parsed.modes:
                    continue

                mode = parsed.modes[mode_name]

                # Check for defaultValue via model_extra
                extras = opt.model_extra or {}
                if "defaultValue" in extras:
                    dv = extras["defaultValue"]
                    if isinstance(dv, (int, float)):
                        mode.default_value = int(dv)

                # Check for explicit range
                if "range" in extras:
                    r = extras["range"]
                    if isinstance(r, dict) and "min" in r and "max" in r:
                        mode.value_range = (int(r["min"]), int(r["max"]))
                        continue

                # Check for nested options (value list)
                if "options" in extras:
                    sub_opts = extras["options"]
                    if isinstance(sub_opts, list):
                        for sub_opt in sub_opts:
                            if isinstance(sub_opt, dict) and "value" in sub_opt:
                                sv = sub_opt["value"]
                                sn = sub_opt.get("name")
                                if isinstance(sv, (int, float)):
                                    mode.values.append(
                                        WorkModeValue(value=int(sv), name=sn)
                                    )

                        # If values form contiguous range, collapse to value_range
                        cr = mode.contiguous_value_range()
                        if cr is not None:
                            mode.values.clear()
                            mode.value_range = cr

        return parsed

    def adjust_for_device(self, sku: str) -> None:
        """Apply device-specific label overrides."""
        if sku in ("H7160", "H7143"):
            m = self.modes.get("Manual")
            if m:
                m.label = "Manual: Mist Level"
        elif sku in ("H7131", "H7173"):
            m = self.modes.get("gearMode")
            if m:
                m.label = "Heat"
        else:
            for mode in self.modes.values():
                mode.label = mode.name

    def mode_for_value(self, value: int) -> WorkMode | None:
        """Find the mode whose value field matches."""
        for mode in self.modes.values():
            if mode.value == value:
                return mode
        return None

    def mode_by_name(self, name: str) -> WorkMode | None:
        """Find a mode by its name."""
        return self.modes.get(name)

    def get_mode_names(self) -> list[str]:
        """Return sorted list of mode names."""
        return sorted(self.modes.keys())
