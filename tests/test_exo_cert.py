"""The Exchange Online client certificate check, with generated certificates.

A generated root stands in for the public roots. The chain tests run anywhere.
The session tests run a real STARTTLS session against the gateway; they need
Python's OpenSSL as a shared library (the container image has it) and are
skipped elsewhere."""
import datetime
import logging
import smtplib
import ssl

import pytest
from aiosmtpd.controller import Controller

from checker.check import Checker
from checker.model import MockDecisionClient
from gateway import exo_cert
from gateway.delivery import MockDelivery
from gateway.server import GatewayHandler

x509 = pytest.importorskip("cryptography.x509")
from cryptography.hazmat.primitives import hashes, serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID  # noqa: E402

from tests.test_gateway import free_port  # noqa: E402

NOW = datetime.datetime.now(datetime.timezone.utc)
SERVER_ONLY = (ExtendedKeyUsageOID.SERVER_AUTH,)  # what Exchange Online's certificate carries
DER = serialization.Encoding.DER


def _name(cn):
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])


def _key_usage(ca):
    return x509.KeyUsage(digital_signature=True, key_cert_sign=ca, crl_sign=ca, content_commitment=False,
                         key_encipherment=False, data_encipherment=False, key_agreement=False,
                         encipher_only=False, decipher_only=False)


def make_ca(cn="Test Root", issuer=None, days=30):
    key = ec.generate_private_key(ec.SECP256R1())
    signer_key, signer_name = (issuer[0], issuer[1].subject) if issuer else (key, _name(cn))
    b = (x509.CertificateBuilder().subject_name(_name(cn)).issuer_name(signer_name)
         .public_key(key.public_key()).serial_number(x509.random_serial_number())
         .not_valid_before(NOW - datetime.timedelta(days=1)).not_valid_after(NOW + datetime.timedelta(days=days))
         .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
         .add_extension(_key_usage(True), critical=True)
         .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
         .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(signer_key.public_key()), critical=False))
    return key, b.sign(signer_key, hashes.SHA256())


def make_leaf(ca, cn, sans=(), eku=SERVER_ONLY, days=30):
    ca_key, ca_cert = ca
    key = ec.generate_private_key(ec.SECP256R1())
    b = (x509.CertificateBuilder().subject_name(_name(cn)).issuer_name(ca_cert.subject)
         .public_key(key.public_key()).serial_number(x509.random_serial_number())
         .not_valid_before(NOW - datetime.timedelta(days=1)).not_valid_after(NOW + datetime.timedelta(days=days))
         .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
         .add_extension(_key_usage(False), critical=True)
         .add_extension(x509.ExtendedKeyUsage(list(eku)), critical=False)
         .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
         .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False))
    if sans:
        b = b.add_extension(x509.SubjectAlternativeName([x509.DNSName(s) for s in sans]), critical=False)
    return key, b.sign(ca_key, hashes.SHA256())


@pytest.fixture(scope="module")
def pki():
    root = make_ca()
    inter = make_ca("Test Issuing CA", issuer=root)
    return {"root": root, "inter": inter, "roots": [root[1]]}


def chain(*certs):
    return [c.public_bytes(DER) for c in certs]


# ---------------------------------------------------------------- names

@pytest.mark.parametrize("name,ok", [
    ("mail.protection.outlook.com", True),
    ("*.mail.protection.outlook.com", True),
    ("contoso-com.mail.protection.outlook.com", True),
    ("Mail.Protection.Outlook.com.", True),
    ("a.b.mail.protection.outlook.com", False),
    ("mail.protection.outlook.com.evil.example", False),
    ("evilmail.protection.outlook.com", False),
    ("outlook.com", False),
])
def test_exchange_names(name, ok):
    assert exo_cert.is_exo_name(name) is ok


def test_bad_mode_is_refused(monkeypatch):
    monkeypatch.setenv("EXO_CLIENT_CERT", "maybe")
    with pytest.raises(ValueError):
        exo_cert.mode_from_env()


