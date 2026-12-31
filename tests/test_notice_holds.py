import json
import os

import pytest

from checker.check import Checker
from checker.model import ParseFailure, chat_schema, decision_request, parse_chat
from checker.check import load_pack
from checker.notice import MAX_TEXT, reject_line
from gateway.delivery import MockDelivery
from gateway.holds import AzureHoldStore, FileHoldStore, HoldWriteError


def test_reject_line_says_what_why_and_fix_in_one_ascii_line(checker):
    v = checker.check("", "Product A is approved for most adults with plaque psoriasis who are candidates "
                          "for systemic therapy. Between us it clears skin faster than the pill \u201cthey\u201d use.")
    line = reject_line(v, "0123456789abcdef")
    assert line.startswith("550 5.7.1 Not sent:")
    assert "Flagged:" in line and "Why:" in line and "Fix:" in line and line.endswith("Ref 01234567")
    assert line.isascii() and "\n" not in line and len(line) <= MAX_TEXT + 10


def test_finance_promise_is_returned_with_its_fix():
    v = Checker(pack="finance").check("Your account", "Good news, this fund is guaranteed to return 8% a year.")
    assert v.outcome == "return"
    assert "QF-RISK-01" in reject_line(v, "x" * 36)


def test_file_store_survives_a_restart(tmp_path):
    s = FileHoldStore(tmp_path)
    h = s.put("hold_compliance", "rep@example.com", ["dr@example.org"], b"raw", {"route": "hold_compliance"})
    again = FileHoldStore(tmp_path)
    [p] = again.pending()
    assert p.id == h.id and p.content == b"raw"
    d = MockDelivery()
    again.release(h.id, "officer-1", d)
    assert d.sent and FileHoldStore(tmp_path).pending() == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write to a read-only folder")
def test_file_store_write_failure_raises(tmp_path):
    s = FileHoldStore(tmp_path)
    (tmp_path).chmod(0o500)
    try:
        with pytest.raises(HoldWriteError):
            s.put("q", "a", ["b"], b"x", {})
    finally:
        tmp_path.chmod(0o700)


class FakeBlob:
    def __init__(self, data): self.data = data
    def readall(self): return self.data


class FakeContainer:
    def __init__(self, fail=False): self.blobs, self.fail = {}, fail
    def upload_blob(self, name, data, overwrite=False):
        if self.fail:
            raise RuntimeError("storage down")
        self.blobs[name] = data
    def download_blob(self, name): return FakeBlob(self.blobs[name])


class FakeTable:
    def __init__(self): self.rows = {}
    def create_entity(self, e): self.rows[e["RowKey"]] = dict(e)
    def upsert_entity(self, e): self.rows[e["RowKey"]] = dict(e)
    def get_entity(self, pk, rk): return self.rows[rk]
    def query_entities(self, q): return [r for r in self.rows.values() if r["decision"] == ""]


def test_azure_store_round_trip_and_decisions():
    s = AzureHoldStore("https://x.blob.core.windows.net", container=FakeContainer(), table=FakeTable())
    h = s.put("hold_supervision", "rep@example.com", ["c@example.org"], b"raw", {"k": 1})
    [p] = s.pending("hold_supervision")
    assert p.content == b"raw" and p.record == {"k": 1}
    s.reject(h.id, "principal-1")
    assert s.pending() == [] and s.get(h.id).decision == "rejected"


def test_azure_store_failure_is_a_write_error():
    s = AzureHoldStore("https://x", container=FakeContainer(fail=True), table=FakeTable())
    with pytest.raises(HoldWriteError):
        s.put("q", "a", ["b"], b"x", {})


def test_gateway_answers_451_when_the_hold_cannot_be_stored():
    import asyncio
    from types import SimpleNamespace

    from checker.model import MockDecisionClient
    from gateway.server import GatewayHandler

    class Broken:
        def put(self, *a):
            raise HoldWriteError("down")

    h = GatewayHandler(Checker(client=MockDecisionClient()), MockDelivery(), Broken())
    env = SimpleNamespace(content=b"Subject: x\r\n\r\nWould you like to join me for dinner on Friday?\r\n",
                          mail_from="rep@example.com", rcpt_tos=["dr@example.org"])
    assert asyncio.run(h.handle_DATA(None, None, env)).startswith("451")


def test_chat_output_that_is_not_json_is_a_parse_failure():
    pack = load_pack("finance")
    with pytest.raises(ParseFailure):
        parse_chat("not json", pack)
    with pytest.raises(ParseFailure):
        parse_chat(json.dumps({"email_type": {}}), pack)


