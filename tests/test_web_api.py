"""Tests for the web UI API."""

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import web
from pytest_aiohttp import AiohttpClient

from app.core.color import DeviceColor
from app.device.device import Device
from app.device.state import DeviceState
from app.lan_api.models import LanDevice
from app.platform_api.models import (
    DeviceCapability,
    DeviceCapabilityKind,
    DeviceParameters,
    DeviceType,
    EnumOption,
    HttpDeviceInfo,
)
from app.web.server import (
    _build_app,
    _host_allowed,
    default_allowed_hosts,
    device_to_json,
    parse_color_hex,
)


def _make_device(
    sku: str = "H6072",
    device_id: str = "AA:BB:CC:DD:EE:FF:00:11",
    name: str = "Floor Lamp 1",
) -> Device:
    """Create a test device with HTTP info."""
    device = Device(sku, device_id)
    device.set_http_device_info(
        HttpDeviceInfo(
            sku=sku,
            device=device_id,
            device_name=name,
            device_type=DeviceType.LIGHT,
            capabilities=[
                DeviceCapability(
                    kind=DeviceCapabilityKind.ON_OFF,
                    instance="powerSwitch",
                    parameters=DeviceParameters(
                        data_type="ENUM",
                        options=[
                            EnumOption(name="on", value=1),
                            EnumOption(name="off", value=0),
                        ],
                    ),
                ),
            ],
        )
    )
    return device


# ------------------------------------------------------------------
# device_to_json serialization
# ------------------------------------------------------------------


class TestDeviceToJson:
    def test_basic_shape(self) -> None:
        device = _make_device()
        data = device_to_json(device)
        assert data["sku"] == "H6072"
        assert data["id"] == "AA:BB:CC:DD:EE:FF:00:11"
        assert data["name"] == "Floor Lamp 1"
        assert data["ip"] is None
        assert data["has_lan"] is False
        assert data["state"] is None

    def test_with_lan_device(self) -> None:
        device = _make_device()
        device.set_lan_device(
            LanDevice(ip="192.0.2.54", device="AA:BB:CC:DD:EE:FF:00:11", sku="H6072")
        )
        data = device_to_json(device)
        assert data["ip"] == "192.0.2.54"
        assert data["has_lan"] is True

    def test_state_shape(self, monkeypatch: pytest.MonkeyPatch) -> None:
        device = _make_device()
        # Manually inject a mock state
        ts = datetime(2026, 3, 27, 5, 0, 0, tzinfo=UTC)

        def mock_state() -> DeviceState:
            return DeviceState(
                on=True,
                light_on=True,
                brightness=80,
                color=DeviceColor(r=255, g=128, b=0),
                kelvin=0,
                source="LAN",
                updated=ts,
            )

        monkeypatch.setattr(device, "device_state", mock_state)
        data = device_to_json(device)
        state = data["state"]
        assert state["on"] is True
        assert state["brightness"] == 80
        assert state["color"] == {"r": 255, "g": 128, "b": 0}
        assert state["kelvin"] == 0
        assert state["source"] == "LAN"
        assert "2026-03-27" in state["updated"]

    def test_no_state_returns_none(self) -> None:
        device = _make_device()
        data = device_to_json(device)
        assert data["state"] is None


# ------------------------------------------------------------------
# Color hex parsing
# ------------------------------------------------------------------


class TestParseColorHex:
    def test_valid_hex(self) -> None:
        assert parse_color_hex("FF8000") == (255, 128, 0)

    def test_with_hash(self) -> None:
        assert parse_color_hex("#00FF00") == (0, 255, 0)

    def test_lowercase(self) -> None:
        assert parse_color_hex("ab12cd") == (171, 18, 205)

    def test_black(self) -> None:
        assert parse_color_hex("000000") == (0, 0, 0)

    def test_white(self) -> None:
        assert parse_color_hex("FFFFFF") == (255, 255, 255)

    def test_invalid_length(self) -> None:
        with pytest.raises(ValueError, match="6 hex digits"):
            parse_color_hex("FFF")

    def test_invalid_chars(self) -> None:
        with pytest.raises(ValueError, match="non-hex"):
            parse_color_hex("GGHHII")

    def test_empty(self) -> None:
        with pytest.raises(ValueError, match="6 hex digits"):
            parse_color_hex("")


