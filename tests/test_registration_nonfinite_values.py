"""A light reporting a non-finite value from the cloud does not stop the other
devices' states from being published at registration."""

from __future__ import annotations

from typing import Any

from app.platform_api.models import (
    DeviceCapabilityKind,
    DeviceCapabilityState,
    DeviceType,
    HttpDeviceState,
)
from tests.test_mqtt_command_hardening import REAL_ID, _add, _light_caps, _rig
from tests.test_registration_and_shutdown_races import (
    OTHER_ID,
    OTHER_TOPIC,
    _heater_state,
)
from tests.test_shutdown_and_read_ordering import _heater


def _light_state(brightness: Any) -> HttpDeviceState:
    return HttpDeviceState(
        sku="H6072",
        device=REAL_ID,
        capabilities=[
            DeviceCapabilityState(
                kind=DeviceCapabilityKind.ON_OFF,
                instance="powerSwitch",
                state={"value": 1},
            ),
            DeviceCapabilityState(
                kind=DeviceCapabilityKind.RANGE,
                instance="brightness",
                state={"value": brightness},
            ),
        ],
    )


async def _heater_topics(light_brightness: Any) -> tuple[list[str], str | None]:
    sm, router, mqtt, api = _rig()
    light = _add(sm, REAL_ID, _light_caps())
    heater = _add(
        sm, OTHER_ID, _heater(5, 35, "Celsius"), device_type=DeviceType.HEATER
    )
    await router.register_with_hass()
    # json.loads accepts 1e999 / Infinity / NaN in a Platform API body
    light.set_http_device_state(_light_state(light_brightness))
    heater.set_http_device_state(_heater_state(22, OTHER_ID))
    mqtt.published.clear()
    err = None
    try:
        await router.register_with_hass()  # HA restart re-registration
    except Exception as exc:
        err = repr(exc)
    return [t for t, _p, _ in mqtt.published], err


async def test_nonfinite_light_value_does_not_stop_other_devices_states() -> None:
    topics, err = await _heater_topics(float("inf"))
    assert f"gv2mqtt/{OTHER_TOPIC}/advise-set-temperature" in topics, err


async def test_control_finite_light_value() -> None:
    topics, err = await _heater_topics(50)
    assert f"gv2mqtt/{OTHER_TOPIC}/advise-set-temperature" in topics, err
