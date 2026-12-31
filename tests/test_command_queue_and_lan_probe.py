"""What reaches a device through its command queue, and when a light's LAN address is used."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import aiomqtt
import httpx
import pytest

import app.main as main_mod
from app.config import Config
from app.hass.command_queue import (
    MAX_WAITING_PER_DEVICE,
    CommandQueue,
    device_key,
)
from app.hass.router import HassRouter
from app.lan_api.client import LanClient
from app.platform_api.client import SERVER, GoveeApiClient
from app.platform_api.models import DeviceType
from app.service.state_manager import StateManager
from tests.test_mqtt_command_hardening import FakeMqtt

LAMP = "AA:BB:CC:DD:EE:FF:00:11"
TOPIC = LAMP.replace(":", "")
STATE_TOPIC = f"gv2mqtt/light/{TOPIC}/state"
COMMAND_TOPIC = f"gv2mqtt/light/{TOPIC}/command"


def _cap(kind: str, instance: str, parameters: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": f"devices.capabilities.{kind}",
        "instance": instance,
        "parameters": parameters,
    }


ON_OFF = {
    "dataType": "ENUM",
    "options": [{"name": "on", "value": 1}, {"name": "off", "value": 0}],
}
PACKED = {
    "dataType": "INTEGER",
    "range": {"min": 0, "max": 16777215, "precision": 1},
}
CAPS = [
    _cap("on_off", "powerSwitch", ON_OFF),
    _cap(
        "range",
        "brightness",
        {"dataType": "INTEGER", "range": {"min": 1, "max": 100, "precision": 1}},
    ),
    _cap("color_setting", "colorRgb", PACKED),
    _cap("dynamic_scene", "lightScene", {"dataType": "ENUM", "options": []}),
    _cap("toggle", "nightlightToggle", ON_OFF),
    _cap(
        "segment_color_setting",
        "segmentedColorRgb",
        {
            "dataType": "STRUCT",
            "fields": [
                {
                    "fieldName": "segment",
                    "dataType": "Array",
                    "size": {"min": 1, "max": 100},
                    "elementRange": {"min": 0, "max": 99},
                }
            ],
        },
    ),
]


class Cloud:
    """The Platform API over a mock transport."""

    def __init__(self) -> None:
        self.device_ids = [LAMP]
        self.done: list[tuple[str, Any]] = []
        self.refused: set[str] = set()
        self.state_reads = 0
        self.first_delay = 0.0  # one slow cloud call: commands wait behind it
        self.state = {"powerSwitch": 1, "brightness": 10, "colorRgb": 255}
        self.api = GoveeApiClient("key")
        self.api._client = httpx.AsyncClient(
            base_url=SERVER, transport=httpx.MockTransport(self._answer)
        )
        self.sm = StateManager(self.api)
        self.mqtt = FakeMqtt()
        self.router = HassRouter(self.mqtt, self.sm)

    async def _answer(self, request: httpx.Request) -> httpx.Response:
        kind = request.url.path.rsplit("/", 1)[-1]
        ok: dict[str, Any] = {"requestId": "r", "message": "ok", "code": 200}
        if kind == "devices":
            ok["data"] = [
                {
                    "sku": "H6072",
                    "device": device_id,
                    "deviceName": f"Lamp {device_id[-2:]}",
                    "type": "devices.types.light",
                    "capabilities": CAPS,
                }
                for device_id in self.device_ids
            ]
            return httpx.Response(200, json=ok)
        payload = json.loads(request.content)["payload"]
        if kind == "control":
            wait, self.first_delay = self.first_delay, 0.0
            await asyncio.sleep(wait)
            instance = payload["capability"]["instance"]
            value = payload["capability"]["value"]
            if instance in self.refused:
                return httpx.Response(200, json=ok | {"code": 400})
            self.done.append((instance, value))
            self.state[instance] = value
            return httpx.Response(200, json=ok)
        caps: list[dict[str, Any]] = []
        if kind == "state":
            self.state_reads += 1
            caps = [
                {
                    "type": "devices.capabilities.range",
                    "instance": k,
                    "state": {"value": v},
                }
                for k, v in self.state.items()
            ]
        ok["payload"] = {
            "sku": payload["sku"],
            "device": payload["device"],
            "capabilities": caps,
        }
        return httpx.Response(200, json=ok)

    def last(self, topic: str) -> Any:
        found = [p for t, p, _ in self.mqtt.published if t == topic]
        return json.loads(found[-1]) if found else None

    async def settle(self) -> None:
        while busy := [t for t in self.router._refresh_tasks.values() if not t.done()]:
            await asyncio.gather(*busy)

    async def run_loop(self, messages: list[tuple[str, str]], seconds: float) -> None:
        """mqtt_message_loop over aiomqtt's own iterator, its queue holding *messages*."""
        client = aiomqtt.Client("127.0.0.1")
        for topic, payload in messages:
            message: Any = SimpleNamespace(topic=topic, payload=payload.encode())
            client._queue.put_nowait(message)
        self.mqtt._client = client
        loop = asyncio.create_task(main_mod.mqtt_message_loop(self.mqtt, self.router))
        await asyncio.sleep(seconds)
        loop.cancel()
        await asyncio.gather(loop, return_exceptions=True)
        await self.router.close()


