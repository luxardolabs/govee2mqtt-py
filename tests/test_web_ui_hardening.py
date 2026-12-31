"""The web UI and API hold against values any LAN host or the cloud can supply.

Device names, ids, IPs and colours reach the page from LAN replies and the Govee
cloud. The page builds rows with DOM calls only, every response carries a content
policy that refuses inline script and framing, and the API serves only values the
parsers coerced.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import web
from pytest_aiohttp import AiohttpClient

from app.device.device import Device
from app.lan_api.models import LanDevice, LanDeviceStatus
from app.service.state_manager import StateManager
from app.web.server import _build_app, default_allowed_hosts

ASSETS = Path(__file__).resolve().parent.parent / "assets"
REAL_ID = "AA:BB:CC:DD:EE:FF:00:11"
HOST = {"Host": "127.0.0.1:8056"}


def _sm_with(*devices: Device) -> StateManager:
    sm = StateManager(api_client=MagicMock())
    for d in devices:
        sm._devices[d.id] = d
    return sm


def _app(sm: Any, assets: Path = ASSETS) -> web.Application:
    router = MagicMock()
    router.notify_device_state = AsyncMock()
    router.refresh_state = AsyncMock()
    return _build_app(sm, router, assets, default_allowed_hosts())


def _lan_sm() -> tuple[StateManager, MagicMock, Device]:
    sm = _sm_with()
    lan_dev = LanDevice.from_scan_response(
        {"device": REAL_ID, "sku": "H6072"}, "10.0.0.66"
    )
    assert lan_dev is not None
    device = sm.get_or_create_device(lan_dev.sku, lan_dev.device)
    device.set_lan_device(lan_dev)
    lan = MagicMock()
    lan.send_color_temperature = AsyncMock()
    lan.send_brightness = AsyncMock()
    lan.query_status = AsyncMock(return_value=None)  # the device does not answer polls
    sm.lan_client = lan
    return sm, lan, device


# ---------------------------------------------------------------- the page


class _Tags(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tags: list[tuple[str, dict[str, str | None]]] = []
        self.inline_script = False
        self._in_script = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, dict(attrs)))
        self._in_script = tag == "script"

    def handle_endtag(self, tag: str) -> None:
        self._in_script = False

    def handle_data(self, data: str) -> None:
        if self._in_script and data.strip():
            self.inline_script = True


def _index() -> _Tags:
    parser = _Tags()
    parser.feed((ASSETS / "index.html").read_text())
    return parser


def test_index_loads_script_and_style_only_from_the_bridge() -> None:
    page = _index()
    refs = [
        attrs.get("src") or attrs.get("href") or ""
        for tag, attrs in page.tags
        if tag in ("script", "link")
    ]
    assert refs, "the page loads its script and styles from files"
    assert all(ref and "//" not in ref and not ref.startswith("/") for ref in refs), (
        refs
    )
    for ref in refs:
        assert (ASSETS / ref).is_file(), ref


def test_index_has_no_inline_script_style_or_handlers() -> None:
    page = _index()
    assert not page.inline_script
    assert not any(tag == "style" for tag, _ in page.tags)
    for tag, attrs in page.tags:
        assert "style" not in attrs, tag
        assert not any(name.startswith("on") for name in attrs), (tag, attrs)


def test_app_js_never_parses_device_data_as_html() -> None:
    source = (ASSETS / "app.js").read_text()
    for sink in (
        r"\.innerHTML\b",
        r"\.outerHTML\b",
        r"insertAdjacentHTML",
        r"document\.write",
        r"\beval\(",
        r"new Function",
    ):
        assert not re.search(sink, source), sink
    assert "setAttribute('on" not in source


def test_a_narrow_screen_can_reach_every_column() -> None:
    boxes = [
        str(attrs.get("class")).split()
        for tag, attrs in _index().tags
        if tag == "div" and "table-box" in str(attrs.get("class"))
    ]
    assert len(boxes) == 1 and "overflow-hidden" not in boxes[0]
    assert re.search(
        r"\.table-box \{ overflow-x: auto; \}", (ASSETS / "app.css").read_text()
    )


# ---------------------------------------------------------------- headers


@pytest.mark.parametrize("path", ["/index.html", "/app.js", "/api/devices"])
async def test_every_response_refuses_framing_and_outside_script(
    aiohttp_client: AiohttpClient, path: str
) -> None:
    client = await aiohttp_client(_app(_sm_with()))
    resp = await client.get(path, headers=HOST)
    assert resp.status == 200
    csp = resp.headers["Content-Security-Policy"]
    assert "frame-ancestors 'none'" in csp
    assert "script-src 'self'" in csp
    assert "'unsafe-inline'" not in csp
    assert resp.headers["X-Frame-Options"] == "DENY"
    assert resp.headers["X-Content-Type-Options"] == "nosniff"


async def test_refused_request_carries_the_headers_too(
    aiohttp_client: AiohttpClient,
) -> None:
    client = await aiohttp_client(_app(_sm_with()))
    resp = await client.get("/index.html", headers={"Host": "evil.example"})
    assert resp.status == 403
    assert resp.headers["X-Frame-Options"] == "DENY"


# ---------------------------------------------------------------- what the API serves


async def test_api_serves_the_reply_sender_as_ip(aiohttp_client: AiohttpClient) -> None:
    sm = _sm_with()
    lan_dev = LanDevice.from_scan_response(
        {"device": REAL_ID, "sku": "H6072", "ip": '<img src=x onerror="alert(1)">'},
        "10.0.0.66",
    )
    assert lan_dev is not None
    sm.get_or_create_device(lan_dev.sku, lan_dev.device).set_lan_device(lan_dev)
    client = await aiohttp_client(_app(sm))
    body = await (await client.get("/api/devices", headers=HOST)).json()
    assert [d["ip"] for d in body] == ["10.0.0.66"]


async def test_api_serves_lan_colour_as_integers(aiohttp_client: AiohttpClient) -> None:
    sm, _lan, device = _lan_sm()
    device.set_lan_device_status(
        LanDeviceStatus.from_status_response(
            {"onOff": 1, "brightness": 50, "color": {"r": 300, "g": 1.5, "b": -2}}
        )
    )
    client = await aiohttp_client(_app(sm))
    body = await (await client.get("/api/devices", headers=HOST)).json()
    assert body[0]["state"]["color"] == {"r": 255, "g": 1, "b": 0}


# ---------------------------------------------------------------- colour temperature


@pytest.mark.parametrize("kelvin", ["-5", "0", "999", "10001", "99999999"])
async def test_colortemp_outside_any_device_range_is_refused(
    aiohttp_client: AiohttpClient, kelvin: str
) -> None:
    sm, lan, _ = _lan_sm()
    client = await aiohttp_client(_app(sm))
    resp = await client.post(
        f"/api/device/{REAL_ID}/colortemp/{kelvin}", json={}, headers=HOST
    )
    assert resp.status == 400
    assert lan.send_color_temperature.call_count == 0


async def test_colortemp_is_clamped_to_the_device_range(
    aiohttp_client: AiohttpClient,
) -> None:
    sm, lan, device = _lan_sm()
    low, high = device.get_color_temperature_range() or (0, 0)
    client = await aiohttp_client(_app(sm))
    for kelvin in (1000, 4000, 10000):
        resp = await client.post(
            f"/api/device/{REAL_ID}/colortemp/{kelvin}", json={}, headers=HOST
        )
        assert resp.status == 200
    sent = [c.args[1] for c in lan.send_color_temperature.call_args_list]
    assert sent == [low, 4000, high]


# ---------------------------------------------------------------- the guard and the static mount


async def test_no_host_origin_or_content_type_form_causes_a_500(
    aiohttp_client: AiohttpClient,
) -> None:
    sm, _, _ = _lan_sm()
    client = await aiohttp_client(_app(sm))
    path = f"/api/device/{REAL_ID}/colortemp/4000"
    statuses: dict[str, int] = {}
    hosts = [
        "",
        "evil.example",
        "evil.example.",
        "EVIL.example",
        "localhost.",
        "LOCALHOST:8056",
        "[::1]:8056",
        "[::ffff:127.0.0.1]",
        "[fe80::1%25eth0]",
        "127.0.0.1.",
        "2130706433",
        "0x7f000001",
        "127.1",
        "a@127.0.0.1",
        "127.0.0.1@evil.example",
        "127.0.0.1 evil.example",
        "[::1",
        "127.0.0.1:99999",
        "xn--",
    ]
    for h in hosts:
        statuses["GET Host=" + repr(h)] = (
            await client.get("/api/devices", headers={"Host": h})
        ).status
    origins = [
        "null",
        "",
        "http://127.0.0.1:8056.evil.example",
        "http://127.0.0.1:8056@evil.example",
        "http://evil.example#@127.0.0.1:8056",
        "http://[::1",
    ]
    for o in origins:
        resp = await client.post(path, json={}, headers={"Origin": o, **HOST})
        statuses["POST Origin=" + repr(o)] = resp.status
        assert resp.status == 403, o
    for ct in [
        "text/plain",
        "application/x-www-form-urlencoded",
        "multipart/form-data; boundary=x",
    ]:
        resp = await client.post(path, data=b"{}", headers={"Content-Type": ct, **HOST})
        assert resp.status == 415, ct
    for site in ["cross-site", "Cross-Site", "same-site"]:
        resp = await client.post(
            path, json={}, headers={"Sec-Fetch-Site": site, **HOST}
        )
        assert resp.status == 403, site
    assert 500 not in statuses.values(), statuses


async def test_static_mount_serves_nothing_outside_assets(
    aiohttp_client: AiohttpClient, tmp_path: Path
) -> None:
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "index.html").write_text("ok")
    (tmp_path / "outside.txt").write_text("outside")
    (assets / "link").symlink_to(tmp_path / "outside.txt")
    client = await aiohttp_client(_app(_sm_with(), assets))
    bodies = {}
    for p in [
        "/index.html",
        "/link",
        "/../outside.txt",
        "/%2e%2e/outside.txt",
        "/..%2Foutside.txt",
    ]:
        resp = await client.get(p, headers=HOST)
        bodies[p] = (resp.status, await resp.text())
    assert bodies["/index.html"] == (200, "ok")
    assert all("outside" not in body for _, body in bodies.values()), bodies
