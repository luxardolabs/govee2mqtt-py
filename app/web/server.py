"""Web UI: aiohttp REST API + static file serving."""

from __future__ import annotations

import ipaddress
import logging
import re
import socket
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import idna
from aiohttp import web
from aiohttp.web_log import AccessLogger

from app.device.device import Device
from app.hass.router import HassRouter
from app.health.check import PROBE_HEADER, PROBE_TOKEN
from app.service.state_manager import StateManager
from app.web.connection_limit import (
    IDLE_CONNECTION_SECONDS,
    LimitedTCPSite,
    limit_waiting_device_requests,
)

# Typed application keys (aiohttp >=3.9): a str key raises NotAppKeyWarning and loses the value type.
STATE_MANAGER_KEY = web.AppKey("state_manager", StateManager)
ROUTER_KEY = web.AppKey("router", HassRouter)

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# Fetch Metadata: where a browser says a request comes from another site's page, the API refuses
# it. Browsers send the header only to HTTPS and localhost origins, so over plain HTTP to a LAN
# address it is absent: the cost of a read such as /scenes is bounded by the scene cache instead
# (platform_api.client), and a state change by the JSON-POST rule.
_FOREIGN_SITES = frozenset({"cross-site", "same-site"})

Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]

logger = logging.getLogger(__name__)


def device_to_json(device: Device) -> dict[str, Any]:
    """Serialize a device to the JSON shape used by the API."""
    state = device.device_state()
    ip = device.lan_device.ip if device.lan_device else None

    result: dict[str, Any] = {
        "sku": device.sku,
        "id": device.id,
        "name": device.name(),
        "ip": ip,
        "has_lan": device.has_lan,
        "online": device.is_online() if device.reachability_is_known() else None,
        "state": None,
    }

    if state is not None and device.is_known():
        result["state"] = {
            "on": state.on,
            "online": device.is_online(),
            "brightness": state.brightness,
            "color": {"r": state.color.r, "g": state.color.g, "b": state.color.b},
            "kelvin": state.kelvin,
            "scene": state.scene,
            "source": state.source,
            "updated": state.updated.isoformat(),
        }

    return result


def parse_color_hex(hex_str: str) -> tuple[int, int, int]:
    """Parse a hex color string (with or without #) into (r, g, b).

    Raises ValueError on invalid input.
    """
    hex_str = hex_str.lstrip("#")
    if len(hex_str) != 6:
        raise ValueError(f"Invalid hex color: must be 6 hex digits, got '{hex_str}'")
    if not re.fullmatch(r"[0-9a-fA-F]{6}", hex_str):
        raise ValueError(f"Invalid hex color: '{hex_str}' contains non-hex characters")
    r, g, b = bytes.fromhex(hex_str)
    return r, g, b


def _parse_number(text: str) -> int:
    """A plain whole number, sign allowed: int() alone also takes "1_0" and " 10 "."""
    if not re.fullmatch(r"-?[0-9]{1,9}", text):
        raise ValueError(f"not a whole number: {text[:32]!r}")
    return int(text)


def _canonical_host(host: str) -> str:
    """One spelling per host: lowercase, no trailing dot, the IDNA-2008 A-label a browser sends.

    Hosts are compared as A-labels, never decoded: IDNA-2003 (Python's `idna` codec) maps
    \u00df to "ss", which would make the distinct domain bo\u00df.com pass for boss.com. A
    Unicode name is encoded with UTS #46 non-transitional processing, as browsers do; a name
    it cannot encode is kept as given, and so matches nothing a browser sends.
    """
    host = host.strip().rstrip(".").lower()
    if host.isascii():
        return host
    try:
        return idna.encode(host, uts46=True, transitional=False).decode("ascii")
    except idna.IDNAError:
        return host


def default_allowed_hosts(extra: frozenset[str] = frozenset()) -> frozenset[str]:
    """Host names the UI answers to besides IP literals: localhost, this machine's name, extras.

    A machine named `box.example.com` is also reached as `box`, which its network completes. No
    web page arrives under that name: a public domain has a dot.
    """
    name = socket.gethostname()
    short = name.partition(".")[0]
    own = {n for label in (name, short) if label for n in (label, f"{label}.local")}
    return frozenset(_canonical_host(h) for h in {"localhost", *own, *extra})


def _host_allowed(host: str | None, allowed_hosts: frozenset[str]) -> bool:
    """An IP literal, or a name the operator allowed. A DNS-rebinding page arrives under its own name."""
    if not host:
        return False
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return _canonical_host(host) in allowed_hosts
    return True


