"""Tests for P12 certificate extraction."""

from __future__ import annotations

import base64
import binascii
import tempfile
from pathlib import Path

import pytest

from app.iot_api.client import extract_p12_to_pem


class TestExtractP12ToPem:
    def _generate_test_p12(self, password: str, *, legacy: bool = False) -> bytes:
        """Generate a self-signed P12 for testing.

        legacy=True writes the PBES1 SHA1-3DES + SHA1-MAC form that older OpenSSL / Java keystores
        (and possibly Govee's IoT cert bundle) emit — so a cryptography/OpenSSL upgrade that drops
        legacy PKCS#12 decryption fails here instead of only at runtime.
        """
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
        encryption: serialization.KeySerializationEncryption
        if legacy:
            encryption = (
                serialization.PrivateFormat.PKCS12.encryption_builder()
                .kdf_rounds(2048)
                .key_cert_algorithm(pkcs12.PBES.PBESv1SHA1And3KeyTripleDESCBC)
                .hmac_hash(hashes.SHA1())
                .build(password.encode())
            )
        else:
            encryption = serialization.BestAvailableEncryption(password.encode())
        p12_data = pkcs12.serialize_key_and_certificates(
            name=b"test",
            key=key,
            cert=cert,
            cas=None,
            encryption_algorithm=encryption,
        )
        return p12_data

    @pytest.mark.parametrize(
        "legacy", [False, True], ids=["modern-aes", "legacy-sha1-3des"]
    )
    def test_extract_p12_creates_pem_files(self, legacy: bool) -> None:
        password = "testpassword"
        p12_data = self._generate_test_p12(password, legacy=legacy)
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

    def test_extract_p12_wrong_password(self) -> None:
        p12_data = self._generate_test_p12("correct")
        p12_base64 = base64.b64encode(p12_data).decode()

        with tempfile.TemporaryDirectory() as tmpdir:
            cert_path = Path(tmpdir) / "cert.pem"
            key_path = Path(tmpdir) / "key.pem"

            with pytest.raises(ValueError, match="Invalid password or PKCS12 data"):
                extract_p12_to_pem(p12_base64, "wrong", cert_path, key_path)

    def test_extract_p12_invalid_base64(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cert_path = Path(tmpdir) / "cert.pem"
            key_path = Path(tmpdir) / "key.pem"

            with pytest.raises(binascii.Error):
                extract_p12_to_pem("not-valid-base64!!!", "pass", cert_path, key_path)
