"""Device registry, control methods, and periodic polling."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from app.device.device import CLOUD_SETTLE_TIME, Device
from app.device.quirks import resolve_quirk
from app.platform_api.client import GoveeApiClient
from app.platform_api.models import DeviceType, HttpDeviceInfo

if TYPE_CHECKING:
    from app.iot_api.client import IotClient
    from app.lan_api.client import LanClient
    from app.undoc_api.client import GoveeUndocApi

logger = logging.getLogger(__name__)

# How many device polls run at once in poll_all_devices.
POLL_CONCURRENCY = 8

# How long a periodic poll waits for a LAN device's status before falling back
# (a device on the LAN answers within a fraction of a second).
LAN_POLL_TIMEOUT = 3.0

# A device only LAN replies named is dropped after this many polls in a row without an answer:
# its address may be forged, and each poll sends that address several datagrams.
MAX_SILENT_LAN_POLLS = 3

# A device is no longer used once this many account re-reads in a row do not list it: one
# incomplete answer from the cloud must not take away a device that works.
MAX_MISSED_ACCOUNT_READS = 3

# A light read over the LAN or IoT has its extra switches read from the cloud this often, in
# seconds: neither of the two reports them, and every cloud read costs the account's daily quota.
SWITCH_READ_INTERVAL = 1800.0
# ... and this soon after a failed read
SWITCH_READ_RETRY = 300.0

# A light that no longer answers over the LAN or IoT is looked up in the cloud, which alone says
# that it is offline. The second lookup comes soon after the first, as the cloud notices late;
# after that they are spaced out, for each costs the account's daily quota. In seconds.
SILENT_LOOKUP_SOON = 300.0
SILENT_LOOKUP_INTERVAL = 900.0

# The color-temperature range for a device with no quirk and no Platform API
# capability to say otherwise (the quirks table's default).
DEFAULT_COLOR_TEMP_RANGE = (2000, 9000)

# The least time between the starts of two Platform API state reads of one
# device, in seconds.
PLATFORM_STATE_MIN_INTERVAL = 5.0


class StateManager:
    """Central registry of devices and the control interface."""

    def __init__(
        self,
        api_client: GoveeApiClient,
        temperature_scale: str = "C",
    ) -> None:
        self._api_client = api_client
        self._devices: dict[str, Device] = {}
        self._device_locks: dict[str, asyncio.Lock] = {}
        self._lan_client: LanClient | None = None
        self._iot_client: IotClient | None = None
        self._undoc_api: GoveeUndocApi | None = None
        self.temperature_scale: str = temperature_scale  # "C" or "F"
        # Platform API state reads, one queue per device (see _read_platform_state)
        self._platform_read_at: dict[
            str, float
        ] = {}  # loop time each last read started
        self._pending_reads: dict[str, asyncio.Task[bool]] = {}
        self._read_locks: dict[str, asyncio.Lock] = {}
        self._read_tasks: set[asyncio.Task[bool]] = set()  # queued and running reads
        self._light_reads: set[str] = (
            set()
        )  # pending reads that also count for the light
        self._switch_read_due: dict[
            str, float
        ] = {}  # loop time of the next switch read
        self._switches_unreported: set[str] = set()  # the cloud has no value for theirs
        self._removed_ids: set[str] = set()  # left the account while the bridge runs
        self._closed = False

    @property
    def api_client(self) -> GoveeApiClient:
        return self._api_client

    @property
    def lan_client(self) -> LanClient | None:
        return self._lan_client

    @lan_client.setter
    def lan_client(self, client: LanClient | None) -> None:
        self._lan_client = client

    @property
    def iot_client(self) -> IotClient | None:
        return self._iot_client

    @iot_client.setter
    def iot_client(self, client: IotClient | None) -> None:
        self._iot_client = client

    @property
    def undoc_api(self) -> GoveeUndocApi | None:
        return self._undoc_api

    @undoc_api.setter
    def undoc_api(self, api: GoveeUndocApi | None) -> None:
        self._undoc_api = api

    # ------------------------------------------------------------------
    # Device registry
    # ------------------------------------------------------------------

    def get_or_create_device(self, sku: str, device_id: str) -> Device:
        """Get an existing device or create a new one."""
        if device_id not in self._devices:
            self._devices[device_id] = Device(sku, device_id)
        return self._devices[device_id]

    def get_device_by_id(self, device_id: str) -> Device | None:
        return self._devices.get(device_id)

    def all_devices(self) -> list[Device]:
        return list(self._devices.values())

    def resolve_device(self, identifier: str) -> Device | None:
        """Resolve a device by ID, topic-safe ID, or name (case-insensitive)."""
        # Direct ID match
        if identifier in self._devices:
            return self._devices[identifier]

        # Topic-safe ID match
        for dev in self._devices.values():
            if dev.topic_safe_id() == identifier:
                return dev

        # Name match (case-insensitive)
        identifier_lower = identifier.lower()
        for dev in self._devices.values():
            if dev.name().lower() == identifier_lower:
                return dev

        return None

    def _get_lock(self, device_id: str) -> asyncio.Lock:
        if device_id not in self._device_locks:
            self._device_locks[device_id] = asyncio.Lock()
        return self._device_locks[device_id]

    # ------------------------------------------------------------------
    # Device enumeration from API
    # ------------------------------------------------------------------

    # SKUs that are virtual groups, not real devices
    VIRTUAL_SKUS = {"SameModeGroup", "DreamViewScenic"}

    # A group made in the Govee app takes commands, but the cloud refuses every state query
    # for it, and each one costs the account's daily quota.
    COMMAND_ONLY_SKUS = {"GeneralGroup"}

    async def enumerate_devices(self) -> None:
        """Fetch device list from the Platform API and update registry."""
        logger.info("Querying platform API for device list")
        devices = await self._api_client.get_devices()
        self._count_missing_devices({info.device for info in devices})
        skipped = 0
        for info in devices:
            self._removed_ids.discard(info.device)
            if info.sku in self.VIRTUAL_SKUS:
                skipped += 1
                continue
            device = self.get_or_create_device(info.sku, info.device)
            device.sku = info.sku  # the account names the model, not a LAN reply
            device.set_http_device_info(info)
            lan_sku = device.lan_device.sku if device.lan_device else info.sku
            if info.device_type != DeviceType.LIGHT or lan_sku != info.sku:
                # Only lights use LAN control, and a LAN reply must name the model
                # the account lists: otherwise the device is cloud-only.
                if device.lan_device is not None:
                    logger.warning(
                        "Dropping LAN control of %s: not a LAN light", device
                    )
                device.clear_lan_device()
                if self._lan_client is not None:
                    self._lan_client.forget(device.id)
        logger.info(
            "Discovered %d devices (%d virtual groups skipped)",
            len(devices) - skipped,
            skipped,
        )

    def _count_missing_devices(self, listed: set[str]) -> None:
        """Stop using a device that MAX_MISSED_ACCOUNT_READS re-reads in a row do not list."""
        for device in self.all_devices():
            if device.http_device_info is None:
                continue
            if device.id in listed or device.id in self._api_client.listed_device_ids:
                device.missed_account_reads = 0
                continue
            device.missed_account_reads += 1
            if device.missed_account_reads >= MAX_MISSED_ACCOUNT_READS:
                logger.warning(
                    "No longer using %s: the account does not list it", device
                )
                self._removed_ids.add(device.id)
                self._drop(device)

    def was_removed(self, device_id: str) -> bool:
        """Whether the account listed *device_id* earlier in this run and has stopped."""
        return device_id in self._removed_ids

    # ------------------------------------------------------------------
    # LAN helpers
    # ------------------------------------------------------------------

    def _can_use_lan(self, device: Device) -> bool:
        """True if device has LAN and the LAN client is available."""
        return (
            self._lan_client is not None
            and device.has_lan
            and device.lan_device is not None
        )

    def _can_use_iot(self, device: Device) -> bool:
        """True if IoT client is set and device has an IoT topic its model answers on."""
        quirk = resolve_quirk(device.sku)
        return (
            self._iot_client is not None
            and device.undoc_device_topic is not None
            and (quirk is None or quirk.iot_api_supported)
        )

    def _can_use_iot_as_light(self, device: Device) -> bool:
        """IoT brightness and color commands are for lights: an appliance's own controls
        go through the cloud, which refuses the ones it does not have."""
        return device.device_type() == DeviceType.LIGHT and self._can_use_iot(device)

    # ------------------------------------------------------------------
    # Polling
    # ------------------------------------------------------------------

    async def poll_device(self, device: Device) -> bool:
        """Fetch current state — prefer LAN, then IoT, then Platform API."""
        requested, device.lookup_requested = device.lookup_requested, False
        # Try LAN first (saves Platform API quota)
        if self._can_use_lan(device):
            try:
                bound = device.lan_device
                assert bound is not None
                assert self._lan_client is not None
                status = await self._lan_client.query_status(
                    bound, timeout=LAN_POLL_TIMEOUT
                )
                if status is not None and device.lan_device is bound:
                    device.set_lan_device_status(status)
                    device.set_last_polled()
                    device.silent_lan_polls = 0
                    return True
                device.silent_lan_polls += 1
                if (
                    device.http_device_info is None
                    and device.silent_lan_polls >= MAX_SILENT_LAN_POLLS
                ):
                    logger.info(
                        "Forgetting %s: it no longer answers on the LAN", device
                    )
                    self.forget_lan_only_device(device)
                    return False
            except Exception:
                logger.warning(
                    "LAN poll failed for %s; falling back to the next transport",
                    device,
                    exc_info=True,
                )

        # Try IoT (async push — response comes via MQTT listener)
        if self._can_use_iot(device):
            try:
                assert self._iot_client is not None
                assert device.undoc_device_topic is not None
                await self._iot_client.request_status(device.undoc_device_topic)
                if device.device_type() == DeviceType.LIGHT and (
                    device.is_known() or not device.is_online()
                ):
                    if not device.reported_recently() and (
                        requested or self._silent_light_is_due(device)
                    ):
                        return await self._look_up_silent_light(device, requested)
                    device.set_last_polled()
                    return True  # IoT will push state asynchronously
                # An IoT push holds only a light's state, and a light may never send a
                # complete one: read an appliance, or a light not read yet, from the cloud.
            except Exception:
                logger.warning(
                    "IoT poll failed for %s; falling back to the next transport",
                    device,
                    exc_info=True,
                )

        # Fall back to Platform API
        if not device.http_device_info:
            return False
        return await self._read_platform_state(device)

    def _silent_light_is_due(self, device: Device) -> bool:
        """Whether a light that has stopped answering is to be looked up in the cloud again."""
        last = device.looked_up_at
        if last is None and device.reported_at is None:
            last = device.cloud_read_at  # it never answered: its first read counts
        soon = device.lookups_while_silent < 2
        interval = SILENT_LOOKUP_SOON if soon else SILENT_LOOKUP_INTERVAL
        return last is None or time.monotonic() - last >= interval

    async def _look_up_silent_light(self, device: Device, requested: bool) -> bool:
        """Ask the cloud whether it is offline.

        The cloud's other values are older than the light's own, so the first answer leaves
        those alone. A light still silent at the next lookup shows what the cloud has. A lookup
        the user asked for, or one that failed, does not count as one of the early ones.
        """
        first = device.lookups_while_silent == 0 and not requested
        device.looked_up_at = time.monotonic()
        read = await self._read_platform_state(
            device, switches_only=first and device.has_own_report()
        )
        if read and not requested and not device.reported_recently():
            device.lookups_while_silent += 1
        return read

    def _switch_read_is_due(self, device: Device) -> bool:
        return (
            bool(device.extra_switches())
            and device.id not in self._switches_unreported
            and device.device_type() == DeviceType.LIGHT
            and (self._can_use_lan(device) or self._can_use_iot(device))
            and asyncio.get_running_loop().time()
            >= self._switch_read_due.get(device.id, 0.0)
        )

    async def read_due_switches(self) -> list[Device]:
        """Read the extra switches of the lights whose turn it is; returns those read."""
        gate = asyncio.Semaphore(POLL_CONCURRENCY)

        async def read_one(device: Device) -> bool:
            async with gate:
                return await self._read_platform_state(device, switches_only=True)

        due = [d for d in self.all_devices() if self._switch_read_is_due(d)]
        results = await asyncio.gather(*(read_one(device) for device in due))
        return [device for device, read in zip(due, results, strict=True) if read]

    async def _read_platform_state(
        self, device: Device, *, switches_only: bool = False
    ) -> bool:
        """Read *device*'s state from the Platform API through its one queued read.

        Every request (periodic poll, refresh, post-command refresh) joins the
        device's pending read, which starts once the previous read has finished
        and at least PLATFORM_STATE_MIN_INTERVAL after it started. A burst costs
        one read of the shared daily quota, a request is always answered by a
        read that starts after it, and results apply in the order they were read.
        """
        if self._closed or device.sku in self.COMMAND_ONLY_SKUS:
            return False
        if not switches_only:
            self._light_reads.add(device.id)
        pending = self._pending_reads.get(device.id)
        if pending is None or pending.done():
            pending = asyncio.create_task(self._queued_read(device))
            self._pending_reads[device.id] = pending
            self._read_tasks.add(pending)
            pending.add_done_callback(self._read_tasks.discard)
        # shield: one caller giving up does not cancel the read the others share
        return await asyncio.shield(pending)

    async def close(self) -> None:
        """Stop Platform API reads (shutdown): cancel queued and running ones, refuse new."""
        self._closed = True
        reads = list(self._read_tasks)
        self._pending_reads.clear()
        for task in reads:
            task.cancel()
        await asyncio.gather(*reads, return_exceptions=True)

    async def _queued_read(self, device: Device) -> bool:
        lock = self._read_locks.setdefault(device.id, asyncio.Lock())
        async with lock:
            loop = asyncio.get_running_loop()
            last_start = self._platform_read_at.get(device.id)
            if last_start is not None:
                wait = last_start + PLATFORM_STATE_MIN_INTERVAL - loop.time()
                if wait > 0:
                    await asyncio.sleep(wait)
            # The read starts now: a later request queues the next one.
            if self._pending_reads.get(device.id) is asyncio.current_task():
                del self._pending_reads[device.id]
            started = loop.time()
            self._platform_read_at[device.id] = started
            switches_only = device.id not in self._light_reads
            self._light_reads.discard(device.id)
            info = device.http_device_info
            if info is None:
                return False
            asked_at = time.monotonic()
            try:
                state = await self._api_client.get_device_state(info)
            except Exception as exc:
                logger.warning("Failed to poll %s: %s", device, exc)
                if (
                    switches_only
                    and self._switch_read_due.get(device.id, 0.0) <= started
                ):
                    self._switch_read_due[device.id] = loop.time() + SWITCH_READ_RETRY
                return False
            switches_only = switches_only or device.outranks(state, asked_at)
            device.set_http_device_state(state, switches_only=switches_only)
            if device.cloud_leaves_switches_empty():
                self._switches_unreported.add(device.id)
            else:
                self._switches_unreported.discard(device.id)
            if self._switch_read_due.get(device.id, 0.0) <= started:
                self._switch_read_due[device.id] = started + SWITCH_READ_INTERVAL
            if not switches_only:
                device.set_last_polled()
            return True

    async def poll_all_devices(
        self, publish: Callable[[Device], Awaitable[None]] | None = None
    ) -> None:
        """Poll state for all registered devices, a few at a time.

        *publish* gets each device when its own poll ends, so that one the cloud is slow to
        answer about does not hold back the others.

        A LAN device that does not answer holds its poll for the LAN timeout, so
        polls run concurrently (bounded by POLL_CONCURRENCY) and one silent device
        does not hold back every other device's state.
        """
        gate = asyncio.Semaphore(POLL_CONCURRENCY)

        async def poll_one(device: Device) -> None:
            async with gate:
                # one odd answer does not keep the others from being published
                try:
                    await self.poll_device(device)
                except Exception:
                    logger.exception("Could not poll %s", device)
                device.poll_tried = True
            if publish is not None:
                try:
                    await publish(device)
                except Exception:
                    logger.exception("Could not publish the state of %s", device)

        await asyncio.gather(
            *(
                poll_one(device)
                for device in self.all_devices()
                if device.http_device_info is not None or device.has_lan
            )
        )

    def topic_id_taken(self, device_id: str) -> bool:
        """Whether another device already answers to *device_id*'s MQTT topic id."""
        topic_id = device_id.replace(":", "").replace(" ", "").upper()
        return any(
            d.id != device_id and d.topic_safe_id().upper() == topic_id
            for d in self._devices.values()
        )

    def forget_lan_only_device(self, device: Device) -> None:
        """Drop a device only LAN replies named, so it is sent nothing until it replies again."""
        if device.http_device_info is None:
            self._drop(device)

    def _drop(self, device: Device) -> None:
        device.clear_lan_device()
        self._devices.pop(device.id, None)
        if self._lan_client is not None:
            self._lan_client.forget(device.id)

    def lan_only_device_count(self) -> int:
        """Devices known only from LAN replies (the account does not list them)."""
        return sum(1 for d in self._devices.values() if d.http_device_info is None)

    # ------------------------------------------------------------------
    # Control methods — LAN first, Platform API fallback
    # ------------------------------------------------------------------

    def _get_http_info(self, device: Device) -> HttpDeviceInfo:
        if not device.http_device_info:
            raise ValueError(f"No HTTP device info for {device}")
        return device.http_device_info

    async def device_power_on(self, device: Device, on: bool) -> None:
        """Turn a device on or off."""
        lock = self._get_lock(device.id)
        async with lock:
            if self._can_use_lan(device):
                try:
                    assert device.lan_device is not None
                    assert self._lan_client is not None
                    await self._lan_client.send_turn(device.lan_device.ip, on)
                    logger.info("LAN: set %s power=%s", device, on)
                    return
                except Exception:
                    logger.warning(
                        "LAN power failed for %s; falling back to the next transport",
                        device,
                        exc_info=True,
                    )

            if self._can_use_iot(device):
                try:
                    assert self._iot_client is not None
                    assert device.undoc_device_topic is not None
                    await self._iot_client.send_power(
                        device.undoc_device_topic, on, device.sku
                    )
                    logger.info("IoT: set %s power=%s", device, on)
                    return
                except Exception:
                    logger.warning(
                        "IoT power failed for %s; falling back to the next transport",
                        device,
                        exc_info=True,
                    )

            info = self._get_http_info(device)
            await self._api_client.set_power_state(info, on)

    async def device_set_brightness(self, device: Device, percent: int) -> None:
        percent = max(0, min(100, percent))
        lock = self._get_lock(device.id)
        async with lock:
            if self._can_use_lan(device):
                try:
                    assert device.lan_device is not None
                    assert self._lan_client is not None
                    await self._lan_client.send_brightness(
                        device.lan_device.ip, percent
                    )
                    logger.info("LAN: set %s brightness=%d", device, percent)
                    return
                except Exception:
                    logger.warning(
                        "LAN brightness failed for %s; falling back to the next transport",
                        device,
                        exc_info=True,
                    )

            if self._can_use_iot_as_light(device):
                try:
                    assert self._iot_client is not None
                    assert device.undoc_device_topic is not None
                    await self._iot_client.send_brightness(
                        device.undoc_device_topic, percent
                    )
                    logger.info("IoT: set %s brightness=%d", device, percent)
                    return
                except Exception:
                    logger.warning(
                        "IoT brightness failed for %s; falling back to the next transport",
                        device,
                        exc_info=True,
                    )

            info = self._get_http_info(device)
            await self._api_client.set_brightness(info, percent)

    async def device_set_color_rgb(
        self, device: Device, r: int, g: int, b: int
    ) -> None:
        r, g, b = (max(0, min(255, c)) for c in (r, g, b))
        lock = self._get_lock(device.id)
        async with lock:
            if self._can_use_lan(device):
                try:
                    assert device.lan_device is not None
                    assert self._lan_client is not None
                    await self._lan_client.send_color_rgb(device.lan_device.ip, r, g, b)
                    logger.info("LAN: set %s color=rgb(%d,%d,%d)", device, r, g, b)
                    device.set_active_scene(None)
                    return
                except Exception:
                    logger.warning(
                        "LAN color failed for %s; falling back to the next transport",
                        device,
                        exc_info=True,
                    )

            if self._can_use_iot_as_light(device):
                try:
                    assert self._iot_client is not None
                    assert device.undoc_device_topic is not None
                    await self._iot_client.send_color_rgb(
                        device.undoc_device_topic, r, g, b
                    )
                    logger.info("IoT: set %s color=rgb(%d,%d,%d)", device, r, g, b)
                    device.set_active_scene(None)
                    return
                except Exception:
                    logger.warning(
                        "IoT color failed for %s; falling back to the next transport",
                        device,
                        exc_info=True,
                    )

            info = self._get_http_info(device)
            await self._api_client.set_color_rgb(info, r, g, b)
            device.set_active_scene(None)

    async def device_set_color_temperature(self, device: Device, kelvin: int) -> None:
        low, high = device.get_color_temperature_range() or DEFAULT_COLOR_TEMP_RANGE
        kelvin = max(low, min(high, kelvin))
        lock = self._get_lock(device.id)
        async with lock:
            if self._can_use_lan(device):
                try:
                    assert device.lan_device is not None
                    assert self._lan_client is not None
                    await self._lan_client.send_color_temperature(
                        device.lan_device.ip, kelvin
                    )
                    logger.info("LAN: set %s color_temp=%dK", device, kelvin)
                    device.set_active_scene(None)
                    return
                except Exception:
                    logger.warning(
                        "LAN color_temp failed for %s; falling back to the next transport",
                        device,
                        exc_info=True,
                    )

            if self._can_use_iot_as_light(device):
                try:
                    assert self._iot_client is not None
                    assert device.undoc_device_topic is not None
                    await self._iot_client.send_color_temperature(
                        device.undoc_device_topic, kelvin
                    )
                    logger.info("IoT: set %s color_temp=%dK", device, kelvin)
                    device.set_active_scene(None)
                    return
                except Exception:
                    logger.warning(
                        "IoT color_temp failed for %s; falling back to the next transport",
                        device,
                        exc_info=True,
                    )

            info = self._get_http_info(device)
            await self._api_client.set_color_temperature(info, kelvin)
            device.set_active_scene(None)

    async def device_set_toggle(self, device: Device, instance: str, on: bool) -> None:
        """Set a Toggle/OnOff capability (for non-powerSwitch instances)."""
        lock = self._get_lock(device.id)
        async with lock:
            info = self._get_http_info(device)
            await self._api_client.set_toggle_state(info, instance, on)
            device.remember_switch(instance, on)
            # The cloud may report the old position for a while
            self._switch_read_due[device.id] = (
                asyncio.get_running_loop().time() + CLOUD_SETTLE_TIME.total_seconds()
            )

    async def device_set_scene(self, device: Device, scene: str) -> None:
        """Scenes always go through Platform API (LAN scenes need BLE encoding)."""
        lock = self._get_lock(device.id)
        async with lock:
            info = self._get_http_info(device)
            await self._api_client.set_scene_by_name(info, scene)
            device.set_active_scene(scene)

    async def device_set_work_mode(
        self, device: Device, work_mode: int, value: int
    ) -> None:
        """Set a work mode with value (number sliders, humidifier modes)."""
        lock = self._get_lock(device.id)
        async with lock:
            info = self._get_http_info(device)
            await self._api_client.set_work_mode(info, work_mode, value)

    async def device_set_humidity(self, device: Device, percent: int) -> None:
        """Set target humidity percentage."""
        lock = self._get_lock(device.id)
        async with lock:
            info = self._get_http_info(device)
            await self._api_client.set_humidity(info, percent)
            device.remember_humidity_target(percent)

    async def device_set_humidifier_mode(
        self, device: Device, work_mode: int, default_value: int
    ) -> None:
        """Set humidifier to a specific work mode."""
        lock = self._get_lock(device.id)
        async with lock:
            info = self._get_http_info(device)
            await self._api_client.set_work_mode(info, work_mode, default_value)
            device.remember_humidifier_mode(work_mode)

    async def device_set_target_temperature(
        self, device: Device, instance: str, value: int, unit: str
    ) -> None:
        """Set target temperature, *value* in *unit* ("C" or "F")."""
        lock = self._get_lock(device.id)
        async with lock:
            info = self._get_http_info(device)
            await self._api_client.set_target_temperature(info, instance, value, unit)

    async def device_set_segment_rgb(
        self, device: Device, segment: int, r: int, g: int, b: int
    ) -> None:
        """Set segment RGB color (Platform API only)."""
        r, g, b = (max(0, min(255, c)) for c in (r, g, b))
        lock = self._get_lock(device.id)
        async with lock:
            info = self._get_http_info(device)
            await self._api_client.set_segment_rgb(info, segment, r, g, b)

    async def device_set_segment_brightness(
        self, device: Device, segment: int, percent: int
    ) -> None:
        """Set segment brightness (Platform API only)."""
        lock = self._get_lock(device.id)
        async with lock:
            info = self._get_http_info(device)
            await self._api_client.set_segment_brightness(info, segment, percent)

    # ------------------------------------------------------------------
    # IoT / undocumented API helpers
    # ------------------------------------------------------------------

    async def enumerate_undoc_devices(self) -> int:
        """Fetch device list from undoc API and set IoT topics on matching devices.

        Returns the number of devices that got an IoT topic assigned.
        """
        if self._undoc_api is None:
            return 0

        login = await self._undoc_api.login()
        undoc_devices = await self._undoc_api.get_device_list(login.token)

        matched = 0
        for entry in undoc_devices:
            if not entry.device:
                continue  # BLE-only, no IoT topic
            topic = entry.device_ext.get_topic()
            if not topic:
                continue

            device = self.get_device_by_id(entry.device)
            if device is not None:
                device.undoc_device_topic = topic
                matched += 1
                logger.debug("IoT topic found for %s", device)

        logger.info(
            "Matched %d/%d undoc devices to IoT topics",
            matched,
            len(undoc_devices),
        )
        return matched