@pytest.fixture(autouse=True)
def _fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.service.state_manager.PLATFORM_STATE_MIN_INTERVAL", 0.0)


# ------------------------------------------------------------------ the command queue


@pytest.mark.parametrize("segments", [60, 100])
async def test_a_scene_reaches_every_segment_of_a_long_strip(segments: int) -> None:
    cloud = Cloud()
    await cloud.sm.enumerate_devices()
    cloud.first_delay = 0.4
    color = '{"state":"ON","color":{"r":9,"g":0,"b":0}}'
    await cloud.run_loop([(f"{COMMAND_TOPIC}/{n}", color) for n in range(segments)], 2)
    colored = {value["segment"][0] for _, value in cloud.done}
    assert colored == set(range(segments))


@pytest.mark.parametrize("steps", [40, 100])
async def test_a_brightness_fade_does_not_lose_another_command(steps: int) -> None:
    cloud = Cloud()
    await cloud.sm.enumerate_devices()
    cloud.first_delay = 0.4
    fade = [
        (COMMAND_TOPIC, json.dumps({"state": "ON", "brightness": n + 1}))
        for n in range(steps)
    ]
    off = (f"gv2mqtt/switch/{TOPIC}/command/nightlightToggle", "OFF")
    await cloud.run_loop([*fade[:2], off, *fade[2:]], 2)
    assert ("nightlightToggle", 0) in cloud.done


async def test_a_full_queue_drops_a_message_a_later_one_replaces() -> None:
    done: list[tuple[str, str]] = []

    async def handle(topic: str, payload: str) -> None:
        done.append((topic, payload))

    queue = CommandQueue(handle)
    queue.put("gv2mqtt/switch/A/command/x", "OFF")
    for n in range(MAX_WAITING_PER_DEVICE + 10):
        queue.put("gv2mqtt/light/A/command", str(n))
    await queue.join()
    assert len(done) == MAX_WAITING_PER_DEVICE
    assert done[0] == ("gv2mqtt/switch/A/command/x", "OFF")
    assert done[-1] == ("gv2mqtt/light/A/command", str(MAX_WAITING_PER_DEVICE + 9))


@pytest.mark.parametrize(
    "topic",
    [
        "gv2mqtt/number/A/command/Manual/1",
        "gv2mqtt/humidifier/A/set-mode",
        "gv2mqtt/switch/A/command/x",
        "gv2mqtt/A/set-mode-scene",
    ],
)
def test_every_command_topic_of_a_device_shares_its_queue(topic: str) -> None:
    assert device_key(topic) == device_key("gv2mqtt/light/A/command") == "A"


