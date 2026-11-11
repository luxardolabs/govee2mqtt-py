"""Tests for undocumented Govee API models."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest

from app.undoc_api.models import (
    IotKey,
    LoginAccountResponse,
    UndocDeviceEntry,
)

TEST_DATA_DIR = Path(__file__).parent / "test_data"


class TestLoginAccountResponse:
    def test_parse_login_response(self) -> None:
        data = {
            "token": "abc123token",
            "accountId": 999888,
            "topic": "GA/user/account/999888",
            "tokenExpireCycle": 86400,
            "extraField": "ignored",
        }
        resp = LoginAccountResponse.model_validate(data)
        assert resp.token == "abc123token"
        assert resp.account_id == 999888
        assert resp.topic == "GA/user/account/999888"
        assert resp.token_expire_cycle == 86400

    def test_extra_fields_ignored(self) -> None:
        data = {
            "token": "t",
            "accountId": 1,
            "topic": "t",
            "tokenExpireCycle": 100,
            "client": "some-client",
            "pushToken": "x",
        }
        resp = LoginAccountResponse.model_validate(data)
        assert resp.token == "t"


class TestIotKey:
    def test_parse_iot_key(self) -> None:
        data = {
            "endpoint": "a1b2c3d4.iot.us-east-1.amazonaws.com",
            "p12": "AAAA==",
            "p12Pass": "secretpass",
            "log": "some-log-url",
        }
        key = IotKey.model_validate(data)
        assert key.endpoint == "a1b2c3d4.iot.us-east-1.amazonaws.com"
        assert key.p12 == "AAAA=="
        assert key.p12_pass == "secretpass"

    def test_extra_fields_ignored(self) -> None:
        data = {
            "endpoint": "e",
            "p12": "x",
            "p12Pass": "y",
            "log": "z",
        }
        key = IotKey.model_validate(data)
        assert key.endpoint == "e"


class TestUndocDeviceEntry:
    def test_parse_device_entry(self) -> None:
        data = {
            "attributesId": 4,
            "device": "47:13:CF:00:00:00:00:25",
            "deviceExt": {
                "deviceSettings": json.dumps(
                    {
                        "topic": "GD/",
                        "wifiName": "MySSID",
                        "sku": "H6072",
                    }
                ),
                "extResources": "{}",
                "lastDeviceData": '{"online":false}',
            },
            "deviceName": "Primary Bed Hers",
            "goodsType": 30,
            "sku": "H6072",
        }
        entry = UndocDeviceEntry.model_validate(data)
        assert entry.device == "47:13:CF:00:00:00:00:25"
        assert entry.sku == "H6072"
        assert entry.device_name == "Primary Bed Hers"

    def test_get_topic(self) -> None:
        data = {
            "device": "47:13:CF:00:00:00:00:25",
            "deviceExt": {
                "deviceSettings": json.dumps({"topic": "GD/"}),
            },
            "deviceName": "Test",
            "sku": "H6072",
        }
        entry = UndocDeviceEntry.model_validate(data)
        assert entry.device_ext.get_topic() == "GD/"

    @pytest.mark.parametrize(
        "settings",
        ['"just a string"', "[1, 2]", "42", "null", '{"topic": 7}', '{"topic": ""}'],
        ids=[
            "json-string",
            "json-list",
            "json-number",
            "json-null",
            "non-str-topic",
            "empty",
        ],
    )
    def test_get_topic_non_object_settings_is_none(self, settings: str) -> None:
        """deviceSettings that is valid JSON but not an object with a str topic yields no topic."""
        data = {
            "device": "47:13:CF:00:00:00:00:25",
            "deviceExt": {"deviceSettings": settings},
            "deviceName": "Test",
            "sku": "H6072",
        }
        entry = UndocDeviceEntry.model_validate(data)
        assert entry.device_ext.get_topic() is None

    def test_get_topic_missing(self) -> None:
        data = {
            "device": "47:13:CF:00:00:00:00:25",
            "deviceExt": {
                "deviceSettings": json.dumps({"wifiName": "X"}),
            },
            "deviceName": "Test",
            "sku": "H6072",
        }
        entry = UndocDeviceEntry.model_validate(data)
        assert entry.device_ext.get_topic() is None

    def test_get_topic_invalid_json(self) -> None:
        data = {
            "device": "XX",
            "deviceExt": {
                "deviceSettings": "not-json",
            },
            "deviceName": "Test",
            "sku": "H0000",
        }
        entry = UndocDeviceEntry.model_validate(data)
        assert entry.device_ext.get_topic() is None

    def test_parse_from_test_data(self) -> None:
        """Parse the full undoc-device-list.json test fixture."""
        path = TEST_DATA_DIR / "undoc-device-list.json"
        raw = json.loads(path.read_text())
        devices = []
        for entry in raw["devices"]:
            devices.append(UndocDeviceEntry.model_validate(entry))

        assert len(devices) == 10
        # All should have topics
        for dev in devices:
            topic = dev.device_ext.get_topic()
            assert topic == "GD/"

        # First device
        assert devices[0].sku == "H6072"
        assert devices[0].device_name == "Primary Bed Hers"
        assert devices[0].device == "47:13:CF:00:00:00:00:25"


class TestClientId:
    def test_client_id_generation(self) -> None:
        email = "test@example.com"
        client_id = uuid.uuid5(uuid.NAMESPACE_DNS, email).hex
        # Should be deterministic
        assert client_id == uuid.uuid5(uuid.NAMESPACE_DNS, email).hex
        # Should be 32 hex chars
        assert len(client_id) == 32
        assert all(c in "0123456789abcdef" for c in client_id)

    def test_different_emails_different_ids(self) -> None:
        id1 = uuid.uuid5(uuid.NAMESPACE_DNS, "a@example.com").hex
        id2 = uuid.uuid5(uuid.NAMESPACE_DNS, "b@example.com").hex
        assert id1 != id2