# ------------------------------------------------------------------
# Device list sorting
# ------------------------------------------------------------------


class TestDeviceSorting:
    def test_sorted_by_name(self) -> None:
        devices = [
            _make_device(name="Zzz Lamp", device_id="DD:00:00:00:00:00:00:01"),
            _make_device(name="Alpha Light", device_id="DD:00:00:00:00:00:00:02"),
            _make_device(name="Middle Bulb", device_id="DD:00:00:00:00:00:00:03"),
        ]
        sorted_devices = sorted(devices, key=lambda d: d.name().lower())
        names = [d.name() for d in sorted_devices]
        assert names == ["Alpha Light", "Middle Bulb", "Zzz Lamp"]


# ------------------------------------------------------------------
# aiohttp route tests
# ------------------------------------------------------------------


def _make_state_manager() -> MagicMock:
    """A mock StateManager holding two lamps; tests assert on it directly."""
    sm = MagicMock()
    sm.all_devices.return_value = [
        _make_device(name="Lamp A", device_id="DD:00:00:00:00:00:00:01"),
        _make_device(name="Lamp B", device_id="DD:00:00:00:00:00:00:02"),
    ]
    sm.resolve_device.return_value = _make_device()
    sm.device_power_on = AsyncMock()
    sm.poll_device = AsyncMock()
    return sm


def _make_test_app(
    assets_path: Path,
    allowed_hosts: frozenset[str] = frozenset(),
    sm: MagicMock | None = None,
) -> web.Application:
    """Build a test aiohttp app with a mock state manager and router."""
    if sm is None:
        sm = _make_state_manager()
    router = MagicMock()
    router.notify_device_state = AsyncMock()
    router.refresh_state = AsyncMock()

    # An empty per-test assets dir (no static files needed for API tests)
    return _build_app(sm, router, assets_path, default_allowed_hosts(allowed_hosts))


@pytest.fixture
def sm() -> MagicMock:
    return _make_state_manager()


@pytest.fixture
def app(tmp_path: Path, sm: MagicMock) -> web.Application:
    return _make_test_app(tmp_path, sm=sm)


class TestWebRoutes:
    async def test_root_redirects(
        self, aiohttp_client: AiohttpClient, app: web.Application
    ) -> None:
        client = await aiohttp_client(app)
        resp = await client.get("/", allow_redirects=False)
        assert resp.status == 302
        assert resp.headers["Location"] == "/index.html"

    async def test_devices_endpoint(
        self, aiohttp_client: AiohttpClient, app: web.Application
    ) -> None:
        client = await aiohttp_client(app)
        resp = await client.get("/api/devices")
        assert resp.status == 200
        data = await resp.json()
        assert len(data) == 2
        # Sorted by name
        assert data[0]["name"] == "Lamp A"
        assert data[1]["name"] == "Lamp B"

    async def test_power_on(
        self, aiohttp_client: AiohttpClient, app: web.Application, sm: MagicMock
    ) -> None:
        client = await aiohttp_client(app)
        resp = await client.post(
            "/api/device/AA:BB:CC:DD:EE:FF:00:11/power/on", json={}
        )
        assert resp.status == 200
        sm.device_power_on.assert_called_once()
        assert sm.device_power_on.call_args[0][1] is True

    async def test_power_off(
        self, aiohttp_client: AiohttpClient, app: web.Application, sm: MagicMock
    ) -> None:
        client = await aiohttp_client(app)
        resp = await client.post(
            "/api/device/AA:BB:CC:DD:EE:FF:00:11/power/off", json={}
        )
        assert resp.status == 200
        sm.device_power_on.assert_called_once()
        assert sm.device_power_on.call_args[0][1] is False

    async def test_power_invalid_action(
        self, aiohttp_client: AiohttpClient, app: web.Application
    ) -> None:
        client = await aiohttp_client(app)
        resp = await client.post(
            "/api/device/AA:BB:CC:DD:EE:FF:00:11/power/toggle", json={}
        )
        assert resp.status == 400

    async def test_device_not_found(
        self, aiohttp_client: AiohttpClient, tmp_path: Path
    ) -> None:
        sm = _make_state_manager()
        sm.resolve_device.return_value = None
        app = _make_test_app(tmp_path, sm=sm)
        client = await aiohttp_client(app)
        resp = await client.post("/api/device/NONEXISTENT/power/on", json={})
        assert resp.status == 404