def test_chat_probabilities_are_normalised():
    pack = load_pack("finance")
    opts = list(next(q for q in pack["questions"] if q["id"] == "email_type")["options"])
    raw = {"email_type": {o: (2.0 if o == "logistics" else 0.0) for o in opts},
           "promises_outcome": 0.1, "omits_risk": 0.2, "selective_performance": 0.0,
           "mentions_complaint": 0.0, "off_channel": 0.0}
    a = parse_chat(json.dumps(raw), pack)
    assert a["email_type"]["logistics"] == 1.0


def test_chat_schema_and_decision_request_cover_every_question():
    pack = load_pack("finance")
    ids = [q["id"] for q in pack["questions"]]
    assert chat_schema(pack)["required"] == ids
    assert list(decision_request("x", pack, "d")["questions"]) == ids


def test_admin_lists_and_rejects(tmp_path, monkeypatch, capsys):
    from gateway import admin
    monkeypatch.setenv("HOLD_STORE", "file")
    monkeypatch.setenv("HOLD_DIR", str(tmp_path))
    h = FileHoldStore(tmp_path).put("hold_compliance", "a@x", ["b@y"], b"raw",
                                    {"reasons": [{"text": "offers_value at 0.99"}]})
    assert admin.main(["list"]) == 0
    assert h.id in capsys.readouterr().out
    assert admin.main(["reject", h.id, "officer-1"]) == 0
    assert FileHoldStore(tmp_path).pending() == []


def test_pkcs12_secret_becomes_pem_with_its_chain():
    import base64
    import datetime as dt

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.serialization import NoEncryption, pkcs12
    from cryptography.x509.oid import NameOID

    from gateway.server import secret_to_pem

    def cert(name, key, issuer=None, issuer_key=None):
        now = dt.datetime.now(dt.timezone.utc)
        subj = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
        return (x509.CertificateBuilder().subject_name(subj).issuer_name(issuer or subj)
                .public_key(key.public_key()).serial_number(x509.random_serial_number())
                .not_valid_before(now).not_valid_after(now + dt.timedelta(days=1))
                .sign(issuer_key or key, hashes.SHA256()))

    ca_key, leaf_key = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    ca = cert("Test CA", ca_key)
    leaf = cert("<gateway-host>", leaf_key, ca.subject, ca_key)
    p12 = pkcs12.serialize_key_and_certificates(b"gw", leaf_key, leaf, [ca], NoEncryption())
    pem = secret_to_pem(base64.b64encode(p12).decode(), "application/x-pkcs12")
    assert pem.startswith("-----BEGIN PRIVATE KEY-----")
    assert pem.count("-----BEGIN CERTIFICATE-----") == 2
    assert secret_to_pem("-----BEGIN X-----", "application/x-pem-file") == "-----BEGIN X-----"


def test_reviewer_sees_redacted_text_and_reveal_is_logged(tmp_path, monkeypatch, capsys):
    import asyncio
    from types import SimpleNamespace

    from checker.model import MockDecisionClient
    from gateway import admin
    from gateway.server import GatewayHandler

    store = FileHoldStore(tmp_path)
    h = GatewayHandler(Checker(client=MockDecisionClient()), MockDelivery(), store)
    body = b"Subject: Friday\r\n\r\nDr. Ana Lee, would you like dinner on Friday? Call 555-201-3344.\r\n"
    env = SimpleNamespace(content=body, mail_from="rep@example.com", rcpt_tos=["dr.lee@example.org"])
    assert asyncio.run(h.handle_DATA(None, None, env)).startswith("250")
    monkeypatch.setenv("HOLD_STORE", "file")
    monkeypatch.setenv("HOLD_DIR", str(tmp_path))
    assert admin.main(["list"]) == 0
    view = capsys.readouterr().out
    assert "[NAME1]" in view and "[PHONE1]" in view
    # The whole phone number, not "555": the hold ID and the timestamp in the view are random digits.
    assert "Lee" not in view and "555-201-3344" not in view and "201-3344" not in view and "example.org" not in view
    [held] = store.pending()
    with pytest.raises(ValueError):
        store.reveal(held.id, "officer-1", " ")
    assert admin.main(["reveal", held.id, "officer-1", "check", "the", "name"]) == 0
    assert "Ana Lee" in capsys.readouterr().out
    assert FileHoldStore(tmp_path).get(held.id).record["reveals"][0]["by"] == "officer-1"
