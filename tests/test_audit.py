"""Every checked email gets an append-only audit record, and so does every reviewer decision."""
import hashlib
import json
import smtplib
import socket
from email.message import EmailMessage

import pytest
from aiosmtpd.controller import Controller

from checker.check import Checker
from checker.model import MockDecisionClient
from gateway.audit import AuditWriteError, AzureAudit, FileAudit, MemoryAudit, message_hash
from gateway.delivery import MockDelivery
from gateway.server import TEMPFAIL, GatewayHandler

SAFE = "Thursday at 3 works for me. See you then, quokka."
HELD = "Happy to cover lunch for your whole team on Friday, quokka."
CHANGED = "Product A is approved for most adults with plaque psoriasis who are candidates for systemic therapy."


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def gateway():
    started = []

    def start(audit):
        h = GatewayHandler(Checker(client=MockDecisionClient()), MockDelivery(), check_timeout=5.0, audit=audit)
        c = Controller(h, hostname="127.0.0.1", port=free_port())
        c.start()
        started.append(c)
        return h, c.port

    yield start
    for c in started:
        c.stop()


def send(port, body, message_id):
    m = EmailMessage()
    m["From"], m["To"], m["Cc"] = "sam.rivera@rep.example", "dr.moss@clinic.example", "office@clinic.example"
    m["Subject"], m["Message-ID"] = "Quokka visit", message_id
    m.set_content(body)
    with smtplib.SMTP("127.0.0.1", port) as s:
        s.sendmail("sam.rivera@rep.example", ["dr.moss@clinic.example", "office@clinic.example"], m.as_bytes())


def test_a_sent_email_has_a_record_with_the_decision_and_nothing_from_the_email(gateway):
    audit = MemoryAudit()
    h, port = gateway(audit)
    send(port, SAFE, "<a1@rep.example>")
    [rec] = audit.find(hashlib.sha256(b"<a1@rep.example>").hexdigest())
    assert rec["event"] == "checked" and rec["outcome"] == "send" and rec["route"] == "send"
    assert rec["decided_by"] == {"type": "gateway"} and rec["check_id"] == h.records[-1]["check_id"]
    assert rec["sender_domain"] == "rep.example" and rec["recipient_domains"] == ["clinic.example"]
    assert rec["recipient_count"] == 2
    assert rec["pack"]["name"] == "pharma-rep-email" and rec["pack"]["hash"].startswith("sha256:")
    assert rec["questions_sha256"].startswith("sha256:") and rec["model"]["client"] == "mock"
    q = {x["id"]: x for x in rec["questions"]}
    assert set(q) == {"email_type", "mentions_unapproved_use", "offers_value"}
    assert q["offers_value"]["scores"]["true"] < 0.5 and "hold_at" in q["offers_value"]["cutoffs"]
    text = json.dumps(rec)
    for secret in ("quokka", "Quokka", "Thursday", "sam.rivera", "dr.moss", "office@", "<a1@rep.example>"):
        assert secret not in text


def test_held_and_returned_emails_have_records_before_the_action(gateway):
    audit = MemoryAudit()
    h, port = gateway(audit)
    send(port, HELD, "<a2@rep.example>")
    [held] = audit.find(message_hash("<a2@rep.example>"))
    assert held["outcome"] == "hold" and held["route"] == "hold_compliance"
    assert "offers_value" in [r["id"] for r in held["reasons"]]
    with pytest.raises(smtplib.SMTPDataError) as e:
        send(port, CHANGED, "<a3@rep.example>")
    assert e.value.smtp_code == 550
    [ret] = audit.find(message_hash("a3@rep.example"))      # with or without the angle brackets
    assert ret["outcome"] == "return" and ret["approved_blocks"]["changed"]


def test_no_audit_record_means_451_and_nothing_sent_or_held(gateway):
    class Broken(MemoryAudit):
        def append(self, event):
            raise AuditWriteError("storage down (test)")

    h, port = gateway(Broken())
    for body, mid in ((SAFE, "<a4@rep.example>"), (HELD, "<a5@rep.example>")):
        with pytest.raises(smtplib.SMTPDataError) as e:
            send(port, body, mid)
        assert f"{e.value.smtp_code} {e.value.smtp_error.decode()}" == TEMPFAIL
    assert h.delivery.sent == [] and h.holds.pending() == []


def test_the_file_store_never_overwrites_and_lists_in_order(tmp_path):
    a = FileAudit(tmp_path)
    key = message_hash("<f1@rep.example>")
    for event in ("checked", "released"):
        a.append({"event": event, "at": "2026-12-31T06:00:00Z", "message_id_sha256": key, "check_id": "c1"})
    assert [r["event"] for r in a.find(key)] == ["checked", "released"]
    assert a.find(message_hash("<other@rep.example>")) == []


def test_the_azure_store_writes_new_blobs_only_and_reports_failures():
    class Container:
        def __init__(self):
            self.blobs, self.fail = {}, False

        def upload_blob(self, name, data, overwrite):
            assert overwrite is False
            if self.fail:
                raise RuntimeError("409 (test)")
            self.blobs[name] = data

        def list_blobs(self, name_starts_with):
            return [type("B", (), {"name": n}) for n in self.blobs if n.startswith(name_starts_with)]

        def download_blob(self, name):
            return type("D", (), {"readall": lambda s: self.blobs[name]})()

    c = Container()
    a = AzureAudit("https://unused.example", container=c)
    key = message_hash("<z1@rep.example>")
    a.append({"event": "checked", "at": "2026-12-31T06:00:00Z", "message_id_sha256": key, "check_id": "c9"})
    assert [r["check_id"] for r in a.find(key)] == ["c9"]
    c.fail = True
    with pytest.raises(AuditWriteError):
        a.append({"event": "checked", "at": "2026-12-31T06:00:01Z", "message_id_sha256": key, "check_id": "c10"})
