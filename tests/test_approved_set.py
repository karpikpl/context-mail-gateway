"""A live approved set: loaded from a service, kept current, and fail closed when it can't be confirmed."""
import json
import smtplib
import socket
from email.message import EmailMessage

import pytest
from aiosmtpd.controller import Controller

from checker.check import ApprovedSetStale, Checker
from checker.model import MockDecisionClient
from gateway.approved_set import ApprovedSource, BadSet, canonical_sha256, parse, source_from_env
from gateway.audit import MemoryAudit, checked_record
from gateway.delivery import MockDelivery
from gateway.server import TEMPFAIL, GatewayHandler

PACK_BLOCKS = json.load(open("packs/pharma/approved.json"))["blocks"]
DOSE = next(b for b in PACK_BLOCKS if b["id"] == "PA-DOSE-03")
WITHOUT_DOSE = [b for b in PACK_BLOCKS if b["id"] != "PA-DOSE-03"]
NEW = {"id": "PA-NEW-04", "kind": "claim", "name": "the approved Product A claim \u201cProduct A comes in a prefilled pen\u201d",
       "text": "Product A comes in a prefilled pen that you keep in the refrigerator."}


def body(blocks, sha=None, version="v7"):
    return json.dumps({"sha256": sha or canonical_sha256(blocks), "data_version": version, "blocks": blocks}).encode()


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class Service:
    """A fake approved-set service: answers in order, records the headers it was sent."""

    def __init__(self, *answers):
        self.answers, self.seen = list(answers), []

    def __call__(self, headers):
        self.seen.append(dict(headers))
        a = self.answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a


def source(*answers, max_age=300.0):
    clock = Clock()
    return ApprovedSource("https://claims.example/gateway/approved-set", lambda: "k", max_age=max_age,
                          get=Service(*answers), clock=clock), clock


def test_a_set_is_accepted_only_when_its_hash_matches_its_blocks():
    s = parse(body(PACK_BLOCKS))
    assert [b.id for b in s.blocks] == [b["id"] for b in PACK_BLOCKS] and s.data_version == "v7"
    for bad in (body(PACK_BLOCKS, sha="0" * 64), body([]), b"not json",
                body([{**DOSE, "kind": "poem"}]), body([{"id": "X", "kind": "claim"}], sha="0" * 64)):
        with pytest.raises(BadSet):
            parse(bad)


def test_it_asks_with_the_key_and_the_last_hash_and_keeps_the_last_good_set():
    src, clock = source((200, body(PACK_BLOCKS)), (304, b""), RuntimeError("timeout (test)"), (200, b"{}"), (500, b""))
    assert src.refresh() and src.current()[1]
    first = src.current()[0]
    assert src._get.seen[0]["X-Gateway-Key"] == "k" and "If-None-Match" not in src._get.seen[0]
    clock.t += 30
    assert src.refresh() and src._get.seen[1]["If-None-Match"] == f'"{first.sha256}"'
    for _ in range(3):                                   # a timeout, a bad body, a 500
        clock.t += 30
        assert not src.refresh()
        assert src.current()[0] is first
    assert src.current()[1]                              # confirmed 90 s ago: still fresh
    clock.t += 300
    assert not src.current()[1] and src.info()["fresh"] is False


def checker_with(src):
    c = Checker(client=MockDecisionClient())
    c.approved_source = src
    return c


def test_a_withdrawn_claim_is_not_approved_text_and_a_new_one_is():
    src, _ = source((200, body(WITHOUT_DOSE + [NEW])))
    src.refresh()
    c = checker_with(src)
    v = c.check("Dosing", f"Hi Dr. Moss,\n{DOSE['text']}\nSam")
    # Read as the rep's own words: the model gets the sentence, not an [APPROVED:...] marker.
    assert "PA-DOSE-03" not in v.approved_ids and "[APPROVED:" not in v.review_text and "recommended dose" in v.review_text
    assert v.approved_set["sha256"] == canonical_sha256(WITHOUT_DOSE + [NEW]) and v.approved_set["fresh"]
    assert c.check("Pen", f"Hi Dr. Moss,\n{NEW['text']}\nSam").approved_ids == ["PA-NEW-04"]


