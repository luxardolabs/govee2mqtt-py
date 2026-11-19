"""State freshness, transport fallback and file safety under reconnects and races:
the post-command refresh, the Platform read window, IoT reconnects, the heater
range in Fahrenheit, concurrent LAN polls, and the atomic key write."""

from __future__ import annotations

import asyncio
import json
import socket
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import aiomqtt
import pytest

import app.service.state_manager as sm_mod
from app.config import _get_config
from app.iot_api.client import IotClient, _write_atomic
from app.lan_api.client import LanClient
from app.lan_api.models import LanDevice
from app.platform_api.models import (
    DeviceCapability,
    DeviceCapabilityKind,
    DeviceCapabilityState,
    DeviceParameters,
    DeviceType,
    HttpDeviceState,
    IntegerRange,
    StructField,
)
from tests.test_mqtt_command_hardening import (
    REAL_ID,
    REAL_TOPIC,
    _add,
    _light_caps,
    _onoff,
    _rig,
)


def _state(power: int) -> HttpDeviceState:
    return HttpDeviceState(
        sku="H6072",
        device=REAL_ID,
        capabilities=[
            DeviceCapabilityState(
                kind=DeviceCapabilityKind.ONLINE,
                instance="online",
                state={"value": True},
            ),
            DeviceCapabilityState(
                kind=DeviceCapabilityKind.ON_OFF,
                instance="powerSwitch",
                state={"value": power},
            ),
            DeviceCapabilityState(
                kind=DeviceCapabilityKind.RANGE,
                instance="brightness",
                state={"value": 50},
            ),
        ],
    )


def _last_light_state(mqtt: Any) -> dict[str, Any]:
    states: list[dict[str, Any]] = [
        json.loads(p)
        for t, p, _ in mqtt.published
        if t == f"gv2mqtt/light/{REAL_TOPIC}/state"
    ]
    return states[-1]


# ======================================================================
# A. 5 s Platform read window makes the post-command refresh stale
# ======================================================================


async def _turn_on_after_periodic_poll(api: Any, sm: Any, router: Any) -> None:
    # Cloud says OFF at the periodic poll, ON after the command.
    cloud = {"power": 0}

    async def get_state(info: Any) -> HttpDeviceState:
        return _state(cloud["power"])

    async def set_power(info: Any, on: bool) -> dict[str, Any]:
        cloud["power"] = 1 if on else 0
        return {}

    api.get_device_state.side_effect = get_state
    api.set_power_state.side_effect = set_power
    await sm.poll_all_devices()  # periodic poll: OFF
    await router.dispatch_message(
        f"gv2mqtt/light/{REAL_TOPIC}/command", json.dumps({"state": "ON"})
    )
    # the post-command refresh runs in the background
    await asyncio.gather(*router._refresh_tasks.values())


