"""The SMTP listener fails closed on TLS: no certificate it could load, no start."""
import datetime
import ssl

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from checker.check import Checker
from checker.model import MockDecisionClient
from gateway.delivery import MockDelivery
from gateway.server import GatewayHandler, listener_tls

TLS_VARS = ("TLS_MODE", "TLS_CERT_SECRET_URI", "TLS_CERT_PEM", "TLS_CERT", "TLS_KEY")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for k in TLS_VARS:
        monkeypatch.delenv(k, raising=False)


def self_signed(tmp_path):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "gateway.example")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=1)).sign(key, hashes.SHA256()))
    pem = tmp_path / "cert.pem"
    pem.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                      serialization.NoEncryption()) + cert.public_bytes(serialization.Encoding.PEM))
    return str(pem)


def test_no_certificate_means_no_start_by_default():
    with pytest.raises(SystemExit):
        listener_tls(None, None)


def test_a_configured_certificate_that_did_not_load_stops_it_even_with_tls_off(monkeypatch):
    # Key Vault unreachable at start: _cert_files() returns no certificate.
    monkeypatch.setenv("TLS_CERT_SECRET_URI", "https://vault.example/secrets/gateway")
    monkeypatch.setenv("TLS_MODE", "off")
    with pytest.raises(SystemExit):
        listener_tls(None, None)


def test_a_certificate_file_that_is_not_a_certificate_stops_it(tmp_path, monkeypatch):
    bad = tmp_path / "bad.pem"
    bad.write_text("not a certificate")
    monkeypatch.setenv("TLS_CERT", str(bad))
    with pytest.raises(SystemExit):
        listener_tls(str(bad), None)


def test_plain_smtp_only_when_asked_for_and_nothing_is_configured(monkeypatch, caplog):
    monkeypatch.setenv("TLS_MODE", "off")
    assert listener_tls(None, None) is None
    assert "Local tests only" in caplog.text
    with pytest.raises(SystemExit):              # the Exchange client certificate check needs TLS
        listener_tls(None, None, exo_cert_mode="require")
    monkeypatch.setenv("TLS_MODE", "sometimes")
    with pytest.raises(SystemExit):
        listener_tls(None, None)


def test_a_good_certificate_gives_a_tls_context(tmp_path, monkeypatch):
    pem = self_signed(tmp_path)
    monkeypatch.setenv("TLS_CERT", pem)
    assert isinstance(listener_tls(pem, None), ssl.SSLContext)


def test_the_check_records_kept_in_memory_are_bounded(monkeypatch):
    monkeypatch.setenv("RECORDS_KEPT", "50")
    h = GatewayHandler(Checker(client=MockDecisionClient()), MockDelivery())
    for i in range(500):
        h.records.append({"check_id": str(i)})
    assert len(h.records) == 50 and h.records[0]["check_id"] == "450"