class TestWebSecurity:
    """The UI is on the LAN with no login: other sites must not be able to drive the devices."""

    POWER_ON = "/api/device/AA:BB:CC:DD:EE:FF:00:11/power/on"

    async def test_get_no_longer_changes_state(
        self, aiohttp_client: AiohttpClient, app: web.Application, sm: MagicMock
    ) -> None:
        client = await aiohttp_client(app)
        # what an <img src=...> on any page would send
        resp = await client.get(self.POWER_ON)
        # no GET route remains: the static catch-all answers 404 (405 if it were not mounted)
        assert resp.status in {404, 405}
        sm.device_power_on.assert_not_called()

    async def test_form_post_is_refused(
        self, aiohttp_client: AiohttpClient, app: web.Application, sm: MagicMock
    ) -> None:
        client = await aiohttp_client(app)
        # a cross-site <form method=post> sends a simple content type, no preflight
        resp = await client.post(self.POWER_ON, data={"x": "1"})
        assert resp.status == 415
        sm.device_power_on.assert_not_called()

    async def test_foreign_origin_is_refused(
        self, aiohttp_client: AiohttpClient, app: web.Application, sm: MagicMock
    ) -> None:
        client = await aiohttp_client(app)
        resp = await client.post(
            self.POWER_ON, json={}, headers={"Origin": "https://evil.example"}
        )
        assert resp.status == 403
        sm.device_power_on.assert_not_called()

    async def test_same_origin_post_is_allowed(
        self, aiohttp_client: AiohttpClient, app: web.Application, sm: MagicMock
    ) -> None:
        client = await aiohttp_client(app)
        origin = f"http://{client.host}:{client.port}"
        resp = await client.post(self.POWER_ON, json={}, headers={"Origin": origin})
        assert resp.status == 200
        sm.device_power_on.assert_called_once()

    @pytest.mark.parametrize(
        "path", ["/api/devices", "/api/device/AA:BB:CC:DD:EE:FF:00:11/power/on"]
    )
    async def test_rebinding_host_is_refused(
        self, aiohttp_client: AiohttpClient, app: web.Application, path: str
    ) -> None:
        client = await aiohttp_client(app)
        # a DNS-rebinding page reaches this server under the attacker's own name
        resp = await client.request(
            "POST" if "power" in path else "GET",
            path,
            json={},
            headers={"Host": "rebind.evil.example"},
        )
        assert resp.status == 403

    async def test_configured_hostname_is_allowed(
        self, aiohttp_client: AiohttpClient, tmp_path: Path
    ) -> None:
        app = _make_test_app(tmp_path, allowed_hosts=frozenset({"govee.lan"}))
        client = await aiohttp_client(app)
        resp = await client.get("/api/devices", headers={"Host": "govee.lan:8056"})
        assert resp.status == 200

    SCENES = "/api/device/AA:BB:CC:DD:EE:FF:00:11/scenes"

    async def test_cross_site_read_cannot_spend_cloud_quota(
        self, aiohttp_client: AiohttpClient, app: web.Application, sm: MagicMock
    ) -> None:
        # an <img src=http://<ip>:8056/api/device/<id>/scenes> on any page: each hit is a
        # Govee cloud call; the browser marks it Sec-Fetch-Site: cross-site
        sm.api_client.list_scene_names = AsyncMock(return_value=["Sunrise"])
        client = await aiohttp_client(app)
        for site in ("cross-site", "same-site"):
            resp = await client.get(
                self.SCENES, headers={"Sec-Fetch-Site": site, "Sec-Fetch-Dest": "image"}
            )
            assert resp.status == 403
        sm.api_client.list_scene_names.assert_not_called()

    @pytest.mark.parametrize("site", ["same-origin", "none", None])
    async def test_own_page_and_scripts_still_read(
        self,
        aiohttp_client: AiohttpClient,
        app: web.Application,
        sm: MagicMock,
        site: str | None,
    ) -> None:
        sm.api_client.list_scene_names = AsyncMock(return_value=["Sunrise"])
        client = await aiohttp_client(app)
        headers = (
            {} if site is None else {"Sec-Fetch-Site": site}
        )  # None: curl, HA, scripts
        resp = await client.get(self.SCENES, headers=headers)
        assert resp.status == 200
        assert await resp.json() == ["Sunrise"]

    async def test_reverse_proxy_origin_for_an_allowed_name(
        self, aiohttp_client: AiohttpClient, tmp_path: Path
    ) -> None:
        # nginx `proxy_pass http://127.0.0.1:8056;` in front of https://govee.lan: Host is the
        # upstream address, Origin is the name the browser used
        app = _make_test_app(tmp_path, allowed_hosts=frozenset({"govee.lan"}))
        client = await aiohttp_client(app)
        resp = await client.post(
            self.POWER_ON,
            json={},
            headers={"Host": "127.0.0.1:8056", "Origin": "https://govee.lan"},
        )
        assert resp.status == 200

    @pytest.mark.parametrize(
        "origin",
        [
            "https://evil.example",
            "http://192.168.1.50",
            "https://govee.lan.evil.example",
        ],
    )
    async def test_proxy_allowance_is_not_any_origin(
        self, aiohttp_client: AiohttpClient, tmp_path: Path, origin: str
    ) -> None:
        app = _make_test_app(tmp_path, allowed_hosts=frozenset({"govee.lan"}))
        client = await aiohttp_client(app)
        resp = await client.post(
            self.POWER_ON, json={}, headers={"Host": "127.0.0.1:8056", "Origin": origin}
        )
        assert resp.status == 403

    async def test_unencodable_host_is_a_bad_request_not_a_crash(
        self, aiohttp_client: AiohttpClient, app: web.Application
    ) -> None:
        client = await aiohttp_client(app)
        reader, writer = await asyncio.open_connection(client.host, client.port)
        writer.write(
            b"GET /api/devices HTTP/1.1\r\nHost: a\xe2\x80\xa8b\r\nConnection: close\r\n\r\n"
        )
        await writer.drain()
        status_line = await reader.readline()
        writer.close()
        assert status_line.startswith(b"HTTP/1.1 400"), status_line

    async def test_idna_name_works_direct_and_behind_a_proxy(
        self, aiohttp_client: AiohttpClient, tmp_path: Path
    ) -> None:
        # browsers send IDNA names as punycode in both Host and Origin; the operator may list
        # either spelling
        for entry in ("bücher.lan", "xn--bcher-kva.lan"):
            app = _make_test_app(tmp_path, allowed_hosts=frozenset({entry}))
            client = await aiohttp_client(app)
            direct = await client.get(
                "/api/devices", headers={"Host": "xn--bcher-kva.lan:8056"}
            )
            assert direct.status == 200, entry
            proxied = await client.post(
                self.POWER_ON,
                json={},
                headers={
                    "Host": "127.0.0.1:8056",
                    "Origin": "https://xn--bcher-kva.lan",
                },
            )
            assert proxied.status == 200, entry

    async def test_sharp_s_lookalike_is_not_the_listed_ss_name(
        self, aiohttp_client: AiohttpClient, tmp_path: Path
    ) -> None:
        # bo\u00df.com is a different IDNA-2008 domain from boss.com: a rebinding page under
        # govee.xn--bo-hia.com must not pass for the listed govee.boss.com
        app = _make_test_app(tmp_path, allowed_hosts=frozenset({"govee.boss.com"}))
        client = await aiohttp_client(app)
        resp = await client.get(
            "/api/devices", headers={"Host": "govee.xn--bo-hia.com:8056"}
        )
        assert resp.status == 403
        resp = await client.post(
            self.POWER_ON, json={}, headers={"Host": "govee.xn--bo-hia.com:8056"}
        )
        assert resp.status == 403

    @pytest.mark.parametrize("entry", ["xn--strae-oqa.lan", "stra\u00dfe.lan"])
    async def test_sharp_s_name_works_as_the_browser_sends_it(
        self, aiohttp_client: AiohttpClient, tmp_path: Path, entry: str
    ) -> None:
        # a browser sends stra\u00dfe.lan as xn--strae-oqa.lan in Host and Origin; the operator may
        # list either spelling
        app = _make_test_app(tmp_path, allowed_hosts=frozenset({entry}))
        client = await aiohttp_client(app)
        direct = await client.get(
            "/api/devices", headers={"Host": "xn--strae-oqa.lan:8056"}
        )
        assert direct.status == 200
        proxied = await client.post(
            self.POWER_ON,
            json={},
            headers={"Host": "127.0.0.1:8056", "Origin": "https://xn--strae-oqa.lan"},
        )
        assert proxied.status == 200

    @pytest.mark.parametrize("origin", ["http://[::1", "http://a]b"])
    async def test_malformed_origin_is_refused_not_a_server_error(
        self,
        aiohttp_client: AiohttpClient,
        app: web.Application,
        sm: MagicMock,
        origin: str,
    ) -> None:
        client = await aiohttp_client(app)
        resp = await client.post(self.POWER_ON, json={}, headers={"Origin": origin})
        assert resp.status == 403
        sm.device_power_on.assert_not_called()

    async def test_proxy_forwarding_host_with_its_port_keeps_controls_working(
        self, aiohttp_client: AiohttpClient, app: web.Application, sm: MagicMock
    ) -> None:
        # nginx `proxy_set_header Host $http_host;` in front, browsed by IP on a non-default port
        client = await aiohttp_client(app)
        resp = await client.post(
            self.POWER_ON,
            json={},
            headers={"Host": "192.168.1.5:8080", "Origin": "http://192.168.1.5:8080"},
        )
        assert resp.status == 200
        sm.device_power_on.assert_called_once()

    async def test_a_listed_ip_is_accepted_as_a_proxy_origin(
        self, aiohttp_client: AiohttpClient, tmp_path: Path
    ) -> None:
        app = _make_test_app(tmp_path, allowed_hosts=frozenset({"192.168.1.5"}))
        client = await aiohttp_client(app)
        resp = await client.post(
            self.POWER_ON,
            json={},
            headers={"Host": "127.0.0.1:8056", "Origin": "http://192.168.1.5:8080"},
        )
        assert resp.status == 200


