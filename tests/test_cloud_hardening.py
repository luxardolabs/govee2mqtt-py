"""Cloud clients and secrets: the IoT key at rest, _FILE secrets, the root CA
cache, IoT reconnects, hostile cloud responses, and secrets kept out of logs."""

from __future__ import annotations

import asyncio
import datetime
import logging
import os
import stat
from pathlib import Path
from typing import Any

import aiomqtt
import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import NameOID

import app.iot_api.client as iot_client_mod
import app.undoc_api.client as undoc_mod
from app.config import Config
from app.core.logging_config import configure_logging
from app.iot_api.client import IotClient, download_amazon_root_ca, extract_p12_to_pem
from app.undoc_api.client import GoveeUndocApi

P12_PASS = "P12-PASS-SENTINEL-7f3a"
PASSWORD = "ACCOUNT-PASSWORD-SENTINEL-91b2"
TOKEN = "COGNITO-TOKEN-SENTINEL-55aa"


def _p12_b64(password: str) -> str:
    import base64

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "t")])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    blob = pkcs12.serialize_key_and_certificates(
        b"t",
        key,
        cert,
        None,
        serialization.BestAvailableEncryption(password.encode()),
    )
    return base64.b64encode(blob).decode()


# ---------------------------------------------------------------- 1. private key at rest


def test_iot_private_key_not_group_or_world_readable(tmp_path: Path) -> None:
    old = os.umask(0o022)  # the python:slim default the production image runs under
    try:
        extract_p12_to_pem(
            _p12_b64(P12_PASS), P12_PASS, tmp_path / "c.pem", tmp_path / "k.pem"
        )
    finally:
        os.umask(old)
    mode = stat.S_IMODE((tmp_path / "k.pem").stat().st_mode)
    assert mode & 0o077 == 0, f"iot_key.pem mode is {oct(mode)}"


def test_existing_iot_key_file_is_tightened(tmp_path: Path) -> None:
    key = tmp_path / "k.pem"
    key.write_bytes(b"old")
    key.chmod(0o666)
    extract_p12_to_pem(_p12_b64(P12_PASS), P12_PASS, tmp_path / "c.pem", key)
    assert stat.S_IMODE(key.stat().st_mode) == 0o600


def test_control_iot_key_extracted_and_valid(tmp_path: Path) -> None:
    extract_p12_to_pem(
        _p12_b64(P12_PASS), P12_PASS, tmp_path / "c.pem", tmp_path / "k.pem"
    )
    key = serialization.load_pem_private_key(
        (tmp_path / "k.pem").read_bytes(), password=None
    )
    assert isinstance(key, rsa.RSAPrivateKey)
    assert key.key_size == 2048


# ---------------------------------------------------------------- 2. secrets in logs


def _iot_startup_log_line(exc: BaseException, capfd: pytest.CaptureFixture[str]) -> str:
    """The line main.py logs for a failed IoT start, through the app's own logging setup."""
    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers[:], root.level
    configure_logging(service="t", version="0")
    try:
        logging.getLogger("govee2mqtt").warning(
            "IoT client startup failed: %s. Continuing with polling.", exc
        )
        return capfd.readouterr().out
    finally:
        # configure_logging points the root handler at this test's captured stdout,
        # which closes when the test ends.
        root.handlers[:] = saved_handlers
        root.setLevel(saved_level)


@pytest.mark.asyncio
async def test_iotkey_validation_error_does_not_leak_p12_pass(
    capfd: pytest.CaptureFixture[str],
) -> None:
    """Cloud answers the IoT-key call without `endpoint`; main.py logs the exception."""

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": {"p12": "QUJD", "p12Pass": P12_PASS}})

    api = GoveeUndocApi("a@b.c", PASSWORD)
    api._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with pytest.raises(Exception) as ei:
        await api.get_iot_key(TOKEN)
    assert P12_PASS in str(ei.value)  # the raw exception does carry it
    out = _iot_startup_log_line(ei.value, capfd)
    assert "IoT client startup failed" in out
    assert P12_PASS not in out


