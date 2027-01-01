"""Events to a CRM (gateway/events.py): one per checked email and one per later decision, with the
addresses as keyed fingerprints and no text from the email; signed; never a reason to fail an email."""
import asyncio
import hashlib
import hmac
import json
from email.message import EmailMessage
from types import SimpleNamespace

import pytest

from checker.check import PACKS, Checker, load_pack
from gateway.audit import MemoryAudit
from gateway.delivery import MockDelivery
from gateway.events import EventSink, address_fingerprint, signature, sink_from_env
from gateway.holds import FLAGGED_QUEUE, MemoryHoldStore
from gateway.notices import MemoryNoticeStore, NoticeService
from gateway.officer import NoAuth, OfficerApi
from gateway.server import GatewayHandler
from tests.conftest import SpyClient

KEY = b"a shared key for tests only"
REP, DOCTOR, FRIEND = "sam.rivera@fernhill.example", "dr.moss@clinic.example", "pat@home.example"
DINNER = "Would you like to join me for dinner at Harbor Grill on Thursday?"
CLEAN = "Hi Dr. Moss, does Thursday at 2 still work for a short visit?"
RISKY = "Between us it's the safest option out there and clears skin faster than the pill they use."


class Posted:
    def __init__(self, status=200):
        self.status, self.calls = status, []

    def __call__(self, url, body, headers):
        self.calls.append((url, body, headers))
        return self.status if isinstance(self.status, int) else self.status.pop(0)


def email(text, mid="<e1@fernhill.example>", mailer=None):
    m = EmailMessage()
    m["From"], m["To"], m["Subject"], m["Message-ID"] = f"Sam Rivera <{REP}>", f"Dr. Ada Moss <{DOCTOR}>", "Thursday", mid
    if mailer:
        m["X-Mailer"] = mailer
    m.set_content(text)
    return m


@pytest.fixture
def world():
    posted = Posted()
    clock = SimpleNamespace(t=1_800_000_000.0)
    sink = EventSink("https://crm.example/api/gateway/events", KEY, post=posted, start=False, clock=lambda: clock.t)
    holds, audit, notices = MemoryHoldStore(), MemoryAudit(), MemoryNoticeStore()
    svc = NoticeService(notices, MockDelivery(), pack=load_pack(PACKS / "pharma"))
    gw = GatewayHandler(Checker(client=SpyClient(), pack=load_pack(PACKS / "pharma")), MockDelivery(), holds=holds,
                        audit=audit, notices=svc, events=sink)
    api = OfficerApi(holds, MockDelivery(), notices, NoAuth(), audit=audit, events=sink)
    return SimpleNamespace(sink=sink, posted=posted, clock=clock, gw=gw, api=api, holds=holds)


def send(w, msg, rcpt=(DOCTOR,)):
    env = SimpleNamespace(content=bytes(msg), mail_from=REP, rcpt_tos=list(rcpt))
    return asyncio.run(w.gw.handle_DATA(None, None, env))


def events(w):
    w.sink.drain()
    return [json.loads(body) for _, body, _ in w.posted.calls]


def test_a_sent_email_becomes_one_event_with_fingerprints_and_no_text(world):
    assert send(world, email(CLEAN, mailer="Microsoft Outlook 16.0")).startswith("250 2.0.0 Checked and sent")
    [ev] = events(world)
    assert ev["v"] == 2 and ev["kind"] == "checked" and ev["status"] == "sent" and ev["outcome"] == "send"
    assert ev["sender"] == address_fingerprint(KEY, REP) and ev["recipients"] == [address_fingerprint(KEY, DOCTOR)]
    assert ev["message_id"] == "<e1@fernhill.example>" and ev["check_id"] and ev["mailer"] == "Microsoft Outlook 16.0"
    raw = json.dumps(ev)
    assert REP not in raw and DOCTOR not in raw and "Thursday" not in raw and "Moss" not in raw


def test_the_fingerprint_is_keyed_and_case_blind():
    assert address_fingerprint(KEY, " Dr.Moss@Clinic.example ") == address_fingerprint(KEY, "dr.moss@clinic.example")
    assert address_fingerprint(KEY, DOCTOR) != address_fingerprint(b"another key", DOCTOR)
    assert address_fingerprint(KEY, DOCTOR) != hashlib.sha256(DOCTOR.encode()).hexdigest()
    assert address_fingerprint(KEY, "") is None


def test_each_request_is_signed_over_its_time_and_body(world):
    send(world, email(CLEAN))
    world.sink.drain()
    _, body, headers = world.posted.calls[0]
    t, v1 = (p.split("=", 1)[1] for p in headers["X-Gateway-Signature"].split(","))
    assert v1 == signature(KEY, int(t), body)
    assert v1 != hmac.new(KEY, f"{t}.".encode() + body, hashlib.sha256).hexdigest()   # a derived key, not the shared one


