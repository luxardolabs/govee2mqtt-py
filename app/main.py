"""Entry point for govee2mqtt service."""

from __future__ import annotations

import asyncio
import logging
import signal
import sys
from pathlib import Path

from aiohttp import web

from app import __version__
from app.config import Config
from app.core.log_limit import LogLimit
from app.core.logging_config import configure_logging
from app.hass.command_queue import CommandQueue
from app.hass.discovery import AVAILABILITY_TOPIC
from app.hass.mqtt_client import MqttClient
from app.hass.router import HASS_REGISTER_DELAY, HassRouter
from app.health.heartbeat import HEARTBEAT_FILE, clear_heartbeat, heartbeat
from app.iot_api.client import (
    IotClient,
    download_amazon_root_ca,
    extract_p12_to_pem,
)
from app.iot_api.models import IotStatePacket
from app.lan_api.client import LanClient
from app.lan_api.models import LanDevice
from app.platform_api.client import GoveeApiClient
from app.platform_api.models import DeviceType
from app.service.state_manager import LAN_POLL_TIMEOUT, StateManager
from app.undoc_api.client import GoveeUndocApi
from app.web.server import start_web_server

logger = logging.getLogger("govee2mqtt")

POLL_INTERVAL = 30  # seconds
DISCOVERY_INTERVAL = 600  # seconds

# LAN devices the Platform API does not list are polled over LAN only. This bounds
# how many a LAN host can add by answering scans with made-up ids.
MAX_LAN_ONLY_DEVICES = 32

# A newly found device is sent ONE status request, and is bound only when it answers:
# the sender may be forged, so the bridge must not send it a stream of datagrams. A real
# light that misses the request is asked again after the next scan.
# It gets as long as a poll gives it, so a light slow to answer is not left to the cloud.
LAN_PROBE_TIMEOUT = LAN_POLL_TIMEOUT

# How often to look for lights whose extra switches are due a cloud read, in seconds.
SWITCH_CHECK_INTERVAL = 5


async def periodic_state_poll(state_manager: StateManager, router: HassRouter) -> None:
    """Periodically poll device state (LAN-first for LAN devices)."""
    # Initial delay to let startup complete
    await asyncio.sleep(20)
    while True:
        try:
            await state_manager.poll_all_devices(router.notify_device_state)
        except Exception as exc:
            logger.exception("Error in periodic poll: %s", exc)
        await asyncio.sleep(POLL_INTERVAL)


async def periodic_device_discovery(
    state_manager: StateManager, router: HassRouter
) -> None:
    """Periodically re-read the account's devices, and register new and renamed ones."""
    while True:
        await asyncio.sleep(DISCOVERY_INTERVAL)
        try:
            await state_manager.enumerate_devices()
            await router.forget_removed_devices()
            if router.has_unregistered_devices():
                if state_manager.iot_client is not None:
                    await state_manager.enumerate_undoc_devices()
                await router.register_with_hass()
        except Exception as exc:
            logger.exception("Error in periodic device discovery: %s", exc)


async def periodic_switch_read(state_manager: StateManager, router: HassRouter) -> None:
    """Read and publish the extra switches of lights whose polls do not carry them."""
    while True:
        try:
            for device in await state_manager.read_due_switches():
                await router.notify_device_state(device)
        except Exception as exc:
            logger.exception("Error reading the lights' extra switches: %s", exc)
        await asyncio.sleep(SWITCH_CHECK_INTERVAL)


async def mqtt_message_loop(mqtt: MqttClient, router: HassRouter) -> None:
    """Listen for MQTT messages and queue each for its device."""
    commands = CommandQueue(router.dispatch_message)
    try:
        async for message in mqtt.client.messages:
            topic = str(message.topic)
            if topic.startswith(f"{AVAILABILITY_TOPIC}/"):
                if message.retain:  # the rest are this run's own
                    router.note_retained_availability(
                        topic.rpartition("/")[2],
                        message.payload.decode("utf-8", errors="replace"),
                    )
                continue
            commands.put(topic, message.payload.decode("utf-8", errors="replace"))
        await commands.join()
    finally:
        await commands.cancel()


