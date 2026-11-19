"""AWS IoT MQTT client for real-time Govee device state updates."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import os
import ssl
import tempfile
import time
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import aiomqtt
import httpx
from cryptography import x509
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    pkcs12,
)

from app.iot_api.models import IotStatePacket, parse_iot_packet

logger = logging.getLogger(__name__)

AMAZON_ROOT_CA_URL = "https://www.amazontrust.com/repository/AmazonRootCA1.pem"

# H5080/H5083 use non-standard power values
_QUIRK_POWER_SKUS = {"H5080", "H5083"}
_QUIRK_POWER_ON = 17
_QUIRK_POWER_OFF = 16

# Reconnect backoff after the IoT connection drops, in seconds
_RECONNECT_INITIAL = 1.0
_RECONNECT_MAX = 60.0


def _ms_timestamp() -> str:
    return str(int(time.time() * 1000))


def _build_iot_message(
    cmd: str,
    data: dict[str, Any] | None = None,
    cmd_version: int = 0,
    msg_type: int = 1,
) -> str:
    """Build an IoT MQTT command message."""
    msg: dict[str, Any] = {
        "cmd": cmd,
        "cmdVersion": cmd_version,
        "transaction": f"v_{_ms_timestamp()}000",
        "type": msg_type,
    }
    if data is not None:
        msg["data"] = data
    return json.dumps({"msg": msg})


def _is_valid_pem_certificate(path: Path) -> bool:
    try:
        x509.load_pem_x509_certificate(path.read_bytes())
    except OSError, ValueError:
        return False
    return True


def _write_atomic(path: Path, data: bytes, mode: int) -> None:
    """Write *data* to *path* with permissions *mode*, replacing it in one step.

    The temporary file is created fresh (mkstemp: O_EXCL, never through a link)
    beside *path*, with *mode* set before any data is written.
    """
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as fh:
            os.fchmod(fh.fileno(), mode)
            fh.write(data)
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp_name)
        raise


async def download_amazon_root_ca(ca_path: Path) -> None:
    """Download AmazonRootCA1.pem unless a valid copy is already present."""
    if await asyncio.to_thread(_is_valid_pem_certificate, ca_path):
        return
    logger.info("Downloading Amazon Root CA to %s", ca_path)
    async with httpx.AsyncClient() as client:
        resp = await client.get(AMAZON_ROOT_CA_URL)
        resp.raise_for_status()
    x509.load_pem_x509_certificate(
        resp.content
    )  # raises ValueError if not a certificate
    await asyncio.to_thread(_write_atomic, ca_path, resp.content, 0o644)
    logger.info("Amazon Root CA downloaded")


def extract_p12_to_pem(
    p12_base64: str, password: str, cert_path: Path, key_path: Path
) -> None:
    """Extract a PKCS#12 certificate to PEM cert + key files.

    The private key file is readable by its owner only (0600).
    """

    p12_data = base64.b64decode(p12_base64)
    private_key, certificate, _ = pkcs12.load_key_and_certificates(
        p12_data, password.encode("utf-8")
    )

    if private_key is None or certificate is None:
        raise ValueError("P12 does not contain a valid key+cert pair")

    key_pem = private_key.private_bytes(
        encoding=Encoding.PEM,
        format=PrivateFormat.PKCS8,
        encryption_algorithm=NoEncryption(),
    )
    _write_atomic(key_path, key_pem, 0o600)

    cert_pem = certificate.public_bytes(Encoding.PEM)
    _write_atomic(cert_path, cert_pem, 0o644)

    logger.info("Extracted P12 to %s and %s", cert_path, key_path)


# Callback type: async fn(sku, device_id, packet) -> None
OnIotStateUpdate = Callable[[str, str, IotStatePacket], Awaitable[None]]


class IotClient:
    """AWS IoT MQTT client for Govee real-time state updates."""

    def __init__(
        self,
        endpoint: str,
        cert_file: Path,
        key_file: Path,
        ca_file: Path,
        account_id: int,
        account_topic: str,
    ) -> None:
        self._endpoint = endpoint
        self._cert_file = cert_file
        self._key_file = key_file
        self._ca_file = ca_file
        self._account_id = account_id
        self._account_topic = account_topic
        self._client: aiomqtt.Client | None = None
        self._listener_task: asyncio.Task[None] | None = None
        self._on_state_update: OnIotStateUpdate | None = None
        self._running = False

    async def start(self, on_state_update: OnIotStateUpdate) -> None:
        """Connect to AWS IoT MQTT and start listening for state updates."""
        self._on_state_update = on_state_update
        self._running = True
        self._client = await self._connect()
        self._listener_task = asyncio.create_task(self._listen_loop())

    async def _connect(self) -> aiomqtt.Client:
        """Open a new connection and subscribe to the account topic."""
        client_id = f"AP/{self._account_id}/{uuid.uuid4().hex}"

        # Loading the files here fails fast on a bad CA, cert or key.
        ssl_context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ssl_context.load_verify_locations(str(self._ca_file))
        ssl_context.load_cert_chain(
            certfile=str(self._cert_file),
            keyfile=str(self._key_file),
        )

        tls_params = aiomqtt.TLSParameters(
            ca_certs=str(self._ca_file),
            certfile=str(self._cert_file),
            keyfile=str(self._key_file),
        )

        client = aiomqtt.Client(
            hostname=self._endpoint,
            port=8883,
            identifier=client_id,
            tls_params=tls_params,
            keepalive=120,
        )

        await client.__aenter__()
        try:
            await client.subscribe(self._account_topic, qos=0)
        except BaseException:
            # A failed or cancelled subscribe must not leave the connection open.
            with contextlib.suppress(aiomqtt.MqttError):
                await client.__aexit__(None, None, None)
            raise
        logger.info(
            "IoT MQTT connected to %s, subscribed to %s",
            self._endpoint,
            self._account_topic,
        )
        return client

    async def _close_client(self) -> None:
        client, self._client = self._client, None
        if client is None:
            return
        try:
            await client.__aexit__(None, None, None)
        except aiomqtt.MqttError:
            # The link is already gone; the reconnect that follows is the recovery.
            logger.debug("Closing the dropped IoT connection raised", exc_info=True)

    async def _listen_loop(self) -> None:
        """Listen for IoT messages, reconnecting with backoff when the link drops."""
        backoff = _RECONNECT_INITIAL
        while self._running:
            if self._client is None:
                try:
                    self._client = await self._connect()
                    backoff = _RECONNECT_INITIAL
                except Exception as exc:
                    logger.warning(
                        "IoT MQTT reconnect failed: %s; retrying in %.0fs", exc, backoff
                    )
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, _RECONNECT_MAX)
                    continue
            try:
                async for message in self._client.messages:
                    await self._handle_message(message)
            except aiomqtt.MqttError as exc:
                logger.warning(
                    "IoT MQTT disconnected: %s; reconnecting in %.0fs", exc, backoff
                )
                await self._close_client()
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, _RECONNECT_MAX)

    async def _handle_message(self, message: aiomqtt.Message) -> None:
        payload_str = message.payload.decode("utf-8", errors="replace")
        try:
            packet = parse_iot_packet(payload_str)
            if packet and self._on_state_update:
                await self._on_state_update(packet.sku, packet.device, packet)
        except Exception:
            logger.warning(
                "Error processing IoT message; message dropped", exc_info=True
            )

    async def stop(self) -> None:
        """Disconnect and clean up."""
        self._running = False
        if self._listener_task:
            self._listener_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._listener_task
            self._listener_task = None

        if self._client:
            try:
                await self._client.__aexit__(None, None, None)
            except Exception:
                logger.warning(
                    "IoT MQTT disconnect raised; dropping the client anyway",
                    exc_info=True,
                )
            self._client = None

        logger.info("IoT client stopped")

    def _connected_client(self) -> aiomqtt.Client:
        """The live connection; raises while there is none (stopped, or reconnecting)
        so the caller falls back to the next transport instead of dropping the command."""
        if self._client is None:
            raise aiomqtt.MqttError("IoT MQTT is not connected")
        return self._client

    async def request_status(self, device_topic: str) -> None:
        """Request current status from a device via IoT."""
        client = self._connected_client()
        msg = _build_iot_message("status", cmd_version=2, msg_type=0)
        await client.publish(device_topic, msg, qos=0)

    async def send_power(self, device_topic: str, on: bool, sku: str = "") -> None:
        """Send power on/off command."""
        client = self._connected_client()
        if sku in _QUIRK_POWER_SKUS:
            val = _QUIRK_POWER_ON if on else _QUIRK_POWER_OFF
        else:
            val = 1 if on else 0
        msg = _build_iot_message("turn", {"val": val})
        await client.publish(device_topic, msg, qos=0)

    async def send_brightness(self, device_topic: str, percent: int) -> None:
        """Send brightness command (0-100)."""
        client = self._connected_client()
        msg = _build_iot_message("brightness", {"val": percent})
        await client.publish(device_topic, msg, qos=0)

    async def send_color_rgb(self, device_topic: str, r: int, g: int, b: int) -> None:
        """Send RGB color command."""
        client = self._connected_client()
        msg = _build_iot_message(
            "colorwc",
            {"color": {"r": r, "g": g, "b": b}, "colorTemInKelvin": 0},
        )
        await client.publish(device_topic, msg, qos=0)

    async def send_color_temperature(self, device_topic: str, kelvin: int) -> None:
        """Send color temperature command."""
        client = self._connected_client()
        msg = _build_iot_message(
            "colorwc",
            {"color": {"r": 0, "g": 0, "b": 0}, "colorTemInKelvin": kelvin},
        )
        await client.publish(device_topic, msg, qos=0)