def test_a_returned_email_carries_the_notice_reasons(world):
    assert "returned" in send(world, email(RISKY))
    [ev] = events(world)
    assert ev["status"] == "returned" and ev["outcome"] == "return" and ev["returned_by"] == "check"
    assert ev["reasons"] and all({"flagged", "why"} <= set(r) for r in ev["reasons"])


def test_an_offer_of_value_is_sent_with_its_flag_and_the_reviewers_question_follows(world):
    send(world, email(DINNER, mid="<dinner@fernhill.example>"))
    [ev] = events(world)
    assert ev["status"] == "sent" and ev["flags"][0]["question"] == "offers_value" and ev["hold_id"]
    [item] = [h for h in world.holds.recent(10) if h.queue == FLAGGED_QUEUE]
    body = json.dumps({"follow_up": "Who else is coming?"}).encode()
    assert world.api.handle("POST", f"/api/flagged/{item.id}/review", None, body)[0] == 200
    later = events(world)[-1]
    assert later["kind"] == "reviewed" and later["follow_up"]["question"] == "Who else is coming?"
    assert later["message_id"] == "<dinner@fernhill.example>" and later["recipients"] == ev["recipients"]


def test_a_hold_and_its_release_are_two_events(world):
    held = world.holds.put("hold_compliance", REP, [DOCTOR], bytes(email(CLEAN, mid="<h1@fernhill.example>")),
                           {"check_id": "c1", "message_id": "<h1@fernhill.example>", "route": "hold_compliance"})
    assert world.api.handle("POST", f"/api/holds/{held.id}/release", None, b"{}")[0] == 200
    [ev] = events(world)
    assert ev["kind"] == "decided" and ev["status"] == "released" and ev["hold_id"] == held.id


def test_private_mail_is_sent_as_an_event_too_but_only_as_fingerprints(world):
    send(world, email("See you at the game on Saturday.", mid="<p1@fernhill.example>"), rcpt=(FRIEND,))
    [ev] = events(world)
    assert ev["recipients"] == [address_fingerprint(KEY, FRIEND)] and FRIEND not in json.dumps(ev)


def test_a_crm_that_is_down_never_changes_what_happens_to_the_email(world):
    world.posted.status = 503
    assert send(world, email(CLEAN)).startswith("250 2.0.0 Checked and sent")
    assert events(world) and len(world.sink.queue) == 1 and world.sink.queue[0]["tries"] == 1
    world.clock.t += 10
    world.posted.status = 200
    world.sink.drain()
    assert len(world.sink.queue) == 0 and world.sink.sent == 1


def test_a_broken_sink_never_fails_the_email(world):
    class Broken(EventSink):
        def build(self, *a, **k):
            raise RuntimeError("bug")
    world.gw.events = Broken("https://crm.example/e", KEY, start=False)
    assert send(world, email(CLEAN)).startswith("250 2.0.0 Checked and sent")


def test_a_refused_event_is_dropped_and_an_old_one_is_given_up(world):
    world.posted.status = [400]
    send(world, email(CLEAN))
    world.sink.drain()
    assert len(world.sink.queue) == 0 and world.sink.sent == 0
    world.posted.status = 500
    send(world, email(CLEAN, mid="<e2@fernhill.example>"))
    world.sink.drain()
    world.clock.t += 25 * 3600
    world.sink.drain()
    assert len(world.sink.queue) == 0 and world.sink.dropped == 1


def test_a_full_queue_drops_the_oldest():
    sink = EventSink("https://crm.example/e", KEY, post=Posted(), start=False, queue_max=2)
    for i in range(3):
        sink.emit({"event_id": str(i)})
    assert [x["event"]["event_id"] for x in sink.queue] == ["1", "2"] and sink.dropped == 1


def test_settings(monkeypatch):
    monkeypatch.delenv("EVENTS_URL", raising=False)
    assert sink_from_env() is None
    monkeypatch.setenv("EVENTS_URL", "http://crm.example/e")
    with pytest.raises(SystemExit):
        sink_from_env()
    monkeypatch.setenv("EVENTS_URL", "https://crm.example/e")
    monkeypatch.delenv("EVENTS_KEY", raising=False)
    monkeypatch.delenv("EVENTS_KEY_SECRET_URI", raising=False)
    with pytest.raises(SystemExit):
        sink_from_env()
    monkeypatch.setenv("EVENTS_KEY", "k")
    assert isinstance(sink_from_env(), EventSink)
