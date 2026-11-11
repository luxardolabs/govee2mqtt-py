"""Tests for P12 certificate extraction."""

from __future__ import annotations

import base64
import tempfile
from pathlib import Path

import pytest

from govee2mqtt.iot_api.client import extract_p12_to_pem


class TestExtractP12ToPem:
    def _generate_test_p12(self, password: str) -> bytes:
        """Generate a self-signed P12 for testing."""
        import datetime

        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.hazmat.primitives.serialization import pkcs12
        from cryptography.x509.oid import NameOID

        # Generate RSA key
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

        # Generate self-signed cert
        subject = issuer = x509.Name(
            [
                x509.NameAttribute(NameOID.COMMON_NAME, "test"),
            ]
        )
        cert = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(issuer)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(datetime.datetime.now(datetime.UTC))
            .not_valid_after(
                datetime.datetime.now(datetime.UTC) + datetime.timedelta(days=365)
            )
            .sign(key, hashes.SHA256())
        )

        # Package as PKCS12
        p12_data = pkcs12.serialize_key_and_certificates(
            name=b"test",
            key=key,
            cert=cert,
            cas=None,
            encryption_algorithm=serialization.BestAvailableEncryption(
                password.encode()
            ),
        )
        return p12_data

    def test_extract_p12_creates_pem_files(self):
        password = "testpassword"
        p12_data = self._generate_test_p12(password)
        p12_base64 = base64.b64encode(p12_data).decode()

        with tempfile.TemporaryDirectory() as tmpdir:
            cert_path = Path(tmpdir) / "cert.pem"
            key_path = Path(tmpdir) / "key.pem"

            extract_p12_to_pem(p12_base64, password, cert_path, key_path)

            assert cert_path.exists()
            assert key_path.exists()

            cert_content = cert_path.read_text()
            key_content = key_path.read_text()

            assert "BEGIN CERTIFICATE" in cert_content
            assert "END CERTIFICATE" in cert_content
            assert "BEGIN PRIVATE KEY" in key_content
            assert "END PRIVATE KEY" in key_content

    def test_extract_p12_wrong_password(self):
        p12_data = self._generate_test_p12("correct")
        p12_base64 = base64.b64encode(p12_data).decode()

        with tempfile.TemporaryDirectory() as tmpdir:
            cert_path = Path(tmpdir) / "cert.pem"
            key_path = Path(tmpdir) / "key.pem"

            with pytest.raises(Exception):
                extract_p12_to_pem(p12_base64, "wrong", cert_path, key_path)

    def test_extract_p12_invalid_base64(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cert_path = Path(tmpdir) / "cert.pem"
            key_path = Path(tmpdir) / "key.pem"

            with pytest.raises(Exception):
                extract_p12_to_pem("not-valid-base64!!!", "pass", cert_path, key_path)
