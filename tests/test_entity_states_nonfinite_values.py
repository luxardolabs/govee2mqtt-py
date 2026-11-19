"""A non-finite cloud value in one entity's state (a switch, work mode, humidity)
does not stop the rest of that device's entity states from being published."""

from __future__ import annotations

from typing import Any

from app.platform_api.models import (
    DeviceCapabilityKind,
    DeviceCapabilityState,
    DeviceType,
    HttpDeviceState,
)
from tests.test_mqtt_command_hardening import REAL_ID, REAL_TOPIC, _add, _onoff, _rig


def _state(toggle_value: Any) -> HttpDeviceState:
    return HttpDeviceState(
        sku="H7141",
        device=REAL_ID,
        capabilities=[
            DeviceCapabilityState(
                kind=DeviceCapabilityKind.ON_OFF,
                instance="powerSwitch",
                state={"value": 1},
            ),
            DeviceCapabilityState(
                kind=DeviceCapabilityKind.TOGGLE,
                instance="nightlightToggle",
                state={"value": toggle_value},
            ),
        ],
    )


async def _humidifier_topics(toggle_value: Any) -> tuple[list[str], str | None]:
    sm, router, mqtt, _api = _rig()
    dev = _add(
        sm,
        REAL_ID,
        [
            _onoff("powerSwitch", DeviceCapabilityKind.ON_OFF),
            _onoff("nightlightToggle", DeviceCapabilityKind.TOGGLE),
        ],
        device_type=DeviceType.HUMIDIFIER,
        sku="H7141",
    )
    await router.register_with_hass()
    # json.loads accepts NaN / Infinity in a Platform API body
    dev.set_http_device_state(_state(toggle_value))
    mqtt.published.clear()
    err = None
    try:
        await router.notify_device_state(dev)  # every 30 s poll, IoT push, refresh
    except Exception as exc:
        err = repr(exc)
    return mqtt.topics(), err


async def test_nan_toggle_does_not_stop_humidifier_state() -> None:
    topics, err = await _humidifier_topics(float("nan"))
    assert f"gv2mqtt/humidifier/{REAL_TOPIC}/state" in topics, (err, topics)


async def test_inf_toggle_does_not_stop_humidifier_state() -> None:
    topics, err = await _humidifier_topics(float("inf"))
    assert f"gv2mqtt/humidifier/{REAL_TOPIC}/state" in topics, (err, topics)


async def test_control_finite_toggle() -> None:
    topics, err = await _humidifier_topics(1)
    assert err is None
    assert f"gv2mqtt/humidifier/{REAL_TOPIC}/state" in topics