async def test_post_command_state_reflects_the_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The read after a command waits for the window instead of being skipped."""
    monkeypatch.setattr(sm_mod, "PLATFORM_STATE_MIN_INTERVAL", 0.3)
    sm, router, mqtt, api = _rig()
    _add(sm, REAL_ID, _light_caps())
    await _turn_on_after_periodic_poll(api, sm, router)
    assert _last_light_state(mqtt)["state"] == "ON", (
        f"HA told {_last_light_state(mqtt)} after an ON command; "
        f"state reads: {api.get_device_state.await_count}"
    )


async def test_control_post_command_without_read_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sm_mod, "PLATFORM_STATE_MIN_INTERVAL", 0.0)
    sm, router, mqtt, api = _rig()
    _add(sm, REAL_ID, _light_caps())
    await _turn_on_after_periodic_poll(api, sm, router)
    assert _last_light_state(mqtt)["state"] == "ON"


# A2: a FAILED read also starts the window, so a retry right after is a no-op
async def test_failed_platform_read_does_not_suppress_retry() -> None:
    sm, router, mqtt, api = _rig()
    dev = _add(sm, REAL_ID, _light_caps())
    api.get_device_state.side_effect = [RuntimeError("503"), _state(1)]
    assert await sm.poll_device(dev) is False
    ok = await sm.poll_device(dev)
    assert api.get_device_state.await_count == 2, (
        f"retry after a failed read returned {ok} without reading"
    )


async def test_control_retry_without_read_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sm_mod, "PLATFORM_STATE_MIN_INTERVAL", 0.0)
    sm, router, mqtt, api = _rig()
    dev = _add(sm, REAL_ID, _light_caps())
    api.get_device_state.side_effect = [RuntimeError("503"), _state(1)]
    await sm.poll_device(dev)
    await sm.poll_device(dev)
    assert api.get_device_state.await_count == 2


# ======================================================================
# B. IoT reconnect window: _client None => commands silently dropped
# ======================================================================


class _It:
    def __init__(self, owner: _DropClient) -> None:
        self.owner = owner

    def __aiter__(self) -> _It:
        return self

    async def __anext__(self) -> Any:
        if self.owner.drop_now:
            self.owner.dead = True
            raise aiomqtt.MqttError("Disconnected during message iteration")
        await asyncio.sleep(3600)


class _DropClient:
    """First instance drops at once (unless HEALTHY); publish is recorded."""

    instances: list[_DropClient] = []
    healthy = False

    def __init__(self, *a: Any, **kw: Any) -> None:
        _DropClient.instances.append(self)
        self.published: list[Any] = []
        self.dead = False
        self.drop_now = len(_DropClient.instances) == 1 and not _DropClient.healthy
        self.messages = _It(self)

    async def __aenter__(self) -> _DropClient:
        return self

    async def __aexit__(self, *a: Any) -> None:
        return None

    async def subscribe(self, *a: Any, **kw: Any) -> None:
        return None

    async def publish(self, *a: Any, **kw: Any) -> None:
        if self.dead:
            raise aiomqtt.MqttCodeError(4, "The client is not currently connected.")
        self.published.append(a)


class _NoSSL:
    def load_verify_locations(self, *a: Any) -> None: ...
    def load_cert_chain(self, *a: Any, **kw: Any) -> None: ...


async def _iot_rig(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, drop: bool
) -> tuple[Any, Any, Any, IotClient]:
    sm, router, mqtt, api = _rig()
    dev = _add(sm, REAL_ID, _light_caps())
    dev.undoc_device_topic = "GD/abc"
    _DropClient.instances = []
    _DropClient.healthy = not drop
    monkeypatch.setattr("app.iot_api.client.aiomqtt.Client", _DropClient)
    monkeypatch.setattr("app.iot_api.client.ssl.SSLContext", lambda *a: _NoSSL())
    iot = IotClient("ep", tmp_path / "c", tmp_path / "k", tmp_path / "ca", 1, "topic")

    async def no_update(*a: Any) -> None:
        return None

    await iot.start(no_update)
    if drop:
        # Every reconnect fails from now on (endpoint down, cert revoked, ...).
        async def fail() -> Any:
            raise aiomqtt.MqttError("connection refused")

        monkeypatch.setattr(iot, "_connect", fail)
    await asyncio.sleep(0.05)
    sm.iot_client = iot
    return sm, dev, api, iot


async def test_command_during_iot_reconnect_falls_back(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sm, dev, api, iot = await _iot_rig(monkeypatch, tmp_path, drop=True)
    try:
        await sm.device_power_on(dev, True)
        sent_iot = sum(len(c.published) for c in _DropClient.instances)
        sent_cloud = api.set_power_state.await_count
        assert sent_iot + sent_cloud >= 1, (
            f"power ON went nowhere: iot._client={iot._client!r}, "
            f"iot publishes={sent_iot}, platform calls={sent_cloud}"
        )
    finally:
        await iot.stop()


async def test_poll_during_iot_reconnect_falls_back(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sm, dev, api, iot = await _iot_rig(monkeypatch, tmp_path, drop=True)
    try:
        ok = await sm.poll_device(dev)
        sent_iot = sum(len(c.published) for c in _DropClient.instances)
        assert sent_iot + api.get_device_state.await_count >= 1, (
            f"poll_device returned {ok} but asked nobody for state"
        )
    finally:
        await iot.stop()


async def test_control_command_on_live_iot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sm, dev, api, iot = await _iot_rig(monkeypatch, tmp_path, drop=False)
    try:
        await sm.device_power_on(dev, True)
        assert sum(len(c.published) for c in _DropClient.instances) == 1
    finally:
        await iot.stop()


async def test_control_dead_iot_client_falls_back(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Pre-change shape: the dead client stays set, publish raises, Platform API used."""
    sm, dev, api, iot = await _iot_rig(monkeypatch, tmp_path, drop=False)
    try:
        dead = _DropClient()
        dead.dead = True
        monkeypatch.setattr(iot, "_client", dead)
        await sm.device_power_on(dev, True)
        assert api.set_power_state.await_count == 1
    finally:
        iot._client = None
        await iot.stop()


