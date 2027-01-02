"""Events to a CRM (gateway/events.py): one per checked email and one per later decision, written to a
Storage queue, with the addresses as Key Vault fingerprints and no text from the email; never a reason
to fail an email."""
import asyncio
import base64
import hashlib
import hmac
import json
from email.message import EmailMessage
from types import SimpleNamespace

import pytest

from checker.check import PACKS, Checker, load_pack
from gateway.audit import MemoryAudit
from gateway.delivery import MockDelivery
from gateway.events import EventSink, KeyVaultFingerprint, StorageQueue, sink_from_env
from gateway.holds import FLAGGED_QUEUE, MemoryHoldStore
from gateway.notices import MemoryNoticeStore, NoticeService
from gateway.officer import NoAuth, OfficerApi
from gateway.server import GatewayHandler
from tests.conftest import SpyClient

VAULT_KEY = b"stands in for the oct-HSM key, which never leaves the vault"
KEY_ID = "https://kv.vault.example/keys/address-fingerprint/1"
REP, DOCTOR, FRIEND = "sam.rivera@fernhill.example", "dr.moss@clinic.example", "pat@home.example"
DINNER = "Would you like to join me for dinner at Harbor Grill on Thursday?"
CLEAN = "Hi Dr. Moss, does Thursday at 2 still work for a short visit?"
RISKY = "Between us it's the safest option out there and clears skin faster than the pill they use."


def hs256(data: bytes) -> bytes:
    return hmac.new(VAULT_KEY, data, hashlib.sha256).digest()


def fp(address: str) -> str:
    return hs256(hashlib.sha256(address.strip().lower().encode()).digest()).hex()


class Vault:
    """Key Vault's sign with HS256: counts the calls; `down` makes it fail."""
    def __init__(self):
        self.calls, self.down = 0, False

    def __call__(self, data):
        assert len(data) == 32   # Key Vault's HS256 takes a 32-byte digest
        self.calls += 1
        if self.down:
            raise ConnectionError("vault unreachable")
        return hs256(data)


class Queue:
    """The Storage queue's Put Message: keeps each message's text; `status` is the answer (or a list)."""
    def __init__(self, status=201):
        self.status, self.calls = status, []

    def __call__(self, url, text, headers):
        self.calls.append((url, text, headers))
        return self.status if isinstance(self.status, int) else self.status.pop(0)


def email(text, mid="<e1@fernhill.example>", mailer=None):
    m = EmailMessage()
    m["From"], m["To"], m["Subject"], m["Message-ID"] = f"Sam Rivera <{REP}>", f"Dr. Ada Moss <{DOCTOR}>", "Thursday", mid
    if mailer:
        m["X-Mailer"] = mailer
    m.set_content(text)
    return m


def make_sink(queue=None, vault=None, clock=None, **kw):
    return EventSink(StorageQueue("https://st.queue.example/cmg-events", put=queue or Queue()),
                     KeyVaultFingerprint(KEY_ID, sign=vault or Vault()), start=False,
                     clock=clock or (lambda: 1_800_000_000.0), **kw)


@pytest.fixture
def world():
    queue, vault = Queue(), Vault()
    clock = SimpleNamespace(t=1_800_000_000.0)
    sink = make_sink(queue, vault, clock=lambda: clock.t)
    holds, audit, notices = MemoryHoldStore(), MemoryAudit(), MemoryNoticeStore()
    svc = NoticeService(notices, MockDelivery(), pack=load_pack(PACKS / "pharma"))
    gw = GatewayHandler(Checker(client=SpyClient(), pack=load_pack(PACKS / "pharma")), MockDelivery(), holds=holds,
                        audit=audit, notices=svc, events=sink)
    api = OfficerApi(holds, MockDelivery(), notices, NoAuth(), audit=audit, events=sink)
    return SimpleNamespace(sink=sink, queue=queue, vault=vault, clock=clock, gw=gw, api=api, holds=holds)


def send(w, msg, rcpt=(DOCTOR,)):
    env = SimpleNamespace(content=bytes(msg), mail_from=REP, rcpt_tos=list(rcpt))
    return asyncio.run(w.gw.handle_DATA(None, None, env))


def events(w):
    w.sink.drain()
    return [json.loads(base64.b64decode(text)) for _, text, _ in w.queue.calls]


def test_a_sent_email_becomes_one_event_with_fingerprints_and_no_text(world):
    assert send(world, email(CLEAN, mailer="Microsoft Outlook 16.0")).startswith("250 2.0.0 Checked and sent")
    [ev] = events(world)
    assert ev["v"] == 3 and ev["kind"] == "checked" and ev["status"] == "sent" and ev["outcome"] == "send"
    assert ev["sender"] == fp(REP) and ev["recipients"] == [fp(DOCTOR)] and "_addresses" not in ev
    assert ev["message_id"] == "<e1@fernhill.example>" and ev["check_id"] and ev["mailer"] == "Microsoft Outlook 16.0"
    raw = json.dumps(ev)
    assert REP not in raw and DOCTOR not in raw and "Thursday" not in raw and "Moss" not in raw