async def test_a_stopped_loop_stops_the_command_it_was_running() -> None:
    cloud = Cloud()
    await cloud.sm.enumerate_devices()
    cloud.first_delay = 0.5
    await cloud.run_loop([(COMMAND_TOPIC, '{"state":"OFF"}')], 0.1)
    await asyncio.sleep(0.7)
    assert cloud.done == []


# --------------------------------------------------------------------- light commands


@pytest.mark.parametrize("refused", ["", "colorRgb"])
async def test_a_half_refused_command_still_publishes_the_state(refused: str) -> None:
    cloud = Cloud()
    await cloud.sm.enumerate_devices()
    cloud.refused = {refused}
    command = '{"state":"ON","brightness":80,"color":{"r":1,"g":2,"b":3}}'
    await cloud.router.dispatch_message(COMMAND_TOPIC, command)
    await cloud.settle()
    assert cloud.state["brightness"] == 80  # the light did change
    assert (cloud.last(STATE_TOPIC) or {}).get("brightness") == 80


@pytest.mark.parametrize("state", ['"OFF"', "false", "0", '""', '"banana"'])
async def test_a_state_that_is_not_on_never_turns_a_light_on(state: str) -> None:
    cloud = Cloud()
    await cloud.sm.enumerate_devices()
    await cloud.router.dispatch_message(COMMAND_TOPIC, f'{{"state":{state}}}')
    await cloud.settle()
    assert ("powerSwitch", 1) not in cloud.done


# ------------------------------------------------------------------------ LAN binding


class Lan:
    """Simulated lights behind the LAN client's sender socket: ip -> [answers scans, status delay]."""

    def __init__(self) -> None:
        self.client: LanClient | None = None
        self.lights: dict[str, tuple[bool, float | None]] = {}

    def sendto(self, data: bytes, addr: tuple[str, int]) -> None:
        command = json.loads(data)["msg"]["cmd"]
        scans, delay = self.lights.get(addr[0], (False, None))
        loop = asyncio.get_running_loop()
        if command == "scan" and scans:
            loop.call_later(0.01, self.scan_reply, addr[0])
        if command == "devStatus" and delay is not None:
            color = {"r": 1, "g": 2, "b": 3}
            status = {
                "onOff": 1,
                "brightness": 70,
                "color": color,
                "colorTemInKelvin": 0,
            }
            loop.call_later(delay, self._receive, addr[0], "devStatus", status)

    def scan_reply(self, ip: str) -> None:
        self._receive(ip, "scan", {"device": LAMP, "sku": "H6072"})

    def _receive(self, ip: str, command: str, data: dict[str, Any]) -> None:
        assert self.client is not None
        datagram = json.dumps({"msg": {"cmd": command, "data": data}}).encode()
        self.client._handle_datagram(datagram, (ip, 4001))


async def _lan(monkeypatch: pytest.MonkeyPatch, cloud: Cloud) -> Lan:
    async def start(self: LanClient, callback: Any) -> None:
        self._on_device_discovered = callback

    monkeypatch.setattr(LanClient, "start", start)
    monkeypatch.setenv("GOVEE_API_KEY", "k")
    monkeypatch.setenv("GOVEE_MQTT_HOST", "h")
    monkeypatch.setenv("GOVEE_LAN_DISCO_TIMEOUT", "0")
    await cloud.sm.enumerate_devices()
    lan = Lan()
    lan.client = await main_mod.start_lan_client(Config(), cloud.sm)
    assert lan.client is not None
    monkeypatch.setattr(lan.client, "_sender_sock", lan)
    return lan


@pytest.mark.parametrize("delay", [0.2, 1.3])
async def test_a_light_that_answers_within_a_polls_wait_gets_lan_control(
    monkeypatch: pytest.MonkeyPatch, delay: float
) -> None:
    cloud = Cloud()
    lan = await _lan(monkeypatch, cloud)
    lan.lights["10.0.0.5"] = (True, delay)
    for _ in range(3):
        lan.scan_reply("10.0.0.5")
        await asyncio.sleep(1.5)
    lamp = cloud.sm.get_device_by_id(LAMP)
    assert lamp is not None and lamp.has_lan


