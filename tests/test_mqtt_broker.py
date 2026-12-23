"""The MQTT client against a real broker (compose.yml `mqtt-test`, started by `make test`)."""

import asyncio
import contextlib
import json
import os
import uuid
from collections.abc import AsyncIterator, Callable

import aiomqtt
import pytest

from app.hass import mqtt_client
from app.hass.mqtt_client import MqttClient

_HOST = os.environ["TEST_MQTT_HOST"]
_PORT = int(os.environ["TEST_MQTT_PORT"])


async def _next(client: aiomqtt.Client) -> aiomqtt.Message:
    async with asyncio.timeout(10):
        return await anext(aiter(client.messages))


async def _connected() -> MqttClient:
    mqtt = MqttClient(_HOST, _PORT)
    await mqtt.connect(max_retries=1)
    return mqtt


@pytest.fixture(autouse=True)
def availability_topic(monkeypatch: pytest.MonkeyPatch) -> str:
    """A topic of the test's own: every client here disconnects on the shared broker."""
    topic = f"gv2mqtt/availability-{uuid.uuid4().hex}"
    monkeypatch.setattr(mqtt_client, "AVAILABILITY_TOPIC", topic)
    return topic


@contextlib.asynccontextmanager
async def _relay() -> AsyncIterator[tuple[int, Callable[[], None]]]:
    """Relay a local port to the broker; yields the port and a function that cuts every connection."""
    writers: list[asyncio.StreamWriter] = []

    async def pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(ConnectionError):
            while data := await reader.read(4096):
                writer.write(data)
                await writer.drain()

    async def handle(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        broker_reader, broker_writer = await asyncio.open_connection(_HOST, _PORT)
        writers.extend((writer, broker_writer))
        await asyncio.gather(pump(reader, broker_writer), pump(broker_reader, writer))

    def cut() -> None:
        for writer in writers:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    try:
        yield server.sockets[0].getsockname()[1], cut
    finally:
        cut()
        server.close()


async def test_a_command_reaches_a_wildcard_subscription() -> None:
    device = uuid.uuid4().hex
    mqtt = await _connected()
    try:
        await mqtt.subscribe("gv2mqtt/light/+/command")
        async with aiomqtt.Client(_HOST, _PORT) as home_assistant:
            await home_assistant.publish(f"gv2mqtt/light/{device}/command", "ON")
        message = await _next(mqtt.client)
        assert str(message.topic) == f"gv2mqtt/light/{device}/command"
        assert message.payload == b"ON"
    finally:
        await mqtt.disconnect()


async def test_a_retained_state_reaches_a_later_subscriber() -> None:
    topic = f"gv2mqtt/light/{uuid.uuid4().hex}/state"
    mqtt = await _connected()
    try:
        await mqtt.publish_json(topic, {"state": "ON", "brightness": 40}, retain=True)
        async with aiomqtt.Client(_HOST, _PORT) as home_assistant:
            await home_assistant.subscribe(topic)
            message = await _next(home_assistant)
        assert message.retain
        assert isinstance(message.payload, bytes)
        assert json.loads(message.payload) == {"state": "ON", "brightness": 40}
    finally:
        await mqtt.publish(topic, "", retain=True)
        await mqtt.disconnect()


async def test_a_clean_disconnect_publishes_offline(availability_topic: str) -> None:
    mqtt = await _connected()
    await mqtt.publish(availability_topic, "online", retain=True)
    await mqtt.disconnect()
    async with aiomqtt.Client(_HOST, _PORT) as home_assistant:
        await home_assistant.subscribe(availability_topic)
        assert (await _next(home_assistant)).payload == b"offline"


async def test_a_lost_connection_publishes_the_last_will(
    availability_topic: str,
) -> None:
    async with _relay() as (port, cut):
        mqtt = MqttClient("127.0.0.1", port)
        await mqtt.connect(max_retries=1)
        await mqtt.publish(availability_topic, "online", retain=True)
        async with aiomqtt.Client(_HOST, _PORT) as home_assistant:
            await home_assistant.subscribe(availability_topic)
            assert (await _next(home_assistant)).payload == b"online"
            cut()  # the broker sees the connection close with no DISCONNECT packet
            assert (await _next(home_assistant)).payload == b"offline"
        await mqtt.disconnect()
