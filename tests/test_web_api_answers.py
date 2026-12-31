"""What the web API answers and sends on, each case beside one that differs only in the fault.

The real app, StateManager, HassRouter and GoveeApiClient run here; only the cloud
(httpx.MockTransport), the MQTT publisher and the IoT client are stand-ins.
"""

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from aiohttp.test_utils import TestClient
from pytest_aiohttp import AiohttpClient

from app.device.device import Device
from app.hass.router import HassRouter
from app.iot_api.models import parse_iot_packet
from app.lan_api.models import LanDeviceStatus
from app.platform_api.client import GoveeApiClient
from app.service.state_manager import StateManager
from app.web.server import _build_app

ASSETS = Path(__file__).resolve().parent.parent / "assets"
LIGHT = "AA:BB:CC:DD:EE:FF:00:11"
FAN = "AA:BB:CC:DD:EE:FF:00:22"
CAPTURED = Path(__file__).parent / "test_data" / "list_devices_issue4.json"
KIND = "devices.capabilities."


def _enum(kind: str, instance: str, options: list[dict[str, Any]]) -> dict[str, Any]:
    parameters = {"dataType": "ENUM", "options": options}
    return {"type": KIND + kind, "instance": instance, "parameters": parameters}


def _integer(kind: str, instance: str) -> dict[str, Any]:
    parameters = {"dataType": "INTEGER"}
    return {"type": KIND + kind, "instance": instance, "parameters": parameters}


POWER = _enum(
    "on_off", "powerSwitch", [{"name": "on", "value": 1}, {"name": "off", "value": 0}]
)
SCENES = _enum(
    "dynamic_scene",
    "lightScene",
    [
        {"name": "Rainbow", "value": {"id": 1}},
        {"name": "rainbow", "value": {"id": 2}},
        {"name": "Sunset", "value": {"id": 3}},
    ],
)
DEVICES = [
    {
        "sku": "H9999",
        "device": LIGHT,
        "deviceName": "Lamp",
        "type": "devices.types.light",
        "capabilities": [
            POWER,
            _integer("range", "brightness"),
            _integer("color_setting", "colorRgb"),
            SCENES,
        ],
    },
    next(
        dict(d, device=FAN)
        for d in json.loads(CAPTURED.read_text())["data"]
        if d["sku"] == "H7111"
    ),
]