# ======================================================================
# C. _connect leaks an entered client when subscribe fails
# ======================================================================


class _SubFailClient:
    entered = 0
    exited = 0
    fail = True

    def __init__(self, *a: Any, **kw: Any) -> None: ...

    async def __aenter__(self) -> _SubFailClient:
        type(self).entered += 1
        return self

    async def __aexit__(self, *a: Any) -> None:
        type(self).exited += 1

    async def subscribe(self, *a: Any, **kw: Any) -> None:
        if self.fail:
            raise aiomqtt.MqttError("subscribe refused")


def _subfail_iot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fail: bool
) -> IotClient:
    _SubFailClient.entered = _SubFailClient.exited = 0
    _SubFailClient.fail = fail
    monkeypatch.setattr("app.iot_api.client.aiomqtt.Client", _SubFailClient)
    monkeypatch.setattr("app.iot_api.client.ssl.SSLContext", lambda *a: _NoSSL())
    return IotClient("ep", tmp_path / "c", tmp_path / "k", tmp_path / "ca", 1, "t")


async def test_failed_subscribe_closes_connection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    iot = _subfail_iot(monkeypatch, tmp_path, fail=True)
    for _ in range(3):
        with pytest.raises(aiomqtt.MqttError):
            await iot._connect()
    assert _SubFailClient.exited == _SubFailClient.entered, (
        f"{_SubFailClient.entered} connections opened, {_SubFailClient.exited} closed"
    )