def _origin_allowed(
    origin: str, request_host: str, allowed_hosts: frozenset[str]
) -> bool:
    """The page's own origin, or a host the operator listed (a reverse proxy rewrites Host).

    Only listed hosts count, never any IP literal: a page served by another LAN device has an
    IP origin, so an IP is accepted here only when GOVEE_HTTP_ALLOWED_HOSTS names it.
    """
    try:
        parts = urlsplit(origin)
        name = parts.hostname
    except ValueError:  # an Origin no browser sends ("http://[::1"): refused, not a 500
        return False
    if parts.netloc.lower() == request_host.lower():
        return True
    if not name:
        return False
    return _canonical_host(name) in allowed_hosts


def _request_guard(
    allowed_hosts: frozenset[str],
) -> Callable[..., Awaitable[web.StreamResponse]]:
    """Refuse DNS-rebinding (foreign Host) and cross-site requests that change device state.

    A mutating call must be a POST with a JSON body: a cross-site page cannot send
    `Content-Type: application/json` without a CORS preflight, which this server never grants,
    so an <img>, link or <form> on another site cannot drive the devices.
    """

    @web.middleware
    async def guard(request: web.Request, handler: Handler) -> web.StreamResponse:
        try:
            host = (
                request.url.raw_host
            )  # yarl's encoded host: the A-label a browser sends
        except ValueError:  # a Host IDNA cannot encode (UnicodeError is a ValueError)
            raise web.HTTPBadRequest(text="malformed Host header") from None
        if not _host_allowed(host, allowed_hosts):
            logger.warning("Refused request for unexpected Host %r", request.host)
            raise web.HTTPForbidden(text="unexpected Host header")
        if (
            request.path.startswith("/api/")
            and request.headers.get("Sec-Fetch-Site", "").lower() in _FOREIGN_SITES
        ):
            raise web.HTTPForbidden(text="cross-site request refused")
        if request.method not in _SAFE_METHODS:
            if request.content_type != "application/json":
                raise web.HTTPUnsupportedMediaType(
                    text="state-changing requests must be application/json"
                )
            origin = request.headers.get("Origin")
            if origin is not None and not _origin_allowed(
                origin, request.host, allowed_hosts
            ):
                logger.warning(
                    "Refused cross-origin %s from %r", request.method, origin
                )
                raise web.HTTPForbidden(text="cross-origin request refused")
        return await handler(request)

    return guard


# Every response forbids framing (clickjacking) and loads script, style and data only
# from the bridge itself. The UI builds its rows with DOM calls, so it needs no inline
# script, and CSSOM style writes are not inline styles under this policy.
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
        "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


async def _set_security_headers(
    _request: web.Request, response: web.StreamResponse
) -> None:
    response.headers.update(SECURITY_HEADERS)
    # A browser otherwise reuses the page's files unasked for a tenth of their age, and after an
    # upgrade runs the old script against the new bridge. Unchanged files answer 304.
    response.headers.setdefault("Cache-Control", "no-cache")


def _build_app(
    state_manager: StateManager,
    router: HassRouter,
    assets_path: Path,
    allowed_hosts: frozenset[str] | None = None,
) -> web.Application:
    """Build the aiohttp application with all routes."""
    hosts = default_allowed_hosts() if allowed_hosts is None else allowed_hosts
    app = web.Application(
        middlewares=[_request_guard(hosts), limit_waiting_device_requests()]
    )
    app.on_response_prepare.append(_set_security_headers)

    # Store references for handlers
    app[STATE_MANAGER_KEY] = state_manager
    app[ROUTER_KEY] = router

    # API routes
    app.router.add_get("/", handle_root)
    app.router.add_get("/api/devices", handle_devices)
    app.router.add_get("/api/device/{id}/scenes", handle_device_scenes)
    app.router.add_post("/api/device/{id}/power/{action}", handle_power)
    app.router.add_post("/api/device/{id}/brightness/{level}", handle_brightness)
    app.router.add_post("/api/device/{id}/colortemp/{kelvin}", handle_colortemp)
    app.router.add_post("/api/device/{id}/color/{hex}", handle_color)
    app.router.add_post("/api/device/{id}/scene/{scene}", handle_scene)

    # Static files (assets/)
    if assets_path.is_dir():
        app.router.add_static("/", assets_path, show_index=False)

    return app


def _resolve_device(request: web.Request) -> Device:
    """Resolve a device from the URL {id} parameter. Raises 404 if not found."""
    sm: StateManager = request.app[STATE_MANAGER_KEY]
    device_id = request.match_info["id"]
    device = sm.resolve_device(device_id)
    if device is None:
        raise web.HTTPNotFound(text=f"Device not found: {device_id}")
    return device


async def handle_root(request: web.Request) -> web.Response:
    raise web.HTTPFound("/index.html")


async def handle_devices(request: web.Request) -> web.Response:
    sm: StateManager = request.app[STATE_MANAGER_KEY]
    devices = sorted(sm.all_devices(), key=lambda d: d.name().lower())
    data = [device_to_json(d) for d in devices]
    return web.json_response(data)