@pytest.mark.asyncio
async def test_login_validation_error_does_not_leak_token(
    capfd: pytest.CaptureFixture[str],
) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"client": {"token": TOKEN, "accountId": "x", "topic": "t"}}
        )

    api = GoveeUndocApi("a@b.c", PASSWORD)
    api._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with pytest.raises(Exception) as ei:
        await api.login()
    out = _iot_startup_log_line(ei.value, capfd)
    assert TOKEN not in out and PASSWORD not in out


@pytest.mark.asyncio
async def test_login_401_does_not_leak_password(
    capfd: pytest.CaptureFixture[str],
) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="bad creds")

    api = GoveeUndocApi("a@b.c", PASSWORD)
    api._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with pytest.raises(httpx.HTTPStatusError) as ei:
        await api.login()
    out = _iot_startup_log_line(ei.value, capfd)
    assert "401" in out and PASSWORD not in out


# ---------------------------------------------------------------- 3. _FILE secrets


def _base_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for k in list(os.environ):
        if k.startswith("GOVEE_"):
            monkeypatch.delenv(k)
    monkeypatch.setenv("GOVEE_API_KEY", "k")
    monkeypatch.setenv("GOVEE_MQTT_HOST", "broker")


def test_missing_secret_file_is_an_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """GOVEE_MQTT_PASSWORD_FILE names a file that is not there (typo / unmounted secret)."""
    _base_env(monkeypatch)
    monkeypatch.setenv("GOVEE_MQTT_PASSWORD_FILE", str(tmp_path / "missing"))
    with pytest.raises(RuntimeError, match="GOVEE_MQTT_PASSWORD_FILE"):
        Config()


def test_secret_file_that_is_a_directory_is_an_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Docker creates a directory where a bind-mounted secret file is missing."""
    _base_env(monkeypatch)
    monkeypatch.setenv("GOVEE_PASSWORD_FILE", str(tmp_path))
    with pytest.raises(RuntimeError, match="GOVEE_PASSWORD_FILE"):
        Config()


def test_missing_api_key_file_does_not_fall_back_to_stale_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _base_env(monkeypatch)
    monkeypatch.setenv("GOVEE_API_KEY", "OLD-REVOKED-KEY")
    monkeypatch.setenv("GOVEE_API_KEY_FILE", str(tmp_path / "missing"))
    with pytest.raises(RuntimeError) as err:
        Config()
    assert "OLD-REVOKED-KEY" not in str(err.value)


def test_control_secret_file_read_and_stripped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _base_env(monkeypatch)
    f = tmp_path / "pw"
    f.write_text("s3cret\n")
    monkeypatch.setenv("GOVEE_MQTT_PASSWORD_FILE", str(f))
    assert Config().mqtt_password == "s3cret"


# ---------------------------------------------------------------- 4. Amazon root CA cache


def _self_signed_pem() -> bytes:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "root")])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    return cert.public_bytes(serialization.Encoding.PEM)


def _patch_httpx(
    monkeypatch: pytest.MonkeyPatch, calls: list[str], body: bytes | None = None
) -> bytes:
    pem = _self_signed_pem() if body is None else body

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(str(req.url))
        return httpx.Response(200, content=pem)

    real = httpx.AsyncClient

    def factory(*a: Any, **kw: Any) -> httpx.AsyncClient:
        assert kw.get("verify", True) is not False
        return real(transport=httpx.MockTransport(handler))

    monkeypatch.setattr("app.iot_api.client.httpx.AsyncClient", factory)
    return pem


@pytest.mark.asyncio
async def test_corrupt_cached_root_ca_is_replaced(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A truncated (0-byte) CA left by an interrupted write or a full disk."""
    calls: list[str] = []
    _patch_httpx(monkeypatch, calls)
    ca = tmp_path / "AmazonRootCA1.pem"
    ca.write_bytes(b"")
    await download_amazon_root_ca(ca)
    assert b"BEGIN CERTIFICATE" in ca.read_bytes(), f"fetches={calls}"


@pytest.mark.asyncio
async def test_valid_cached_root_ca_is_not_fetched_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[str] = []
    pem = _patch_httpx(monkeypatch, calls)
    ca = tmp_path / "AmazonRootCA1.pem"
    ca.write_bytes(pem)
    await download_amazon_root_ca(ca)
    assert calls == []