async def start_lan_client(
    config: Config, state_manager: StateManager
) -> LanClient | None:
    """Start LAN discovery if enabled. Returns the client or None."""
    if not config.lan_enabled:
        logger.info("LAN API disabled via config")
        return None

    lan_client = LanClient(
        broadcast_all=config.lan_broadcast_all,
        broadcast_global=config.lan_broadcast_global,
    )

    refusals = LogLimit()

    def may_bind(lan_dev: LanDevice) -> bool:
        """Whether the account leaves room for this reply to be the device it names."""
        device = state_manager.get_device_by_id(lan_dev.device)
        if state_manager.was_removed(lan_dev.device):
            logger.debug(
                "Ignoring LAN reply from %s: %s left the account",
                lan_dev.ip,
                lan_dev.device,
            )
            return False
        if device is None:
            if state_manager.topic_id_taken(lan_dev.device):
                # Another device already owns this id's MQTT topics: commands and state
                # for it must not be shared with a LAN reply.
                if refusals.allows("topic-id-taken"):
                    logger.warning(
                        "Ignoring LAN device %s at %s: its topic id belongs to another device",
                        lan_dev.device,
                        lan_dev.ip,
                    )
                return False
            if state_manager.lan_only_device_count() >= MAX_LAN_ONLY_DEVICES:
                if refusals.allows("too-many-lan-only"):
                    logger.warning(
                        "Ignoring LAN device %s at %s: %d devices the account does not list are already known",
                        lan_dev.device,
                        lan_dev.ip,
                        MAX_LAN_ONLY_DEVICES,
                    )
                return False
            return True
        info = device.http_device_info
        if info is not None and info.device_type != DeviceType.LIGHT:
            # Govee's LAN API covers lights only: any other account device is
            # controlled through the cloud, whatever a LAN reply claims.
            logger.debug(
                "Ignoring LAN reply from %s for %s: not a light", lan_dev.ip, device
            )
            return False
        if info is not None and lan_dev.sku != device.sku:
            # The account knows this id as another model: the reply is not that device.
            if refusals.allows("another-model"):
                logger.warning(
                    "Ignoring LAN reply from %s claiming %s as %s (the account lists it as %s)",
                    lan_dev.ip,
                    lan_dev.device,
                    lan_dev.sku,
                    device.sku,
                )
            return False
        return True

    async def on_device_discovered(lan_dev: LanDevice) -> bool:
        if not may_bind(lan_dev):
            return False
        # A LAN device the account does not list is created from the reply, and
        # forgotten again unless it answers.
        device = state_manager.get_or_create_device(lan_dev.sku, lan_dev.device)
        status = None
        try:
            status = await lan_client.query_status(
                lan_dev, timeout=LAN_PROBE_TIMEOUT, retry_interval=LAN_PROBE_TIMEOUT
            )
        except Exception as exc:
            logger.warning("Failed to get the LAN status of %s: %s", device, exc)
        if (
            status is None
            or state_manager.get_device_by_id(device.id) is not device
            or not may_bind(lan_dev)  # the account may have been re-read meanwhile
        ):
            if device.lan_device is None:
                state_manager.forget_lan_only_device(device)
            return False
        device.set_lan_device(lan_dev)
        device.set_lan_device_status(status)
        device.silent_lan_polls = 0
        logger.info("LAN discovered: %s at %s", device, lan_dev.ip)
        logger.info(
            "  LAN status: on=%s brightness=%d color=rgb(%d,%d,%d) kelvin=%d",
            status.on,
            status.brightness,
            status.color.r,
            status.color.g,
            status.color.b,
            status.color_temperature_kelvin,
        )
        return True

    try:
        await lan_client.start(on_device_discovered)
    except OSError as exc:
        logger.warning(
            "Could not start LAN client (port 4002 in use?): %s. "
            "Continuing with Platform API only.",
            exc,
        )
        return None

    state_manager.lan_client = lan_client

    # Wait for initial discovery
    logger.info("Waiting %ds for LAN device discovery...", config.lan_disco_timeout)
    await asyncio.sleep(config.lan_disco_timeout)
    logger.info(
        "LAN discovery complete: %d device(s) found", lan_client.discovered_count
    )

    return lan_client


