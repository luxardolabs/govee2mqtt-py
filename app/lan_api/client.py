"""UDP client for Govee LAN API: discovery, control, and status polling."""

from __future__ import annotations

import array
import asyncio
import contextlib
import fcntl
import logging
import socket
import struct
from collections.abc import Callable, Coroutine
from typing import Any

from app.core.log_limit import LogLimit
from app.lan_api.models import (
    CMD_PORT,
    LISTEN_PORT,
    MULTICAST_GROUP,
    SCAN_PORT,
    LanDevice,
    LanDeviceStatus,
    build_brightness_command,
    build_color_rgb_command,
    build_color_temperature_command,
    build_scan_message,
    build_status_request,
    build_turn_command,
    parse_lan_message,
)

logger = logging.getLogger(__name__)

# Exponential backoff for discovery
_INITIAL_BACKOFF = 2.0  # seconds
_MAX_BACKOFF = 60.0

# Status query
_STATUS_RETRY_INTERVAL = 0.35  # 350ms between retries
_STATUS_TIMEOUT = 10.0  # total deadline

# Distinct device ids remembered from scan replies. A reply from a new id past
# this bound is dropped, so a flood of forged ids cannot grow memory without limit.
_MAX_KNOWN_DEVICES = 256

# A reply naming a known device from a new address is checked at most this
# often, in seconds, per (device, sender): one sender's replies cannot use up the
# checks another sender needs.
_MOVE_CHECK_INTERVAL = 5.0
_MAX_MOVE_CHECKS = 1024

# How long a unicast scan waits for the address to answer, in seconds. One
# request is sent: the address may not be a Govee device at all.
_IDENTITY_TIMEOUT = 1.0

# Post-control poll
_POLL_INTERVAL = 0.1  # 100ms
_POLL_TIMEOUT = 5.0

# Callback type: async fn(LanDevice) -> None
# Returns whether the bridge accepted the device at that address.
OnDeviceDiscovered = Callable[[LanDevice], Coroutine[Any, Any, bool]]


class _LanProtocol(asyncio.DatagramProtocol):
    """Receives datagrams on port 4002 and dispatches to the LanClient."""

    def __init__(self, client: LanClient) -> None:
        self._client = client

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        self._client._handle_datagram(data, addr)

    def error_received(self, exc: Exception) -> None:
        logger.warning("LAN protocol error: %s", exc)


