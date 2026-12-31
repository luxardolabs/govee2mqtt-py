"""No name or id that reaches the bridge can make the broker drop it for a malformed topic."""

import pytest

from app.hass.mqtt_client import MqttClient
from app.hass.topics import is_publishable, topic_safe_string
from app.lan_api.models import LanDevice
from tests.test_mqtt_broker import _connected, _next

MAC = "AA:BB:CC:DD:EE:01"


@pytest.mark.parametrize(
    ("device", "sku", "accepted"),
    [(MAC, "H6072", True), (f"{MAC}\n", "H6072", False), (MAC, "H6072\n", False)],
)
def test_a_scan_reply_is_a_device_only_when_its_whole_id_and_model_are(
    device: str, sku: str, accepted: bool
) -> None:
    reply = LanDevice.from_scan_response({"device": device, "sku": sku}, "10.0.0.66")
    assert (reply is not None) is accepted


@pytest.mark.parametrize("bad", ["\n", "\x00", "\x7f", "\x9f", "\ufdd0", "\uffff"])
async def test_a_topic_a_broker_refuses_is_not_sent_and_the_connection_stays(
    bad: str,
) -> None:
    mqtt = await _connected()
    try:
        await mqtt.subscribe("gv2mqtt/topic-text/#")
        with pytest.raises(ValueError, match="not an MQTT topic"):
            await mqtt.publish(f"gv2mqtt/topic-text/a{bad}", "x")
        await mqtt.publish("gv2mqtt/topic-text/b", "still here")
        assert (await _next(mqtt.client)).payload == b"still here"
    finally:
        await mqtt.disconnect()


async def test_a_topic_in_any_language_is_sent() -> None:
    mqtt: MqttClient = await _connected()
    try:
        await mqtt.subscribe("gv2mqtt/topic-text-ok/#")
        await mqtt.publish("gv2mqtt/topic-text-ok/Größe-睡眠-😀", "x")
        assert (await _next(mqtt.client)).payload == b"x"
    finally:
        await mqtt.disconnect()


def test_a_mode_name_becomes_one_topic_level() -> None:
    assert topic_safe_string("a b/c+d#e\nf\x00") == "a_b_c_d_e_f_"
    assert topic_safe_string("Größe-睡眠") == "Größe-睡眠"
    assert is_publishable(topic_safe_string("\ud800\ufffe\x85"))