def test_default_mode_is_log(monkeypatch):
    monkeypatch.delenv("EXO_CLIENT_CERT", raising=False)
    assert exo_cert.mode_from_env() == "log"


# ---------------------------------------------------------------- chains

def test_exchange_chain_is_valid(pki):
    _, leaf = make_leaf(pki["inter"], "mail.protection.outlook.com",
                        ["mail.protection.outlook.com", "*.mail.protection.outlook.com", "outlook.com"])
    r = exo_cert.check_chain(chain(leaf, pki["inter"][1]), roots=pki["roots"])
    assert r["status"] == "valid" and r["matched"] == "mail.protection.outlook.com"


def test_wildcard_only_is_valid(pki):
    _, leaf = make_leaf(pki["inter"], "Some Org", ["*.mail.protection.outlook.com"])
    assert exo_cert.check_chain(chain(leaf, pki["inter"][1]), roots=pki["roots"])["status"] == "valid"


def test_missing_intermediate_is_untrusted(pki):
    _, leaf = make_leaf(pki["inter"], "mail.protection.outlook.com", ["mail.protection.outlook.com"])
    assert exo_cert.check_chain(chain(leaf), roots=pki["roots"])["status"] == "untrusted"


def test_other_root_is_untrusted(pki):
    other = make_ca("Other Root")
    _, leaf = make_leaf(other, "mail.protection.outlook.com", ["mail.protection.outlook.com"])
    r = exo_cert.check_chain(chain(leaf), roots=pki["roots"])
    assert r["status"] == "untrusted" and r["error"]


def test_self_signed_exchange_name_is_untrusted(pki):
    _, cert = make_ca("mail.protection.outlook.com")
    assert exo_cert.check_chain(chain(cert), roots=pki["roots"])["status"] == "untrusted"


def test_expired_is_untrusted(pki):
    _, leaf = make_leaf(pki["inter"], "mail.protection.outlook.com", ["mail.protection.outlook.com"], days=30)
    later = NOW + datetime.timedelta(days=60)
    assert exo_cert.check_chain(chain(leaf, pki["inter"][1]), roots=pki["roots"], now=later)["status"] == "untrusted"


def test_name_only_in_common_name_is_untrusted(pki):
    # The verifier follows the Web PKI rules: the name must be in the SAN.
    _, leaf = make_leaf(pki["inter"], "mail.protection.outlook.com", ["relay.example.net"])
    assert exo_cert.check_chain(chain(leaf, pki["inter"][1]), roots=pki["roots"])["status"] == "untrusted"


def test_other_name_is_wrong_name(pki):
    _, leaf = make_leaf(pki["inter"], "relay.example.net", ["relay.example.net"])
    r = exo_cert.check_chain(chain(leaf, pki["inter"][1]), roots=pki["roots"])
    assert r["status"] == "wrong-name" and "relay.example.net" in r["names"]


def test_lookalike_name_is_wrong_name(pki):
    _, leaf = make_leaf(pki["inter"], "x", ["mail.protection.outlook.com.evil.example"])
    assert exo_cert.check_chain(chain(leaf, pki["inter"][1]), roots=pki["roots"])["status"] == "wrong-name"


def test_no_certificate():
    assert exo_cert.check_chain([])["status"] == "none"


# ---------------------------------------------------------------- sessions

needs_hook = pytest.mark.skipif(exo_cert._libssl() is None,
                                reason="Python's OpenSSL is not a shared library here; run in the container image")


def _pem(tmp_path, name, key, cert, *extra):
    p = tmp_path / name
    p.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                    serialization.NoEncryption())
                  + b"".join(c.public_bytes(serialization.Encoding.PEM) for c in (cert, *extra)))
    return str(p)