class _Bridge:
    """The app on a scripted cloud: what it answers is set by the test."""

    def __init__(self) -> None:
        self.controls: list[dict[str, Any]] = []
        self.control_status = 200
        self.control_code = 200
        self.online = True
        self.api = GoveeApiClient("test-key")
        self.api._client = httpx.AsyncClient(
            base_url="https://example.invalid",
            transport=httpx.MockTransport(self._answer),
        )
        self.sm = StateManager(self.api)
        self.client: TestClient[Any, Any]

    def _answer(self, req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/user/devices"):
            listing = {"code": 200, "message": "success", "data": DEVICES}
            return httpx.Response(200, json=listing)
        asked = json.loads(req.content)["payload"]
        if req.url.path.endswith("/device/control"):
            self.controls.append(asked["capability"])
            body = {"requestId": "r", "msg": "answer", "code": self.control_code}
            return httpx.Response(self.control_status, json=body)
        capabilities: list[dict[str, Any]] = []
        if req.url.path.endswith("/device/state"):
            state = {
                "online": self.online,
                "powerSwitch": 1,
                "brightness": 80,
                "colorRgb": 0xFF0000,
            }
            capabilities = [
                {"type": KIND + "x", "instance": name, "state": {"value": value}}
                for name, value in state.items()
            ]
        payload = {
            "sku": asked["sku"],
            "device": asked["device"],
            "capabilities": capabilities,
        }
        body = {"requestId": "r", "msg": "success", "code": 200, "payload": payload}
        return httpx.Response(200, json=body)

    def device(self, device_id: str) -> Device:
        device = self.sm.get_device_by_id(device_id)
        assert device is not None
        return device

    async def post(self, device_id: str, suffix: str) -> int:
        resp = await self.client.post(f"/api/device/{device_id}/{suffix}", json={})
        return resp.status

    async def shown(self, device_id: str) -> dict[str, Any]:
        """The device as the page reads it."""
        resp = await self.client.get("/api/devices")
        rows: list[dict[str, Any]] = await resp.json()
        return next(row for row in rows if row["id"] == device_id)


@pytest.fixture
async def bridge(aiohttp_client: AiohttpClient) -> AsyncIterator[_Bridge]:
    b = _Bridge()
    await b.sm.enumerate_devices()
    mqtt = MagicMock()
    mqtt.publish_json = AsyncMock()
    router = HassRouter(mqtt, b.sm)
    b.client = await aiohttp_client(_build_app(b.sm, router, ASSETS))
    yield b
    await router.close()
    await b.sm.close()
    await b.api.close()


@pytest.mark.parametrize(
    ("status", "code", "accepted"),
    [(200, 200, True), (400, 400, False), (200, 400, False)],
    ids=["accepted", "http-400", "code-400-in-an-http-200"],
)
async def test_a_command_the_cloud_refuses_is_not_reported_as_done(
    bridge: _Bridge, status: int, code: int, accepted: bool
) -> None:
    """The Platform API carries its verdict in the body's `code`, under an HTTP 200 too."""
    # the device's colors are known first: a scene is dropped when they change
    await bridge.sm.poll_device(bridge.device(LIGHT))
    bridge.control_status, bridge.control_code = status, code
    assert (await bridge.post(FAN, "power/on") == 200) is accepted
    assert (await bridge.post(LIGHT, "scene/Sunset") == 200) is accepted
    active = bridge.device(LIGHT)._active_scene
    assert (active is not None) is accepted


@pytest.mark.parametrize(
    "suffix", ["power/on", "brightness/50", "color/ff0000", "colortemp/3000"]
)
async def test_a_fan_is_sent_only_commands_it_has(bridge: _Bridge, suffix: str) -> None:
    """With IoT on, a light command to an appliance must be refused, as it is without IoT."""
    iot = MagicMock()
    for name in (
        "request_status",
        "send_power",
        "send_brightness",
        "send_color_rgb",
        "send_color_temperature",
    ):
        setattr(iot, name, AsyncMock())
    bridge.sm.iot_client = iot
    bridge.device(FAN).undoc_device_topic = "GD/fan"
    has_it = suffix.startswith("power")
    assert (await bridge.post(FAN, suffix) == 200) is has_it
    light_commands = (
        iot.send_brightness.await_count
        + iot.send_color_rgb.await_count
        + iot.send_color_temperature.await_count
    )
    assert light_commands == 0


@pytest.mark.parametrize(
    ("name", "scene_id"), [("Rainbow", 1), ("Sunset", 3), ("rainbow", 2)]
)
async def test_the_scene_picked_is_the_scene_sent(
    bridge: _Bridge, name: str, scene_id: int
) -> None:
    """Both spellings are in the page's list: each must run its own scene."""
    assert await bridge.post(LIGHT, f"scene/{name}") == 200
    assert [c["value"] for c in bridge.controls] == [{"id": scene_id}]


@pytest.mark.parametrize("online", [True, False])
async def test_the_api_says_whether_the_cloud_reports_a_device_offline(
    bridge: _Bridge, online: bool
) -> None:
    bridge.online = online
    await bridge.sm.poll_device(bridge.device(LIGHT))
    state = (await bridge.shown(LIGHT))["state"]
    assert state["on"] is True  # the last value the cloud holds
    assert state.get("online", True) is online


@pytest.mark.parametrize(
    "push",
    [
        {"onOff": 1, "brightness": 80, "color": {"r": 255, "g": 0, "b": 0}},
        {"onOff": 1},
    ],
    ids=["full", "partial"],
)
async def test_a_first_iot_push_keeps_the_values_it_does_not_carry(
    bridge: _Bridge, push: dict[str, Any]
) -> None:
    device = bridge.device(LIGHT)
    await bridge.sm.poll_device(device)
    packet = parse_iot_packet(
        json.dumps({"sku": "H9999", "device": LIGHT, "state": push})
    )
    assert packet is not None
    device.apply_iot_packet(packet)
    state = (await bridge.shown(LIGHT))["state"]
    assert (state["brightness"], state["color"]["r"]) == (80, 255)


@pytest.mark.parametrize("path", ["/index.html", "/app.js", "/ui.css"])
async def test_a_browser_asks_for_the_page_again_after_an_upgrade(
    bridge: _Bridge, path: str
) -> None:
    """Without Cache-Control a browser reuses a file for a tenth of its age, unasked."""
    resp = await bridge.client.get(path)
    assert resp.status == 200
    assert resp.headers.get("Cache-Control") == "no-cache"


@pytest.mark.parametrize(
    ("value", "status"), [("ff0000", 200), ("gggggg", 400), ("+1-2+3", 400)]
)
async def test_only_six_hex_digits_are_a_color(
    bridge: _Bridge, value: str, status: int
) -> None:
    assert await bridge.post(LIGHT, f"color/{value}") == status
    assert len(bridge.controls) == (1 if status == 200 else 0)


async def test_an_iot_push_keeps_what_the_lan_said_since_the_last_one(
    bridge: _Bridge,
) -> None:
    device = bridge.device(LIGHT)

    def push(state: dict[str, Any]) -> None:
        packet = parse_iot_packet(
            json.dumps({"sku": "H9999", "device": LIGHT, "state": state})
        )
        assert packet is not None
        device.apply_iot_packet(packet)

    push({"onOff": 1, "brightness": 80, "color": {"r": 255, "g": 0, "b": 0}})
    lan = {"onOff": 1, "brightness": 30, "color": {"r": 0, "g": 0, "b": 255}}
    device.set_lan_device_status(LanDeviceStatus.from_status_response(lan))
    push({"onOff": 1})
    state = (await bridge.shown(LIGHT))["state"]
    assert (state["brightness"], state["color"]["b"]) == (30, 255)


@pytest.mark.parametrize(("value", "status"), [("10", 200), ("1_0", 400), ("+10", 400)])
async def test_only_a_plain_number_is_a_brightness(
    bridge: _Bridge, value: str, status: int
) -> None:
    assert await bridge.post(LIGHT, f"brightness/{value}") == status