async def test_control_subscribe_ok(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    iot = _subfail_iot(monkeypatch, tmp_path, fail=False)
    iot._client = await iot._connect()
    await iot._close_client()
    assert _SubFailClient.exited == _SubFailClient.entered == 1


# ======================================================================
# D. heater range rounding in the converted unit
# ======================================================================


def _heater(lo: int, hi: int) -> list[DeviceCapability]:
    return [
        _onoff("powerSwitch", DeviceCapabilityKind.ON_OFF),
        DeviceCapability(
            kind=DeviceCapabilityKind.TEMPERATURE_SETTING,
            instance="targetTemperature",
            parameters=DeviceParameters(
                data_type="STRUCT",
                fields=[
                    StructField(
                        field_name="temperature",
                        data_type="INTEGER",
                        range=IntegerRange(min=lo, max=hi, precision=1),
                    ),
                    StructField(
                        field_name="unit", data_type="ENUM", default_value="Celsius"
                    ),
                ],
            ),
        ),
    ]


async def _send_f(lo: int, hi: int) -> list[float]:
    sm, router, _mqtt, api = _rig()
    _add(sm, REAL_ID, _heater(lo, hi), device_type=DeviceType.HEATER)
    for v in ("0", "200"):
        await router.dispatch_message(
            f"gv2mqtt/{REAL_TOPIC}/set-temperature/targetTemperature/F", v
        )
    sent = [c.args[2:] for c in api.set_target_temperature.await_args_list]
    assert all(u == "F" for _, u in sent)
    return [round((v - 32) * 5 / 9, 2) for v, _ in sent]


async def test_clamped_fahrenheit_stays_inside_celsius_range() -> None:
    got_c = await _send_f(18, 27)
    assert got_c[0] >= 18 and got_c[1] <= 27, (
        f"device range 18-27 C; clamped F targets are {got_c} C"
    )


async def test_control_exact_conversion_range() -> None:
    got_c = await _send_f(5, 35)
    assert got_c == [5.0, 35.0]


# ======================================================================
# E. Concurrent LAN polls of one device (periodic + post-command)
# ======================================================================


class _EchoSock:
    """Fake UDP sender: the device answers each devStatus 50 ms later."""

    def __init__(self, client: LanClient) -> None:
        self.client = client

    def sendto(self, data: bytes, addr: tuple[str, int]) -> None:
        asyncio.get_running_loop().call_later(
            0.05,
            self.client._handle_status_response,
            {
                "onOff": 1,
                "brightness": 50,
                "color": {"r": 1, "g": 2, "b": 3},
                "colorTemInKelvin": 0,
            },
            addr[0],
        )


def _lan_rig() -> tuple[Any, Any, Any]:
    sm, router, mqtt, api = _rig()
    dev = _add(sm, REAL_ID, _light_caps())
    lan = LanClient()
    sock = MagicMock(spec=socket.socket)
    sock.sendto.side_effect = _EchoSock(lan).sendto
    lan._sender_sock = sock
    dev.set_lan_device(LanDevice(ip="10.0.0.5", device=REAL_ID, sku="H6072"))
    sm.lan_client = lan
    return sm, dev, api


async def test_two_lan_polls_of_one_device_both_answered() -> None:
    sm, dev, api = _lan_rig()
    loop = asyncio.get_running_loop()
    t0 = loop.time()

    async def second() -> bool:
        await asyncio.sleep(0.01)
        answered: bool = await sm.poll_device(dev)
        return answered

    await asyncio.gather(sm.poll_device(dev), second())
    took = loop.time() - t0
    assert api.get_device_state.await_count == 0 and took < 1.0, (
        f"a LAN device that answers every query: polls took {took:.2f}s and "
        f"fell back to {api.get_device_state.await_count} Platform reads"
    )


async def test_control_single_lan_poll() -> None:
    sm, dev, api = _lan_rig()
    assert await sm.poll_device(dev) is True
    assert api.get_device_state.await_count == 0


# ======================================================================
# G/H. secrets
# ======================================================================


def test_secret_file_error_names_the_variable_not_the_contents(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    d = tmp_path / "secretdir"
    d.mkdir()
    monkeypatch.setenv("GOVEE_API_KEY_FILE", str(d))
    with pytest.raises(RuntimeError) as ei:
        _get_config("GOVEE_API_KEY")
    assert "GOVEE_API_KEY_FILE" in str(ei.value)


def test_write_atomic_does_not_follow_a_planted_link(tmp_path: Path) -> None:
    target = tmp_path / "elsewhere"
    target.write_bytes(b"victim")
    key = tmp_path / "iot.key"
    (tmp_path / ".iot.key.tmp").symlink_to(target)
    _write_atomic(key, b"PRIVATE", 0o600)
    assert target.read_bytes() == b"victim", "write went through the planted symlink"
    assert not key.is_symlink()
    assert key.read_bytes() == b"PRIVATE"


def test_control_write_atomic_plain(tmp_path: Path) -> None:
    key = tmp_path / "iot.key"
    _write_atomic(key, b"PRIVATE", 0o600)
    assert key.read_bytes() == b"PRIVATE"
    assert (key.stat().st_mode & 0o777) == 0o600