def test_a_stale_set_holds_back_only_email_with_approved_text():
    src, clock = source((200, body(PACK_BLOCKS)), max_age=300)
    src.refresh()
    clock.t += 301
    c = checker_with(src)
    with pytest.raises(ApprovedSetStale):
        c.check("Dosing", f"Hi Dr. Moss,\n{DOSE['text']}\nSam")
    with pytest.raises(ApprovedSetStale):                # an edited block counts too
        c.check("Dosing", "Hi Dr. Moss,\n" + DOSE["text"].replace("every two", "every three") + "\nSam")
    v = c.check("Thursday", "Hi Dr. Moss,\nThursday at 3 works for me.\nSam")
    assert v.outcome == "send" and v.approved_set["fresh"] is False


def test_before_the_first_load_the_packs_text_decides_what_waits():
    src, _ = source(RuntimeError("no route (test)"))
    assert not src.refresh()
    c = checker_with(src)
    with pytest.raises(ApprovedSetStale):
        c.check("Dosing", f"Hi Dr. Moss,\n{DOSE['text']}\nSam")
    assert c.check("Thursday", "Hi Dr. Moss,\nThursday at 3 works for me.\nSam").outcome == "send"


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_the_gateway_answers_451_and_sends_nothing_while_the_set_is_stale():
    src, clock = source((200, body(PACK_BLOCKS)))
    src.refresh()
    clock.t += 1000
    h = GatewayHandler(checker_with(src), MockDelivery(), check_timeout=5.0, audit=MemoryAudit())
    ctl = Controller(h, hostname="127.0.0.1", port=free_port())
    ctl.start()
    try:
        m = EmailMessage()
        m["From"], m["To"], m["Subject"] = "sam@rep.example", "dr.moss@clinic.example", "Dosing"
        m.set_content(f"Hi Dr. Moss,\n{DOSE['text']}\nSam")
        with pytest.raises(smtplib.SMTPDataError) as e, smtplib.SMTP("127.0.0.1", ctl.port) as s:
            s.sendmail("sam@rep.example", ["dr.moss@clinic.example"], m.as_bytes())
        assert f"{e.value.smtp_code} {e.value.smtp_error.decode()}" == TEMPFAIL
        assert h.delivery.sent == [] and h.holds.pending() == [] and h.audit.items == {}
    finally:
        ctl.stop()


def test_the_audit_record_names_the_set_the_check_used():
    src, _ = source((200, body(PACK_BLOCKS)))
    src.refresh()
    c = checker_with(src)
    v = c.check("Dosing", f"Hi Dr. Moss,\n{DOSE['text']}\n{PACK_BLOCKS[-1]['text']}\nSam")
    rec = checked_record({"check_id": "c1", "message_id": "<m@rep.example>", **v.record()}, v, c.pack, c.client,
                         "sam@rep.example", ["dr.moss@clinic.example"])
    assert rec["approved_blocks"]["set"]["sha256"] == canonical_sha256(PACK_BLOCKS)
    assert rec["approved_blocks"]["set"]["source"] == "service" and "PA-DOSE-03" in rec["approved_blocks"]["matched"]
    plain = Checker(client=MockDecisionClient())
    v2 = plain.check("Thursday", "Thursday at 3 works.")
    rec2 = checked_record({"check_id": "c2", "message_id": None, **v2.record()}, v2, plain.pack, plain.client, "a@b.c", [])
    assert rec2["approved_blocks"]["set"]["source"] == "pack"


def test_settings_need_https_and_a_key(monkeypatch):
    for k in ("APPROVED_SET_URL", "APPROVED_SET_KEY", "APPROVED_SET_KEY_SECRET_URI", "APPROVED_SET_ALLOW_HTTP"):
        monkeypatch.delenv(k, raising=False)
    assert source_from_env() is None
    monkeypatch.setenv("APPROVED_SET_URL", "http://claims.example/gateway/approved-set")
    with pytest.raises(SystemExit):
        source_from_env()
    monkeypatch.setenv("APPROVED_SET_URL", "https://claims.example/gateway/approved-set")
    with pytest.raises(SystemExit):
        source_from_env()
    monkeypatch.setenv("APPROVED_SET_KEY", "k")
    assert source_from_env().poll == 30.0
