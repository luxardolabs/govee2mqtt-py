"""MQTT settings: an empty user or password means none, so the client connects anonymously.

compose.yml passes every broker setting through `environment:`, which sets an empty string
for one the env file leaves out; an empty username would still go into the MQTT CONNECT.
"""

import pytest

from app.config import Config


def _base(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOVEE_API_KEY", "k")
    monkeypatch.setenv("GOVEE_MQTT_HOST", "broker.lan")


def test_absent_user_and_password_are_anonymous(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _base(monkeypatch)
    monkeypatch.delenv("GOVEE_MQTT_USER", raising=False)
    monkeypatch.delenv("GOVEE_MQTT_PASSWORD", raising=False)
    cfg = Config()
    assert cfg.mqtt_user is None
    assert cfg.mqtt_password is None


def test_empty_user_and_password_are_anonymous(monkeypatch: pytest.MonkeyPatch) -> None:
    _base(monkeypatch)
    monkeypatch.setenv("GOVEE_MQTT_USER", "")
    monkeypatch.setenv("GOVEE_MQTT_PASSWORD", "")
    cfg = Config()
    assert cfg.mqtt_user is None
    assert cfg.mqtt_password is None


def test_set_user_and_password_are_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    _base(monkeypatch)
    monkeypatch.setenv("GOVEE_MQTT_USER", "ha")
    monkeypatch.setenv("GOVEE_MQTT_PASSWORD", "secret")
    cfg = Config()
    assert cfg.mqtt_user == "ha"
    assert cfg.mqtt_password == "secret"


def test_empty_host_is_a_startup_error(monkeypatch: pytest.MonkeyPatch) -> None:
    # an env file without the broker host fails the start; it never falls back to another broker
    _base(monkeypatch)
    monkeypatch.setenv("GOVEE_MQTT_HOST", "")
    monkeypatch.delenv("GOVEE_MQTT_HOST_FILE", raising=False)
    with pytest.raises(RuntimeError, match="GOVEE_MQTT_HOST"):
        Config()