@pytest.mark.parametrize("silent_reply", [False, True])
async def test_a_command_during_a_probe_that_fails_is_not_lost(
    monkeypatch: pytest.MonkeyPatch, silent_reply: bool
) -> None:
    cloud = Cloud()
    lan = await _lan(monkeypatch, cloud)
    if silent_reply:
        lan.scan_reply("10.0.0.66")  # nothing at this address answers a status request
    await asyncio.sleep(0.3)
    await cloud.router.dispatch_message(COMMAND_TOPIC, '{"state":"OFF"}')
    await cloud.settle()
    assert ("powerSwitch", 0) in cloud.done


@pytest.mark.parametrize("misses_one_scan", [False, True])
async def test_a_failed_move_leaves_the_lights_known_state(
    monkeypatch: pytest.MonkeyPatch, misses_one_scan: bool
) -> None:
    cloud = Cloud()
    lan = await _lan(monkeypatch, cloud)
    lan.lights["10.0.0.5"] = (True, 0.01)
    lan.scan_reply("10.0.0.5")
    await asyncio.sleep(0.2)
    lan.lights["10.0.0.5"] = (not misses_one_scan, 0.01)
    lan.lights["10.0.0.66"] = (True, None)
    lan.scan_reply("10.0.0.66")
    await asyncio.sleep(2.5)
    lamp = cloud.sm.get_device_by_id(LAMP)
    assert lamp is not None and lamp.lan_device is not None
    assert lamp.lan_device.ip == "10.0.0.5"
    assert lamp.device_state() is not None


async def test_an_account_reread_during_the_probe_keeps_a_non_light_off_the_lan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cloud = Cloud()
    lan = await _lan(monkeypatch, cloud)
    lan.lights["10.0.0.5"] = (True, 0.3)
    lan.scan_reply("10.0.0.5")
    await asyncio.sleep(0.1)
    lamp = cloud.sm.get_device_by_id(LAMP)
    assert lamp is not None and lamp.http_device_info is not None
    lamp.set_http_device_info(
        lamp.http_device_info.model_copy(update={"device_type": DeviceType.HEATER})
    )
    await asyncio.sleep(0.5)
    assert not lamp.has_lan


async def test_a_lan_answer_restarts_the_count_of_silent_polls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cloud = Cloud()
    cloud.device_ids = []  # the account does not list it: only the LAN does
    monkeypatch.setattr("app.service.state_manager.LAN_POLL_TIMEOUT", 0.05)
    lan = await _lan(monkeypatch, cloud)
    lan.lights["10.0.0.5"] = (True, 0.01)
    lan.scan_reply("10.0.0.5")
    await asyncio.sleep(0.2)
    for answers in (False, False, True, False, False):
        lan.lights["10.0.0.5"] = (True, 0.01 if answers else None)
        await cloud.sm.poll_all_devices()
    assert cloud.sm.get_device_by_id(LAMP) is not None


async def test_an_account_light_that_goes_silent_is_read_from_the_cloud(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cloud = Cloud()
    monkeypatch.setattr("app.service.state_manager.LAN_POLL_TIMEOUT", 0.05)
    lan = await _lan(monkeypatch, cloud)
    lan.lights["10.0.0.5"] = (True, 0.01)
    lan.scan_reply("10.0.0.5")
    await asyncio.sleep(0.2)
    lan.lights["10.0.0.5"] = (True, None)
    for _ in range(5):
        await cloud.sm.poll_all_devices()
    lamp = cloud.sm.get_device_by_id(LAMP)
    assert lamp is not None
    state = lamp.device_state()
    assert state is not None and state.source == "PLATFORM API"
    assert cloud.state_reads == 5  # every silent poll, not only the first few