async def start_iot_client(
    config: Config,
    state_manager: StateManager,
    router_ref: list[HassRouter | None],
) -> IotClient | None:
    """Start IoT MQTT client if credentials are configured. Returns the client or None.

    router_ref is a mutable list containing the HassRouter (or None). Since the IoT
    client starts before the MQTT router is created, the callback captures router_ref
    and reads router_ref[0] at call time — it gets set to the real router later.
    """
    if not config.iot_enabled:
        logger.info("IoT API disabled (GOVEE_EMAIL/GOVEE_PASSWORD not set)")
        return None

    assert config.govee_email is not None
    assert config.govee_password is not None

    undoc_api = GoveeUndocApi(config.govee_email, config.govee_password)
    state_manager.undoc_api = undoc_api

    # Login and get IoT credentials
    login = await undoc_api.login()

    iot_key = await undoc_api.get_iot_key(login.token)
    logger.info("IoT endpoint: %s", iot_key.endpoint)

    # Extract P12 → PEM files
    data_dir = Path(config.cache_dir)
    await asyncio.to_thread(data_dir.mkdir, parents=True, exist_ok=True)
    cert_path = data_dir / "iot_cert.pem"
    key_path = data_dir / "iot_key.pem"
    await asyncio.to_thread(
        extract_p12_to_pem, iot_key.p12, iot_key.p12_pass, cert_path, key_path
    )

    # Download Amazon Root CA if needed
    ca_path = data_dir / "AmazonRootCA1.pem"
    await download_amazon_root_ca(ca_path)

    # Set IoT topics on matching devices
    await state_manager.enumerate_undoc_devices()

    # Create IoT state update callback
    async def on_iot_state_update(
        sku: str, device_id: str, packet: IotStatePacket
    ) -> None:
        device = state_manager.get_device_by_id(device_id)
        if device is None:
            return

        if not device.apply_iot_packet(packet):
            return
        new_status = device.iot_device_status
        assert new_status is not None
        logger.debug(
            "IoT state update for %s: on=%s brightness=%d color=(%d,%d,%d) kelvin=%d",
            device,
            new_status.on,
            new_status.brightness,
            new_status.color.r,
            new_status.color.g,
            new_status.color.b,
            new_status.color_temperature_kelvin,
        )
        if router_ref[0] is not None:
            await router_ref[0].notify_device_state(device)

    # Start IoT client
    iot_client = IotClient(
        endpoint=iot_key.endpoint,
        cert_file=cert_path,
        key_file=key_path,
        ca_file=ca_path,
        account_id=login.account_id,
        account_topic=login.topic,
    )
    # Tracked before it starts, so a shutdown during the start still stops it.
    state_manager.iot_client = iot_client
    try:
        await iot_client.start(on_iot_state_update)
    except Exception:
        state_manager.iot_client = None
        raise
    return iot_client


async def run() -> None:
    """Main async entry point."""
    logger.info("Starting govee2mqtt v%s", __version__)
    await clear_heartbeat(HEARTBEAT_FILE)

    # Load config
    try:
        config = Config()
    except RuntimeError as exc:
        logger.exception("%s", exc)
        sys.exit(1)

    # Create API client
    api_client = GoveeApiClient(config.api_key)

    # Create state manager and enumerate devices
    state_manager = StateManager(api_client, config.temperature_scale)
    try:
        await state_manager.enumerate_devices()
    except Exception as exc:
        logger.exception("Failed initial device enumeration: %s", exc)
        sys.exit(1)

    # Log discovered devices
    for device in state_manager.all_devices():
        logger.info("Device: %s", device)
        if device.http_device_info:
            info = device.http_device_info
            logger.info(
                "  Type: %s  RGB: %s  Brightness: %s  ColorTemp: %s",
                info.device_type.value,
                info.supports_rgb(),
                info.supports_brightness(),
                info.get_color_temperature_range(),
            )

    # Everything started from here on is stopped by the cleanup below, whether run()
    # ends by the broker going away, an error, or a signal during startup.
    lan_client: LanClient | None = None
    iot_client: IotClient | None = None
    mqtt: MqttClient | None = None
    router: HassRouter | None = None
    web_runner: web.AppRunner | None = None
    tasks: list[asyncio.Task[None]] = []
    failed = False
    try:
        # Start LAN client (if enabled)
        lan_client = await start_lan_client(config, state_manager)

        # Start IoT client (if credentials configured)
        # router_ref is set after router creation so IoT callbacks can notify HA
        router_ref: list[HassRouter | None] = [None]
        try:
            iot_client = await start_iot_client(config, state_manager, router_ref)
        except Exception as exc:
            logger.warning(
                "IoT client startup failed: %s. Continuing with polling.", exc
            )

        # Connect MQTT
        mqtt = MqttClient(
            host=config.mqtt_host,
            port=config.mqtt_port,
            username=config.mqtt_user,
            password=config.mqtt_password,
        )
        await mqtt.connect()

        # Subscribe to command topics
        for topic in (
            "gv2mqtt/light/+/command",
            "gv2mqtt/light/+/command/+",  # segment commands
            "gv2mqtt/switch/+/command/+",
            "gv2mqtt/number/+/command/+/+",  # work mode numbers
            "gv2mqtt/humidifier/+/set-target",
            "gv2mqtt/humidifier/+/set-mode",
            "gv2mqtt/+/set-temperature/+/+",  # temperature
            "gv2mqtt/+/request-platform-data",
            "gv2mqtt/+/set-mode-scene",
            "gv2mqtt/+/set-work-mode",  # work mode select
            f"{AVAILABILITY_TOPIC}/+",  # what an earlier run left at the broker
            f"{config.hass_disco_prefix}/status",
        ):
            await mqtt.subscribe(topic)

        # Create router — also wire it into the IoT callback
        router = HassRouter(mqtt, state_manager, config.hass_disco_prefix)
        router_ref[0] = router

        # Start web UI — check working dir first (Docker), then relative to source
        assets_path = await asyncio.to_thread(_resolve_assets_path)
        web_runner = await start_web_server(
            state_manager,
            router,
            config.http_port,
            assets_path,
            config.http_allowed_hosts,
        )

        # Startup is complete: from here the container healthcheck reads this process as alive.
        tasks.append(asyncio.create_task(heartbeat(HEARTBEAT_FILE, config.http_port)))

        # Read the devices while startup settles, so that they are registered with a state; one
        # the cloud is slow to answer about is published when its read ends.
        tasks.append(
            asyncio.create_task(
                state_manager.poll_all_devices(router.notify_device_state)
            )
        )
        logger.info(
            "Waiting %ds before registering with Home Assistant",
            HASS_REGISTER_DELAY,
        )
        await asyncio.sleep(HASS_REGISTER_DELAY)
        await router.register_with_hass()

        # Start background tasks
        tasks.append(asyncio.create_task(periodic_state_poll(state_manager, router)))
        tasks.append(
            asyncio.create_task(periodic_device_discovery(state_manager, router))
        )
        tasks.append(asyncio.create_task(periodic_switch_read(state_manager, router)))

        # Run message loop (blocks until disconnected)
        await mqtt_message_loop(mqtt, router)
    except Exception as exc:
        failed = True
        logger.exception("Stopping after an error: %s", exc)
    finally:
        # One shutdown: a signal from here on must not cut the cleanup short.
        _acknowledge_further_signals()
        for task in tasks:
            task.cancel()
        # The web server stops first (waiting briefly for requests in flight), so
        # nothing starts a Platform read once the state manager has closed.
        if web_runner is not None:
            await web_runner.cleanup()
        if router is not None:
            await router.close()
        await state_manager.close()
        # A client still starting (LAN discovery wait, IoT connect) is known to the
        # state manager before run() holds it.
        iot_running = iot_client or state_manager.iot_client
        if iot_running:
            await iot_running.stop()
        lan_running = lan_client or state_manager.lan_client
        if lan_running:
            await lan_running.stop()
        await api_client.close()
        if mqtt is not None:
            await mqtt.disconnect()
    if failed:
        # Non-zero, so restart policies such as on-failure restart the bridge.
        sys.exit(1)