class LanClient:
    """Async UDP client for Govee LAN device discovery and control."""

    def __init__(
        self,
        *,
        broadcast_all: bool = False,
        broadcast_global: bool = True,
    ) -> None:
        self._broadcast_all = broadcast_all
        self._broadcast_global = broadcast_global

        # Transport/protocol
        self._listener_transport: asyncio.DatagramTransport | None = None
        self._sender_sock: socket.socket | None = None

        # Discovery
        self._discovery_task: asyncio.Task[None] | None = None
        self._on_device_discovered: OnDeviceDiscovered | None = None
        self._known_devices: dict[str, LanDevice] = {}  # device_id -> LanDevice
        self._backoff = _INITIAL_BACKOFF
        # Scan targets whose last send failed: target -> the errno
        self._scan_failures: dict[str, int | None] = {}

        self._refusals = LogLimit()

        # Status response multiplexing: device_ip -> Queue of LanDeviceStatus
        # Every query waiting on an IP gets each status that IP sends.
        # Scan replies being handled (cancelled at stop)
        self._scan_tasks: set[asyncio.Task[None]] = set()
        # Event-loop time of the last move check, per (device id, sender address)
        self._move_checks: dict[tuple[str, str], float] = {}
        # Device ids whose address is being decided (one decision at a time)
        self._binding: set[str] = set()
        # Unicast scans waiting on an address: ip -> queues of the ids that answered
        self._scan_waiters: dict[str, list[asyncio.Queue[str]]] = {}
        self._status_waiters: dict[str, list[asyncio.Queue[LanDeviceStatus]]] = {}

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self, on_device_discovered: OnDeviceDiscovered) -> None:
        """Bind port 4002, create sender socket, start discovery loop."""
        self._on_device_discovered = on_device_discovered

        loop = asyncio.get_running_loop()

        # Create listener — bind to port 4002 for responses
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        with contextlib.suppress(AttributeError):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        sock.bind(("0.0.0.0", LISTEN_PORT))

        # Join multicast group
        mreq = struct.pack(
            "4s4s",
            socket.inet_aton(MULTICAST_GROUP),
            socket.inet_aton("0.0.0.0"),
        )
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
        sock.setblocking(False)

        transport, _ = await loop.create_datagram_endpoint(
            lambda: _LanProtocol(self),
            sock=sock,
        )
        self._listener_transport = transport

        # Create sender socket — for multicast + broadcast sends
        self._sender_sock = socket.socket(
            socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP
        )
        self._sender_sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        self._sender_sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        self._sender_sock.setblocking(False)

        # Start background discovery
        self._discovery_task = asyncio.create_task(self._discovery_loop())

        logger.info("LAN client started, listening on port %d", LISTEN_PORT)

    async def stop(self) -> None:
        """Cancel tasks and close transports."""
        scans = list(self._scan_tasks)
        for task in scans:
            task.cancel()
        await asyncio.gather(*scans, return_exceptions=True)
        if self._discovery_task:
            self._discovery_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._discovery_task
            self._discovery_task = None

        if self._listener_transport:
            self._listener_transport.close()
            self._listener_transport = None

        if self._sender_sock:
            self._sender_sock.close()
            self._sender_sock = None

        logger.info("LAN client stopped")

    # ------------------------------------------------------------------
    # Discovery
    # ------------------------------------------------------------------

    async def _discovery_loop(self) -> None:
        """Periodically send scan packets with exponential backoff."""
        while True:
            self._send_scan()
            await asyncio.sleep(self._backoff)
            # If no packets were received, increase backoff
            # (backoff is reset in _handle_datagram when any packet arrives)
            self._backoff = min(self._backoff * 2, _MAX_BACKOFF)

    def _send_scan(self) -> None:
        """Send scan to multicast + broadcast addresses."""
        if not self._sender_sock:
            return

        msg = build_scan_message()
        targets: list[str] = [MULTICAST_GROUP]

        if self._broadcast_all:
            targets.extend(self._get_broadcast_addresses())

        if self._broadcast_global:
            targets.append("255.255.255.255")

        for target in targets:
            # swallowed-exceptions: _note_scan_failure warns when a target starts failing
            try:
                self._sender_sock.sendto(msg, (target, SCAN_PORT))
            except OSError as exc:
                self._note_scan_failure(target, exc)
            else:
                self._scan_failures.pop(target, None)

    def _note_scan_failure(self, target: str, exc: OSError) -> None:
        """Warn when a target starts failing or fails differently; scans repeat every few seconds."""
        repeated = self._scan_failures.get(target, 0) == exc.errno
        self._scan_failures[target] = exc.errno
        level = logging.DEBUG if repeated else logging.WARNING
        logger.log(level, "Failed to send scan to %s: %s", target, exc)

    @staticmethod
    def _get_broadcast_addresses() -> list[str]:
        """Get broadcast addresses for all non-loopback IPv4 interfaces."""
        addrs: list[str] = []
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            max_interfaces = 32
            buf = array.array("B", b"\0" * max_interfaces * 40)
            ifconf = struct.pack(
                "iL", buf.buffer_info()[1] * buf.itemsize, buf.buffer_info()[0]
            )
            result = fcntl.ioctl(sock.fileno(), 0x8912, ifconf)  # SIOCGIFCONF
            size = struct.unpack("iL", result)[0]

            for i in range(0, size, 40):
                iface_name = buf[i : i + 16].tobytes().split(b"\0", 1)[0].decode()
                if iface_name == "lo":
                    continue
                # swallowed-exceptions: an interface with no IPv4 address, or gone since it was listed
                with contextlib.suppress(OSError):
                    ifreq = struct.pack("256s", iface_name.encode())
                    brdaddr = fcntl.ioctl(sock.fileno(), 0x8919, ifreq)
                    bcast_ip = socket.inet_ntoa(brdaddr[20:24])
                    if bcast_ip != "0.0.0.0":
                        addrs.append(bcast_ip)
            sock.close()
        except Exception:
            logger.warning(
                "Broadcast-address discovery failed; scanning only the %d address(es) found so far",
                len(addrs),
                exc_info=True,
            )
        return list(set(addrs))

    # ------------------------------------------------------------------
    # Datagram handling
    # ------------------------------------------------------------------

    def _handle_datagram(self, data: bytes, addr: tuple[str, int]) -> None:
        """Dispatch incoming datagram by command type."""
        parsed = parse_lan_message(data)
        if parsed is None:
            return

        # Any packet resets the backoff
        self._backoff = _INITIAL_BACKOFF

        cmd, payload = parsed
        sender_ip = addr[0]

        if cmd == "scan":
            task = asyncio.get_running_loop().create_task(
                self._handle_scan_response(payload, sender_ip)
            )
            self._scan_tasks.add(task)
            task.add_done_callback(self._scan_tasks.discard)
        elif cmd == "devStatus":
            self._handle_status_response(payload, sender_ip)

    async def _handle_scan_response(self, data: dict[str, Any], sender_ip: str) -> None:
        """Process a scan response: bind a new device, or decide whether one moved.

        The LAN protocol has no authentication, so an address is trusted as a
        device only while it answers a scan as that device. A known device stays
        at its address. A reply naming it from another address (checked at most
        every _MOVE_CHECK_INTERVAL per sender) moves it only when the new address
        answers a unicast scan with its id and the current address no longer
        does. One decision per device runs at a time, and only devices the
        bridge accepts are remembered.
        """
        lan_dev = LanDevice.from_scan_response(data, sender_ip)
        if lan_dev is None:
            logger.debug(
                "Ignoring scan reply from %s that is not a Govee device", sender_ip
            )
            return

        for queue in self._scan_waiters.get(sender_ip, []):
            # swallowed-exceptions: past the queue's bound a reply is dropped, so a flood cannot grow it
            with contextlib.suppress(asyncio.QueueFull):
                queue.put_nowait(lan_dev.device)

        device_id = lan_dev.device
        previous = self._known_devices.get(device_id)
        if previous is not None and previous.ip == lan_dev.ip:
            return
        if device_id in self._binding:
            return
        if previous is None:
            if len(self._known_devices) >= _MAX_KNOWN_DEVICES:
                if self._refusals.allows("too-many-known"):
                    logger.warning(
                        "Ignoring LAN device %s at %s: %d devices already known",
                        device_id,
                        sender_ip,
                        _MAX_KNOWN_DEVICES,
                    )
                return
        else:
            if lan_dev.sku != previous.sku:
                logger.debug(
                    "Ignoring reply from %s claiming %s as %s (it is %s)",
                    sender_ip,
                    device_id,
                    lan_dev.sku,
                    previous.sku,
                )
                return
            now = asyncio.get_running_loop().time()
            key = (device_id, sender_ip)
            last_check = self._move_checks.get(key)
            if last_check is not None and now - last_check < _MOVE_CHECK_INTERVAL:
                return
            if len(self._move_checks) >= _MAX_MOVE_CHECKS:
                self._move_checks = {
                    k: t
                    for k, t in self._move_checks.items()
                    if now - t < _MOVE_CHECK_INTERVAL
                }
                if len(self._move_checks) >= _MAX_MOVE_CHECKS:
                    return  # too many senders at once: drop until checks age out
            self._move_checks[key] = now

        self._binding.add(device_id)
        try:
            if previous is not None:
                if not await self.address_answers_as(lan_dev.ip, device_id):
                    logger.debug(
                        "Ignoring LAN reply from %s for %s: that address does not answer as it",
                        sender_ip,
                        device_id,
                    )
                    return
                if await self.address_answers_as(previous.ip, device_id):
                    if self._refusals.allows("still-answers"):
                        logger.warning(
                            "Ignoring LAN reply from %s for %s: it still answers at %s",
                            sender_ip,
                            device_id,
                            previous.ip,
                        )
                    return
            accepted = True
            if self._on_device_discovered:
                try:
                    accepted = await self._on_device_discovered(lan_dev)
                except Exception as exc:
                    logger.exception(
                        "Error in discovery callback for %s: %s", device_id, exc
                    )
                    accepted = False
            if accepted:
                self._known_devices[device_id] = lan_dev
                if previous is not None:
                    logger.warning(
                        "LAN device %s moved from %s to %s",
                        device_id,
                        previous.ip,
                        lan_dev.ip,
                    )
        finally:
            self._binding.discard(device_id)

    def forget(self, device_id: str) -> None:
        """Drop *device_id*'s LAN binding, so only a new reply can bind it again."""
        self._known_devices.pop(device_id, None)

    async def address_answers_as(
        self, ip: str, device_id: str, timeout: float | None = None
    ) -> bool:
        """Whether *ip* answers one unicast scan with *device_id* within *timeout*
        (default _IDENTITY_TIMEOUT)."""
        if timeout is None:
            timeout = _IDENTITY_TIMEOUT
        queue: asyncio.Queue[str] = asyncio.Queue(maxsize=8)
        self._scan_waiters.setdefault(ip, []).append(queue)
        try:
            if self._sender_sock is None:
                return False
            try:
                self._sender_sock.sendto(build_scan_message(), (ip, SCAN_PORT))
            except OSError as exc:
                logger.debug("Failed to send scan to %s: %s", ip, exc)
                return False
            deadline = asyncio.get_running_loop().time() + timeout
            while (remaining := deadline - asyncio.get_running_loop().time()) > 0:
                try:
                    answered = await asyncio.wait_for(queue.get(), timeout=remaining)
                except TimeoutError:
                    return False
                if answered == device_id:
                    return True
            return False
        finally:
            waiters = self._scan_waiters.get(ip, [])
            if queue in waiters:
                waiters.remove(queue)
            if not waiters:
                self._scan_waiters.pop(ip, None)

    def _handle_status_response(self, data: dict[str, Any], sender_ip: str) -> None:
        """Deliver a devStatus to the waiter for this IP, if one is waiting."""
        queues = self._status_waiters.get(sender_ip)
        if not queues:
            return
        try:
            status = LanDeviceStatus.from_status_response(data)
        except ValueError as exc:
            logger.debug("Ignoring malformed devStatus from %s: %s", sender_ip, exc)
            return
        for queue in queues:
            # swallowed-exceptions: a full queue means this waiter already holds an answer
            with contextlib.suppress(asyncio.QueueFull):
                queue.put_nowait(status)

    # ------------------------------------------------------------------
    # Control commands — fire-and-forget UDP to device:4003
    # ------------------------------------------------------------------

    def _send_to_device(self, ip: str, data: bytes) -> None:
        if not self._sender_sock:
            logger.warning("LAN client not started, cannot send to %s", ip)
            return
        try:
            self._sender_sock.sendto(data, (ip, CMD_PORT))
        except OSError as exc:
            logger.warning("Failed to send LAN command to %s: %s", ip, exc)

    async def send_turn(self, ip: str, on: bool) -> None:
        self._send_to_device(ip, build_turn_command(on))

    async def send_brightness(self, ip: str, percent: int) -> None:
        self._send_to_device(ip, build_brightness_command(percent))

    async def send_color_rgb(self, ip: str, r: int, g: int, b: int) -> None:
        self._send_to_device(ip, build_color_rgb_command(r, g, b))

    async def send_color_temperature(self, ip: str, kelvin: int) -> None:
        self._send_to_device(ip, build_color_temperature_command(kelvin))

    # ------------------------------------------------------------------
    # Status querying
    # ------------------------------------------------------------------

    def _remove_waiter(self, ip: str, queue: asyncio.Queue[LanDeviceStatus]) -> None:
        queues = self._status_waiters.get(ip, [])
        if queue in queues:
            queues.remove(queue)
        if not queues:
            self._status_waiters.pop(ip, None)

    async def query_status(
        self,
        lan_dev: LanDevice,
        timeout: float = _STATUS_TIMEOUT,
        retry_interval: float = _STATUS_RETRY_INTERVAL,
    ) -> LanDeviceStatus | None:
        """Send devStatus, resending every *retry_interval* until a response or *timeout*.

        Returns the status or None if timed out. A *retry_interval* of at least
        *timeout* sends exactly one request.
        """
        ip = lan_dev.ip
        queue: asyncio.Queue[LanDeviceStatus] = asyncio.Queue(maxsize=8)
        self._status_waiters.setdefault(ip, []).append(queue)

        try:
            deadline = asyncio.get_event_loop().time() + timeout
            while asyncio.get_event_loop().time() < deadline:
                self._send_to_device(ip, build_status_request())
                try:
                    status = await asyncio.wait_for(queue.get(), timeout=retry_interval)
                    return status
                except TimeoutError:
                    continue
            return None
        finally:
            self._remove_waiter(ip, queue)

    async def poll_until_match(
        self,
        lan_dev: LanDevice,
        predicate: Callable[[LanDeviceStatus], bool],
        timeout: float = _POLL_TIMEOUT,
    ) -> LanDeviceStatus | None:
        """Post-control: poll LAN at 100ms intervals until predicate matches.

        Returns the matching status, or the last status if timed out.
        """
        ip = lan_dev.ip
        queue: asyncio.Queue[LanDeviceStatus] = asyncio.Queue(maxsize=32)
        self._status_waiters.setdefault(ip, []).append(queue)

        last_status: LanDeviceStatus | None = None
        try:
            deadline = asyncio.get_event_loop().time() + timeout
            while asyncio.get_event_loop().time() < deadline:
                self._send_to_device(ip, build_status_request())
                try:
                    status = await asyncio.wait_for(queue.get(), timeout=_POLL_INTERVAL)
                    last_status = status
                    if predicate(status):
                        return status
                except TimeoutError:
                    continue
            return last_status
        finally:
            self._remove_waiter(ip, queue)

    # ------------------------------------------------------------------
    # Accessors
    # ------------------------------------------------------------------

    def get_lan_device(self, device_id: str) -> LanDevice | None:
        return self._known_devices.get(device_id)

    @property
    def discovered_count(self) -> int:
        return len(self._known_devices)