@pytest.mark.asyncio
async def test_download_that_is_not_a_certificate_is_not_cached(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[str] = []
    _patch_httpx(monkeypatch, calls, body=b"<html>captive portal</html>")
    ca = tmp_path / "AmazonRootCA1.pem"
    with pytest.raises(ValueError):
        await download_amazon_root_ca(ca)
    assert not ca.exists()


@pytest.mark.asyncio
async def test_control_missing_root_ca_is_downloaded_over_https(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[str] = []
    _patch_httpx(monkeypatch, calls)
    ca = tmp_path / "AmazonRootCA1.pem"
    await download_amazon_root_ca(ca)
    assert calls == ["https://www.amazontrust.com/repository/AmazonRootCA1.pem"]
    assert b"BEGIN CERTIFICATE" in ca.read_bytes()


# ---------------------------------------------------------------- 5. IoT push loop survival


class _FakeMessages:
    def __init__(self, items: list[Any], fail: bool) -> None:
        self._items = list(items)
        self._fail = fail

    def __aiter__(self) -> _FakeMessages:
        return self

    async def __anext__(self) -> Any:
        if self._items:
            return self._items.pop(0)
        if self._fail:
            self._fail = False
            raise aiomqtt.MqttError("Disconnected during message iteration")
        await asyncio.sleep(3600)
        raise StopAsyncIteration


class _Msg:
    def __init__(self, payload: bytes) -> None:
        self.payload = payload


class _FakeClient:
    instances: list[_FakeClient] = []

    def __init__(self, *a: Any, **kw: Any) -> None:
        _FakeClient.instances.append(self)
        first = len(_FakeClient.instances) == 1
        good = _Msg(b'{"sku":"H6072","device":"AA","state":{"onOff":1}}')
        self.messages = _FakeMessages([good] if first else [good], fail=first)

    async def __aenter__(self) -> _FakeClient:
        return self

    async def __aexit__(self, *a: Any) -> None:
        return None

    async def subscribe(self, *a: Any, **kw: Any) -> None:
        return None

    async def publish(self, *a: Any, **kw: Any) -> None:
        return None


def _iot(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> IotClient:
    _FakeClient.instances = []
    monkeypatch.setattr("app.iot_api.client.aiomqtt.Client", _FakeClient)
    monkeypatch.setattr("app.iot_api.client.ssl.SSLContext", lambda *a: _NoSSL())
    return IotClient("ep", tmp_path / "c", tmp_path / "k", tmp_path / "ca", 1, "topic")


class _NoSSL:
    def load_verify_locations(self, *a: Any) -> None: ...
    def load_cert_chain(self, *a: Any, **kw: Any) -> None: ...


@pytest.mark.asyncio
async def test_iot_push_resumes_after_broker_disconnect(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    got: list[str] = []

    async def on_update(sku: str, dev: str, pkt: Any) -> None:
        got.append(dev)

    monkeypatch.setattr(iot_client_mod, "_RECONNECT_INITIAL", 0.01)
    client = _iot(monkeypatch, tmp_path)
    await client.start(on_update)
    for _ in range(200):
        if len(got) >= 2:
            break
        await asyncio.sleep(0.01)
    await client.stop()
    assert len(got) >= 2, "IoT push stopped for good after one disconnect"


@pytest.mark.asyncio
async def test_control_iot_push_delivers_message(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    got: list[str] = []

    async def on_update(sku: str, dev: str, pkt: Any) -> None:
        got.append(dev)

    client = _iot(monkeypatch, tmp_path)
    await client.start(on_update)
    await asyncio.sleep(0.1)
    await client.stop()
    assert got == ["AA"]


# ---------------------------------------------------------------- 6. undoc device list shapes


@pytest.mark.asyncio
async def test_undoc_devices_null_does_not_raise() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"devices": None})

    api = GoveeUndocApi("a@b.c", PASSWORD)
    api._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    assert await api.get_device_list(TOKEN) == []


@pytest.mark.asyncio
async def test_control_undoc_devices_empty_list() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"devices": []})

    api = GoveeUndocApi("a@b.c", PASSWORD)
    api._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    assert await api.get_device_list(TOKEN) == []


_ = undoc_mod