def test_the_fingerprint_is_key_vaults_hs256_of_the_trimmed_lower_cased_address_and_is_cached():
    vault, t = Vault(), SimpleNamespace(now=0.0)
    f = KeyVaultFingerprint(KEY_ID, ttl=900, sign=vault, clock=lambda: t.now)
    assert f(" Dr.Moss@Clinic.example ") == f("<dr.moss@clinic.example>") == fp(DOCTOR)
    assert vault.calls == 1
    assert f(DOCTOR) != hashlib.sha256(DOCTOR.encode()).hexdigest() and f("") is None
    t.now = 901
    f(DOCTOR)
    assert vault.calls == 2


def test_each_event_is_one_queue_message_that_never_expires(world):
    send(world, email(CLEAN))
    [ev] = events(world)
    url, text, _ = world.queue.calls[0]
    assert url == "https://st.queue.example/cmg-events/messages?messagettl=-1"
    assert json.loads(base64.b64decode(text))["event_id"] == ev["event_id"]


def test_fingerprints_are_computed_by_the_worker_not_on_the_mail_path(world):
    assert send(world, email(CLEAN)).startswith("250 2.0.0 Checked and sent")
    assert world.vault.calls == 0 and len(world.sink.queue) == 1
    events(world)
    assert world.vault.calls == 2


def test_a_vault_that_is_down_never_changes_the_email_and_the_event_waits(world):
    world.vault.down = True
    assert send(world, email(CLEAN)).startswith("250 2.0.0 Checked and sent")
    assert events(world) == [] and len(world.sink.queue) == 1 and world.sink.queue[0]["tries"] == 1
    world.vault.down = False
    world.clock.t += 10
    assert len(events(world)) == 1 and len(world.sink.queue) == 0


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
    assert ev["recipients"] == [fp(FRIEND)] and FRIEND not in json.dumps(ev)


def test_a_queue_that_is_down_never_changes_what_happens_to_the_email(world):
    world.queue.status = 503
    assert send(world, email(CLEAN)).startswith("250 2.0.0 Checked and sent")
    assert events(world) and len(world.sink.queue) == 1 and world.sink.queue[0]["tries"] == 1
    world.clock.t += 10
    world.queue.status = 201
    world.sink.drain()
    assert len(world.sink.queue) == 0 and world.sink.sent == 1


def test_a_broken_sink_never_fails_the_email(world):
    class Broken(EventSink):
        def build(self, *a, **k):
            raise RuntimeError("bug")
    world.gw.events = Broken(StorageQueue("https://st.queue.example/q", put=Queue()), KeyVaultFingerprint(KEY_ID, sign=Vault()),
                             start=False)
    assert send(world, email(CLEAN)).startswith("250 2.0.0 Checked and sent")


def test_a_refused_event_is_dropped_and_an_old_one_is_given_up(world):
    world.queue.status = [400]
    send(world, email(CLEAN))
    world.sink.drain()
    assert len(world.sink.queue) == 0 and world.sink.sent == 0
    world.queue.status = 500
    send(world, email(CLEAN, mid="<e2@fernhill.example>"))
    world.sink.drain()
    world.clock.t += 25 * 3600
    world.sink.drain()
    assert len(world.sink.queue) == 0 and world.sink.dropped == 2   # the refused one and the old one


def test_a_full_queue_drops_the_oldest():
    sink = make_sink(queue_max=2)
    for i in range(3):
        sink.emit({"event_id": str(i)})
    assert [x["event"]["event_id"] for x in sink.queue] == ["1", "2"] and sink.dropped == 1


def test_settings(monkeypatch):
    monkeypatch.delenv("EVENTS_QUEUE_URL", raising=False)
    assert sink_from_env() is None
    monkeypatch.setenv("EVENTS_QUEUE_URL", "http://st.queue.example/cmg-events")
    with pytest.raises(SystemExit):
        sink_from_env()
    monkeypatch.setenv("EVENTS_QUEUE_URL", "https://st.queue.example/cmg-events")
    monkeypatch.delenv("EVENTS_FINGERPRINT_KEY", raising=False)
    with pytest.raises(SystemExit):
        sink_from_env()
    monkeypatch.setenv("EVENTS_FINGERPRINT_KEY", KEY_ID)
    assert isinstance(sink_from_env(), EventSink)