async def handle_device_scenes(request: web.Request) -> web.Response:
    device = _resolve_device(request)
    sm: StateManager = request.app[STATE_MANAGER_KEY]
    try:
        if device.http_device_info is None:
            return web.json_response([])
        scenes = await sm.api_client.list_scene_names(device.http_device_info)
        return web.json_response(scenes)
    except Exception:
        logger.warning(
            "Listing scenes for %s failed; returning none", device, exc_info=True
        )
        return web.json_response([])


async def handle_power(request: web.Request) -> web.Response:
    device = _resolve_device(request)
    action = request.match_info["action"].lower()
    if action not in ("on", "off"):
        raise web.HTTPBadRequest(text="action must be 'on' or 'off'")

    sm: StateManager = request.app[STATE_MANAGER_KEY]
    hass_router: HassRouter = request.app[ROUTER_KEY]
    on = action == "on"
    await sm.device_power_on(device, on)
    await hass_router.refresh_state(device)
    return web.json_response(device_to_json(device))


async def handle_brightness(request: web.Request) -> web.Response:
    device = _resolve_device(request)
    try:
        level = _parse_number(request.match_info["level"])
    except ValueError as exc:
        raise web.HTTPBadRequest(text="brightness must be an integer") from exc
    if not 0 <= level <= 100:
        raise web.HTTPBadRequest(text="brightness must be 0-100")

    sm: StateManager = request.app[STATE_MANAGER_KEY]
    hass_router: HassRouter = request.app[ROUTER_KEY]
    await sm.device_set_brightness(device, level)
    await hass_router.refresh_state(device)
    return web.json_response(device_to_json(device))


async def handle_colortemp(request: web.Request) -> web.Response:
    device = _resolve_device(request)
    try:
        kelvin = _parse_number(request.match_info["kelvin"])
    except ValueError as exc:
        raise web.HTTPBadRequest(text="kelvin must be an integer") from exc
    if not 1000 <= kelvin <= 10000:
        raise web.HTTPBadRequest(text="kelvin must be 1000-10000")

    sm: StateManager = request.app[STATE_MANAGER_KEY]
    hass_router: HassRouter = request.app[ROUTER_KEY]
    await sm.device_set_color_temperature(device, kelvin)
    await hass_router.refresh_state(device)
    return web.json_response(device_to_json(device))


async def handle_color(request: web.Request) -> web.Response:
    device = _resolve_device(request)
    hex_str = request.match_info["hex"]
    try:
        r, g, b = parse_color_hex(hex_str)
    except ValueError as exc:
        raise web.HTTPBadRequest(text=str(exc)) from exc

    sm: StateManager = request.app[STATE_MANAGER_KEY]
    hass_router: HassRouter = request.app[ROUTER_KEY]
    await sm.device_set_color_rgb(device, r, g, b)
    await hass_router.refresh_state(device)
    return web.json_response(device_to_json(device))


async def handle_scene(request: web.Request) -> web.Response:
    device = _resolve_device(request)
    scene = request.match_info["scene"]

    sm: StateManager = request.app[STATE_MANAGER_KEY]
    hass_router: HassRouter = request.app[ROUTER_KEY]
    await sm.device_set_scene(device, scene)
    await hass_router.refresh_state(device)
    return web.json_response(device_to_json(device))


# aiohttp spends this twice on a request still running (once for the handler, once
# for its task), so shutdown waits at most 2 s for requests in flight.
WEB_SHUTDOWN_TIMEOUT = 1.0


class _AccessLog(AccessLogger):
    """aiohttp's access log without the heartbeat's own requests, one every few seconds."""

    def log(
        self, request: web.BaseRequest, response: web.StreamResponse, time: float
    ) -> None:
        heartbeat = request.headers.get(PROBE_HEADER) == PROBE_TOKEN
        if not (heartbeat and response.status == 200):
            super().log(request, response, time)


async def start_web_server(
    state_manager: StateManager,
    router: HassRouter,
    port: int,
    assets_path: Path,
    allowed_hosts: frozenset[str] = frozenset(),
) -> web.AppRunner:
    """Start the web server. Returns the runner for cleanup."""
    app = _build_app(
        state_manager, router, assets_path, default_allowed_hosts(allowed_hosts)
    )
    runner = web.AppRunner(
        app,
        shutdown_timeout=WEB_SHUTDOWN_TIMEOUT,
        access_log_class=_AccessLog,
        keepalive_timeout=IDLE_CONNECTION_SECONDS,
        # No handler reads a request body, and a small compressed one can inflate to gigabytes.
        auto_decompress=False,
    )
    await runner.setup()
    site = LimitedTCPSite(runner, "0.0.0.0", port)
    await site.start()
    logger.info("Web UI available at http://0.0.0.0:%d", port)
    return runner