_SHUTDOWN_SIGNALS = (signal.SIGTERM, signal.SIGINT)


def _already_stopping() -> None:
    logger.info("Already shutting down")


def _acknowledge_further_signals() -> None:
    """From now on a shutdown signal is logged, never allowed to cancel the cleanup
    under way (nor, with no handler at all, to kill the process)."""
    loop = asyncio.get_running_loop()
    for sig in _SHUTDOWN_SIGNALS:
        try:
            loop.add_signal_handler(sig, _already_stopping)
        except NotImplementedError, RuntimeError, ValueError:
            return  # this loop or thread cannot take signal handlers


def _resolve_assets_path() -> Path:
    """The web UI's assets dir: ./assets (the Docker WORKDIR) first, else beside the source tree."""
    assets_path = Path("assets")
    if not assets_path.is_dir():
        assets_path = Path(__file__).resolve().parent.parent / "assets"
    return assets_path


def main() -> None:
    """CLI entry point."""
    # The fleet's one logging setup (luxarch --playbook logging): JSON lines on stdout;
    # LOG_LEVEL / LOG_FORMAT=text / LOG_MODULE_LEVELS tune it at runtime. httpx logs every
    # request at INFO, so it stays at WARNING by default.
    configure_logging(
        service="govee2mqtt-py", version=__version__, levels={"httpx": "WARNING"}
    )

    loop = asyncio.new_event_loop()
    main_task = loop.create_task(run())

    # Graceful shutdown on SIGTERM/SIGINT: cancelling run() lets its cleanup run
    # (web server, IoT and LAN clients, MQTT disconnect, pending re-registration).
    def stop() -> None:
        for sig in _SHUTDOWN_SIGNALS:
            loop.add_signal_handler(sig, _already_stopping)
        main_task.cancel()

    for sig in _SHUTDOWN_SIGNALS:
        loop.add_signal_handler(sig, stop)

    try:
        loop.run_until_complete(main_task)
    except asyncio.CancelledError, KeyboardInterrupt:
        logger.info("Shutting down")
    finally:
        if main_task.done() and not main_task.cancelled():
            main_task.exception()  # run() has logged it: asyncio is not to report it again
        loop.close()


if __name__ == "__main__":
    main()