@pytest.fixture
def tls_gateway(pki, tmp_path, monkeypatch):
    monkeypatch.setattr(exo_cert, "default_roots", lambda: tuple(pki["roots"]))
    server_pem = _pem(tmp_path, "server.pem", *make_leaf(pki["root"], "localhost", ["localhost"]))
    started = []

    def start(mode):
        ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        ctx.load_cert_chain(server_pem)
        exo_cert.request_client_cert(ctx, mode)
        h = GatewayHandler(Checker(client=MockDecisionClient()), MockDelivery(), check_timeout=5.0,
                           exo_cert_mode=mode)
        c = Controller(h, hostname="127.0.0.1", port=free_port(), server_hostname="localhost",
                       tls_context=ctx, require_starttls=True)
        c.start()
        started.append(c)
        return h, c.port

    yield start
    for c in started:
        c.stop()


def send(port, client_pem=None):
    ctx = ssl.create_default_context()
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
    if client_pem:
        ctx.load_cert_chain(client_pem)
    with smtplib.SMTP("127.0.0.1", port, timeout=10) as s:
        s.starttls(context=ctx)
        return s.sendmail("rep@example.com", ["doctor@example.org"],
                          b"From: rep@example.com\r\nTo: doctor@example.org\r\nSubject: Hi\r\n\r\n"
                          b"Thursday at 3 works for me.\r\n")


def starttls_log(caplog):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("starttls ")]


@pytest.fixture
def exo_client(pki, tmp_path):
    key, leaf = make_leaf(pki["inter"], "mail.protection.outlook.com",
                          ["mail.protection.outlook.com", "*.mail.protection.outlook.com"])
    return _pem(tmp_path, "exo.pem", key, leaf, pki["inter"][1])


@needs_hook
def test_require_accepts_exchange_certificate_with_server_auth_only(tls_gateway, exo_client, caplog):
    caplog.set_level(logging.INFO, logger="gateway")
    h, port = tls_gateway("require")
    send(port, exo_client)
    assert len(h.delivery.sent) == 1
    assert '"status": "valid"' in starttls_log(caplog)[0]


@needs_hook
@pytest.mark.parametrize("make", ["other-name", "other-root", "none"])
def test_require_refuses_everything_else(tls_gateway, pki, tmp_path, make):
    if make == "other-name":
        client = _pem(tmp_path, "c.pem", *make_leaf(pki["inter"], "relay.example.net", ["relay.example.net"]),
                      pki["inter"][1])
    elif make == "other-root":
        client = _pem(tmp_path, "c.pem", *make_leaf(make_ca("Other"), "mail.protection.outlook.com",
                                                    ["mail.protection.outlook.com"]))
    else:
        client = None
    h, port = tls_gateway("require")
    with pytest.raises(smtplib.SMTPResponseException) as e:
        send(port, client)
    assert e.value.smtp_code == 554
    assert h.delivery.sent == []


@needs_hook
def test_log_accepts_untrusted_certificate_and_records_it(tls_gateway, pki, tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="gateway")
    h, port = tls_gateway("log")
    send(port, _pem(tmp_path, "c.pem", *make_leaf(make_ca("Other"), "mail.protection.outlook.com",
                                                  ["mail.protection.outlook.com"])))
    assert len(h.delivery.sent) == 1
    assert '"status": "untrusted"' in starttls_log(caplog)[0]


@needs_hook
def test_log_accepts_no_certificate(tls_gateway, caplog):
    caplog.set_level(logging.INFO, logger="gateway")
    h, port = tls_gateway("log")
    send(port)
    assert len(h.delivery.sent) == 1
    assert '"status": "none"' in starttls_log(caplog)[0]


@needs_hook
def test_off_does_not_ask(tls_gateway, exo_client, caplog):
    caplog.set_level(logging.INFO, logger="gateway")
    h, port = tls_gateway("off")
    send(port, exo_client)
    assert len(h.delivery.sent) == 1
    assert starttls_log(caplog) == []


def test_require_without_the_hook_refuses_to_start(monkeypatch):
    monkeypatch.setattr(exo_cert, "_libssl", lambda: None)
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    with pytest.raises(RuntimeError):
        exo_cert.request_client_cert(ctx, "require")
    assert exo_cert.request_client_cert(ctx, "log") is False
    assert ctx.verify_mode == ssl.CERT_NONE