def test_host_allowed_rules() -> None:
    allowed = frozenset({"govee.lan"})
    assert _host_allowed("192.168.1.20", allowed)
    assert _host_allowed("::1", allowed)
    assert _host_allowed("GOVEE.LAN", allowed)
    assert not _host_allowed("evil.example", allowed)
    assert not _host_allowed(None, allowed)
    assert {"localhost"} <= default_allowed_hosts()


@pytest.mark.parametrize(
    ("host", "status"),
    [
        ("box.example.com", 200),
        ("box", 200),
        ("BOX:8056", 200),
        ("box.local", 200),
        ("box.example.com.local", 200),
        ("example.com", 403),
        ("box.example.org", 403),
        ("box.evil.com", 403),
        ("evil.box", 403),
        ("box.local.evil.com", 403),
        ("boxx", 403),
        ("bo", 403),
    ],
)
async def test_a_machine_is_reached_by_its_full_and_its_short_name_only(
    host: str,
    status: int,
    tmp_path: Path,
    aiohttp_client: AiohttpClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("app.web.server.socket.gethostname", lambda: "box.example.com")
    client = await aiohttp_client(_make_test_app(tmp_path))
    response = await client.get("/api/devices", headers={"Host": host})
    assert response.status == status


@pytest.mark.parametrize("name", ["", ".example.com"])
def test_a_machine_without_a_first_label_adds_no_empty_name(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.web.server.socket.gethostname", lambda: name)
    assert not {"", ".local"} & default_allowed_hosts()
