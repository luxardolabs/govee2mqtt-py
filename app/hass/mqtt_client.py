"""Async MQTT client wrapper with connection management and retry."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import aiomqtt

from app.hass.topics import is_publishable

logger = logging.getLogger(__name__)

AVAILABILITY_TOPIC = "gv2mqtt/availability"


class MqttClient:
    """Manages connection to the MQTT broker with retry and last-will."""

    def __init__(
        self,
        host: str,
        port: int = 1883,
        username: str | None = None,
        password: str | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self._client: aiomqtt.Client | None = None

    async def connect(
        self, max_retries: int = 30, retry_delay: float = 2.0
    ) -> aiomqtt.Client:
        """Connect to the MQTT broker with retry logic."""
        for attempt in range(1, max_retries + 1):
            try:
                logger.info(
                    "Connecting to MQTT broker %s:%d (attempt %d/%d)",
                    self.host,
                    self.port,
                    attempt,
                    max_retries,
                )
                client = aiomqtt.Client(
                    hostname=self.host,
                    port=self.port,
                    username=self.username,
                    password=self.password,
                    will=aiomqtt.Will(
                        topic=AVAILABILITY_TOPIC,
                        payload="offline",
                        qos=0,
                        retain=True,
                    ),
                )
                await client.__aenter__()
                self._client = client
                logger.info("Connected to MQTT broker %s:%d", self.host, self.port)
                return client
            except Exception as exc:
                logger.exception(
                    "Failed to connect to MQTT broker (attempt %d): %s",
                    attempt,
                    exc,
                )
                if attempt < max_retries:
                    await asyncio.sleep(retry_delay)

        raise ConnectionError(
            f"Failed to connect to MQTT broker after {max_retries} attempts"
        )

    @property
    def client(self) -> aiomqtt.Client:
        if self._client is None:
            raise RuntimeError("MQTT client not connected")
        return self._client

    async def publish(
        self, topic: str, payload: str | bytes, qos: int = 0, retain: bool = False
    ) -> None:
        """Publish; ValueError for a topic the broker would disconnect the bridge for."""
        if not is_publishable(topic):
            raise ValueError(f"not an MQTT topic: {topic!r}")
        logger.debug(
            "MQTT publish: %s -> %s",
            topic,
            payload[:200] if isinstance(payload, str) else payload[:200],
        )
        await self.client.publish(topic, payload, qos=qos, retain=retain)

    async def publish_json(
        self, topic: str, obj: Any, qos: int = 0, retain: bool = False
    ) -> None:
        payload = json.dumps(obj, separators=(",", ":"))
        await self.publish(topic, payload, qos=qos, retain=retain)

    async def subscribe(self, topic: str, qos: int = 0) -> None:
        await self.client.subscribe(topic, qos=qos)

    async def disconnect(self) -> None:
        if self._client:
            # A clean DISCONNECT makes the broker discard the last will, so the
            # offline state is published here, before leaving.
            try:
                await self._client.publish(AVAILABILITY_TOPIC, "offline", retain=True)
            except aiomqtt.MqttError:
                logger.warning("Could not publish offline before disconnecting")
            try:
                await self._client.__aexit__(None, None, None)
            except Exception:
                logger.warning(
                    "MQTT disconnect raised; dropping the client anyway", exc_info=True
                )
            self._client = None
