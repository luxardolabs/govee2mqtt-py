"""Cloud lookups of lights that stopped answering, each fault beside a control."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, call

import pytest

import app.main as main_mod
import app.service.state_manager as sm_mod
from app.device.device import Device
from app.iot_api.models import parse_iot_packet
from app.main import mqtt_message_loop
from app.platform_api.models import DeviceType, HttpDeviceState
from tests.test_account_changes_and_switches import LAMP, LIGHT_STATE, TOPIC, Rig
from tests.test_device_availability import DEVICE_TOPIC, _age, _iot_answer, _rig
from tests.test_shutdown_and_read_ordering import _patch_run


@pytest.fixture(autouse=True)
def _fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sm_mod, "PLATFORM_STATE_MIN_INTERVAL", 0.0)


def _answer(**values: object) -> HttpDeviceState:
    return HttpDeviceState.model_validate(
        {
            "sku": "H6072",
            "device": LAMP,
            "capabilities": [
                {"type": "devices.capabilities.x", "instance": i, "state": {"value": v}}
                for i, v in values.items()
            ],
        }
    )


async def _pass(rig: Rig, lamp: Device, polls: int = 1) -> Any:
    for _ in range(polls):
        _age(lamp, 30.0)
        await rig.sm.poll_all_devices()
        await rig.router.notify_all_states()
    return rig.last(DEVICE_TOPIC)


async def _push(rig: Rig, lamp: Device, state: dict[str, object]) -> bool:
    """What main.on_iot_state_update does with one message on the account topic."""
    packet = parse_iot_packet(
        json.dumps({"sku": "H6072", "device": LAMP, "state": state})
    )
    assert packet is not None
    applied = lamp.apply_iot_packet(packet)
    if applied:
        await rig.router.notify_device_state(lamp)
    return applied


FULL = {"onOff": 1, "brightness": 40, "color": {"r": 0, "g": 0, "b": 255}}
PARTIAL: dict[str, object] = {"onOff": 1}


# A light that speaks over IoT after being offline since startup. The startup order is main.run()'s:
# periodic_switch_read reads at once, periodic_state_poll 20 seconds later.
@pytest.mark.parametrize("push", [FULL, PARTIAL], ids=["control-full", "partial"])
async def test_a_light_offline_at_startup_that_reports_is_available(
    push: dict[str, object],
) -> None:
    rig, lamp = await _rig(online=False, iot=True)
    await rig.router.register_with_hass()
    for device in await rig.sm.read_due_switches():
        await rig.router.notify_device_state(device)
    assert await _pass(rig, lamp, 2) == "offline"
    await _push(rig, lamp, push)
    assert await _pass(rig, lamp) == "online"


# Same, later in the day: three lookups made, so the next is up to 15 minutes away, and the light
# goes on answering every status request with a partial packet.
@pytest.mark.parametrize("push", [FULL, PARTIAL], ids=["control-full", "partial"])
async def test_a_light_with_empty_power_that_keeps_reporting_is_available(
    push: dict[str, object],
) -> None:
    rig, lamp = await _rig(online=False, iot=True)
    rig.api.get_device_state.return_value = _answer(online=False, powerSwitch="")
    await _pass(rig, lamp, 41)
    rig.api.get_device_state.return_value = _answer(online=True, powerSwitch=1)
    seen = []
    for _ in range(40):  # twenty minutes of answers
        await _push(rig, lamp, push)
        seen.append(await _pass(rig, lamp))
    assert seen.count("offline") == 0


# "any answer that says offline leaves the light's own state alone"
@pytest.mark.parametrize("silent", [4, 16], ids=["control-1-lookup", "2-lookups"])
async def test_an_offline_answer_after_an_online_one_keeps_a_state(silent: int) -> None:
    rig, lamp = await _rig(online=True, iot=True)
    _iot_answer(lamp)
    rig.api.get_device_state.return_value = _answer(
        online=True, powerSwitch=1, brightness=40
    )
    await _pass(rig, lamp, silent)
    rig.api.get_device_state.return_value = _answer(
        online=False, powerSwitch="", brightness=""
    )
    assert await _pass(rig, lamp, 50) == "offline"
    assert lamp.is_known()  # it was, whichever way, before the offline answer
    assert await _push(rig, lamp, PARTIAL)
    assert rig.last(DEVICE_TOPIC) == "online"


# The light answers the status request while the same poll's cloud lookup is under way.
@pytest.mark.parametrize("button", [False, True], ids=["poll", "button"])
@pytest.mark.parametrize("during", [False, True], ids=["control-before", "during"])
async def test_an_answer_during_the_lookup_is_newer_than_the_clouds(
    during: bool, button: bool
) -> None:
    rig, lamp = await _rig(online=False, iot=True)
    _iot_answer(lamp)
    lamp.set_active_scene("Aurora")
    await _pass(rig, lamp, 15)  # silent, looked up twice
    assert rig.last(DEVICE_TOPIC) == "offline"
    stale = _answer(online=True, powerSwitch=0, brightness=5, colorRgb=0xFF0000)

    async def cloud(_info: object) -> HttpDeviceState:
        if during:
            await asyncio.sleep(0.01)
            _iot_answer(lamp)
            await rig.router.notify_device_state(lamp)
            await asyncio.sleep(0.01)
        return stale

    async def light(_topic: str) -> None:
        if not during:
            _iot_answer(lamp)

    rig.sm.iot_client = MagicMock(request_status=AsyncMock(side_effect=light))
    rig.api.get_device_state.side_effect = cloud
    if button:
        await rig.router.handle_request_platform_data(TOPIC)
        await rig.settle()
    else:
        _age(lamp, 900)
        await rig.sm.poll_all_devices()
        await rig.router.notify_all_states()
    shown = json.loads(rig.last(LIGHT_STATE))
    assert (shown["state"], shown.get("brightness"), shown.get("effect")) == (
        "ON",
        40,
        "Aurora",
    )


# A device removed from the account, and the bridge restarted before its third missing re-read
# (30 minutes): the broker still holds what the first process said of it.
@pytest.mark.parametrize("restart", [False, True], ids=["control-runs-on", "restarted"])
async def test_a_device_removed_before_a_restart_is_unavailable(
    restart: bool,
) -> None:
    rig, _ = await _rig(online=True)
    await rig.sm.poll_all_devices()
    await rig.router.register_with_hass()
    retained = {t: p for t, p, r in rig.mqtt.published if r}
    assert retained[DEVICE_TOPIC] == "online"
    if restart:
        rig = Rig()
        for topic, payload in retained.items():
            rig.router.note_retained_availability(topic.rpartition("/")[2], payload)
    rig.api.get_devices.return_value = []
    await rig.sm.enumerate_devices()
    await rig.router.register_with_hass()
    for _ in range(4):
        await rig.sm.enumerate_devices()
        await rig.router.forget_removed_devices()
        await rig.sm.poll_all_devices()
        await rig.router.notify_all_states()
    retained |= {t: p for t, p, r in rig.mqtt.published if r}
    assert retained["gv2mqtt/availability"] == "online"
    assert retained[DEVICE_TOPIC] == "offline"


# The extra-switch read (every 30 minutes) and the removal (a re-read at 30, 60... minutes) meet.
@pytest.mark.parametrize("overlap", [False, True], ids=["control-apart", "overlap"])
async def test_a_read_that_ends_after_the_removal_leaves_it_offline(
    overlap: bool,
) -> None:
    rig, lamp = await _rig(online=True, iot=True)
    await rig.router.register_with_hass()
    gate = asyncio.Event()
    answer: HttpDeviceState = rig.api.get_device_state.return_value

    async def cloud(_info: object) -> HttpDeviceState:
        await gate.wait()
        return answer

    rig.api.get_device_state.side_effect = cloud

    async def switches() -> None:  # one turn of main.periodic_switch_read
        for device in await rig.sm.read_due_switches():
            await rig.router.notify_device_state(device)

    task = asyncio.create_task(switches())
    await asyncio.sleep(0.01)
    if not overlap:
        gate.set()
        await task
    rig.api.get_devices.return_value = []
    for _ in range(3):
        await rig.sm.enumerate_devices()
        await rig.router.forget_removed_devices()
    gate.set()
    await task
    assert rig.sm.get_device_by_id(lamp.id) is None
    assert rig.last(DEVICE_TOPIC) == "offline"


# The button pressed again and again while the cloud has not noticed yet uses up the early lookup.
@pytest.mark.parametrize("presses", [0, 2], ids=["control-none", "two-presses"])
async def test_pressing_the_button_does_not_delay_the_next_lookup(
    presses: int,
) -> None:
    rig, lamp = await _rig(online=True, iot=True)
    _iot_answer(lamp)
    await _pass(rig, lamp, 5)
    for _ in range(presses):
        await rig.router.handle_request_platform_data(TOPIC)
        await rig.settle()
    rig.api.get_device_state.return_value = _answer(online=False, powerSwitch=1)
    assert await _pass(rig, lamp, 15) == "offline"  # ten minutes of silence


# Two failed lookups (a cloud outage of five minutes) count as the two early ones.
@pytest.mark.parametrize("failures", [0, 2], ids=["control-none", "two-failed"])
async def test_failed_lookups_do_not_delay_the_next(failures: int) -> None:
    rig, lamp = await _rig(online=False, iot=True)
    _iot_answer(lamp)
    answer: HttpDeviceState = rig.api.get_device_state.return_value
    rig.api.get_device_state.side_effect = [
        *[RuntimeError("503")] * failures,
        *[answer] * 50,
    ]
    assert await _pass(rig, lamp, 30) == "offline"  # fifteen minutes of silence


# One device's odd cloud answer and the others' first availability message.
@pytest.mark.parametrize("value", [50, 10**400], ids=["control", "huge"])
async def test_an_odd_value_does_not_keep_every_device_unavailable(
    value: int,
) -> None:
    rig, _ = await _rig(online=True)
    rig.api.get_device_state.return_value = _answer(
        online=True, powerSwitch=1, humidity=value
    )
    await rig.router.register_with_hass()
    raised = None
    try:
        await (
            rig.sm.poll_all_devices()
        )  # periodic_state_poll skips the next line on an error
        await rig.router.notify_all_states()
    except OverflowError as exc:
        raised = exc
    assert (rig.last(DEVICE_TOPIC), raised) == ("online", None)


# A light that gave its own state, then fell silent: an online answer with no power value replaces
# what it said, so it counts as never read and is read from the cloud at every poll.
@pytest.mark.parametrize("power", [1, ""], ids=["control-has-power", "power-empty"])
async def test_an_online_answer_without_power_keeps_the_state_and_the_limit(
    power: object,
) -> None:
    rig, lamp = await _rig(online=True, iot=True)
    _iot_answer(lamp)
    rig.api.get_device_state.return_value = _answer(online=True, powerSwitch=power)
    await _pass(rig, lamp, 50)  # 25 minutes of silence: looked up after 2, 7 and 22
    assert (rig.api.get_device_state.await_count, lamp.is_known()) == (3, True)


# ----------------------------------------------------- what an earlier run left at the broker


async def test_what_the_broker_holds_is_read_when_the_bridge_starts() -> None:
    """Only retained messages count: the bridge also receives what it publishes itself."""
    router = MagicMock()
    messages = [
        ("gv2mqtt/availability/AA", b"online", True),
        ("gv2mqtt/availability/BB", b"online", False),
    ]

    async def stream() -> AsyncIterator[SimpleNamespace]:
        for topic, payload, retain in messages:
            yield SimpleNamespace(topic=topic, payload=payload, retain=retain)

    mqtt = MagicMock()
    mqtt.client.messages = stream()
    await mqtt_message_loop(mqtt, router)
    router.note_retained_availability.assert_called_once_with("AA", "online")
    router.dispatch_message.assert_not_called()


@pytest.mark.parametrize("listed", ["registered", "unreadable"])
async def test_a_device_the_account_lists_is_never_called_gone(listed: str) -> None:
    rig, _ = await _rig(online=True)
    if listed == "unreadable":  # the account names it, but its entry cannot be parsed
        rig.api.get_devices.return_value = []
        rig = Rig()
        rig.api.get_devices.return_value = []
        rig.api.listed_device_ids = frozenset({LAMP})
    rig.router.note_retained_availability(TOPIC, "online")
    for _ in range(4):
        await rig.sm.enumerate_devices()
        await rig.router.forget_removed_devices()
    assert (DEVICE_TOPIC, "offline", True) not in rig.mqtt.published


async def test_one_short_device_list_after_a_restart_takes_nothing_away() -> None:
    rig, _ = await _rig(online=True)
    lamp = rig.api.get_devices.return_value
    rig = Rig()
    rig.router.note_retained_availability(TOPIC, "online")
    answers: list[list[Any]] = [[], [], lamp, [], []]
    for devices in answers:
        rig.api.get_devices.return_value = devices
        await rig.sm.enumerate_devices()
        await rig.router.forget_removed_devices()
    assert (DEVICE_TOPIC, "offline", True) not in rig.mqtt.published


async def test_an_appliances_cloud_answers_always_count() -> None:
    """IoT carries a light's values only, so an appliance has none of its own to keep."""
    rig, lamp = await _rig(online=True, iot=True)
    info = lamp.http_device_info
    assert info is not None
    info.device_type = DeviceType.HEATER
    _iot_answer(lamp)
    rig.api.get_device_state.return_value = _answer(online=False, powerSwitch=0)
    _age(lamp, 130.0)
    before = lamp.last_http_device_state_update
    await rig.sm.poll_all_devices()
    assert lamp.last_http_device_state_update != before


async def test_the_button_shows_what_the_cloud_has_for_a_silent_light() -> None:
    rig, lamp = await _rig(online=True, iot=True)
    _iot_answer(lamp)
    _age(lamp, 130.0)
    rig.api.get_device_state.return_value = _answer(online=True, powerSwitch=0)
    await rig.router.handle_request_platform_data(TOPIC)
    await rig.settle()
    assert json.loads(rig.last(LIGHT_STATE)) == {"state": "OFF"}


async def test_a_device_already_called_gone_is_not_announced_again() -> None:
    rig = Rig()
    rig.api.get_devices.return_value = []
    rig.router.note_retained_availability(TOPIC, "offline")
    for _ in range(4):
        await rig.sm.enumerate_devices()
        await rig.router.forget_removed_devices()
    assert rig.mqtt.published == []


def test_the_bridge_asks_the_broker_what_an_earlier_run_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_run(monkeypatch, sigterm=False)
    mqtt = MagicMock(connect=AsyncMock(), disconnect=AsyncMock(), subscribe=AsyncMock())
    monkeypatch.setattr(main_mod, "MqttClient", lambda **_kwargs: mqtt)
    main_mod.main()
    assert call("gv2mqtt/availability/+") in mqtt.subscribe.await_args_list
