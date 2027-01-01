"""A sent email with a flag (an offer of value in the pharma pack): sent, kept for its queue, listed by
the officer API (GET /api/flagged), reviewed once with an optional follow-up the rep reads in /api/mine."""
import json
import smtplib
import socket
import time
from email.message import EmailMessage

import jwt
import pytest
from aiosmtpd.controller import Controller
from cryptography.hazmat.primitives.asymmetric import rsa

from checker.check import PACKS, Checker, load_pack
from gateway.audit import MemoryAudit, message_hash
from gateway.delivery import MockDelivery
from gateway.holds import FLAGGED_QUEUE, MemoryHoldStore
from gateway.notices import MemoryNoticeStore
from gateway.officer import EntraTokens, NoAuth, OfficerApi
from gateway.server import GatewayHandler
from tests.conftest import SpyClient

TENANT = "11111111-2222-3333-4444-555555555555"
AUD = "api://officer-test"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def world():
    store, audit = MemoryHoldStore(), MemoryAudit()
    h = GatewayHandler(Checker(client=SpyClient(), pack=load_pack(PACKS / "pharma")), MockDelivery(),
                       holds=store, audit=audit)
    c = Controller(h, hostname="127.0.0.1", port=_port())
    c.start()
    yield h, c.port, store, audit
    c.stop()


def _send(port, body, mid="<dinner@rep.example>"):
    m = EmailMessage()
    m["From"], m["To"], m["Subject"], m["Message-ID"] = "rep@rep.example", "dr@clinic.example", "Thursday", mid
    m.set_content(body)
    with smtplib.SMTP("127.0.0.1", port) as s:
        s.sendmail("rep@rep.example", ["dr@clinic.example"], m.as_bytes())


DINNER = "Would you like to join me for dinner at Harbor Grill on Thursday?"


def test_an_offer_of_value_is_sent_kept_for_compliance_and_its_audit_record_has_the_flag(world):
    h, port, store, audit = world
    _send(port, DINNER)
    assert len(h.delivery.sent) == 1
    kept = [x for x in store.recent(10) if x.queue == FLAGGED_QUEUE]
    assert len(kept) == 1 and kept[0].decision == "sent" and store.pending() == []
    rec = audit.find(message_hash("<dinner@rep.example>"))[0]
    assert rec["outcome"] == "send" and rec["flags"][0]["question"] == "offers_value"


def test_an_email_without_a_flag_is_not_kept(world):
    h, port, store, _ = world
    _send(port, "Thursday at 3 works for me.", mid="<plain@rep.example>")
    assert len(h.delivery.sent) == 1 and store.recent(10) == []


def test_the_officer_lists_reviews_once_and_the_rep_reads_the_follow_up(world):
    h, port, store, audit = world
    _send(port, DINNER)
    api = OfficerApi(store, MockDelivery(), MemoryNoticeStore(), NoAuth(), audit=audit)
    s, out = api.handle("GET", "/api/flagged", None, b"")
    assert s == 200 and len(out["flagged"]) == 1
    f = out["flagged"][0]
    assert f["status"] == "open" and f["flags"][0]["question"] == "offers_value" and f["flags"][0]["queue"] == "hold_compliance"
    assert f["sender"] == "rep@rep.example" and f["recipients"]["to"][0]["address"] == "dr@clinic.example"
    assert f["sent_at"] and f["record_url"] == f"/api/audit/{message_hash('<dinner@rep.example>')}"
    s, one = api.handle("GET", f"/api/flagged/{f['id']}", None, b"")
    assert s == 200 and "Harbor" in (one["redacted_text"] or "")
    # Not a hold: the held list and its "all" view leave it out.
    assert api.handle("GET", "/api/holds?status=all", None, b"")[1]["holds"] == []

    body = json.dumps({"note": "Dinner at a restaurant", "follow_up": "Who else is coming, and is there a presentation?"})
    s, done = api.handle("POST", f"/api/flagged/{f['id']}/review", None, body.encode())
    assert s == 200 and done["status"] == "reviewed" and done["review"]["follow_up"].startswith("Who else")
    assert done["audit"] == {"written": True}
    ev = [r for r in audit.find(message_hash("<dinner@rep.example>")) if r["event"] == "flag_reviewed"]
    assert ev and ev[0]["follow_up"] is True and ev[0]["flags"][0]["question"] == "offers_value"
    assert "Who else" not in json.dumps(ev)   # no text in the audit record
    assert api.handle("POST", f"/api/flagged/{f['id']}/review", None, b"{}")[0] == 409
    assert api.handle("GET", "/api/flagged", None, b"")[1]["flagged"] == []
    assert len(api.handle("GET", "/api/flagged?status=reviewed", None, b"")[1]["flagged"]) == 1

    s, mine = api.handle("GET", "/api/mine?message_id=%3Cdinner%40rep.example%3E&rep=rep%40rep.example", None, b"")
    e = mine["emails"][0]
    assert e["status"] == "sent" and e["reasons"] == [] and e["follow_up"]["question"].startswith("Who else")


def test_a_hold_id_is_not_a_flagged_email_and_bad_input_is_refused(world):
    _, _, store, audit = world
    held = store.put("hold_compliance", "rep@rep.example", ["dr@clinic.example"], b"Subject: x\r\n\r\nx", {"check_id": "c"})
    api = OfficerApi(store, MockDelivery(), MemoryNoticeStore(), NoAuth(), audit=audit)
    assert api.handle("GET", f"/api/flagged/{held.id}", None, b"")[0] == 404
    assert api.handle("POST", f"/api/flagged/{held.id}/review", None, b"{}")[0] == 404
    assert api.handle("GET", "/api/flagged?status=pending", None, b"")[0] == 400


def _token(roles):
    claims = {"iss": f"https://login.microsoftonline.com/{TENANT}/v2.0", "aud": AUD, "tid": TENANT, "oid": "u1",
              "exp": int(time.time()) + 600, "roles": roles, "scp": "Holds.Access",
              "preferred_username": "rep@rep.example", "azp": "crm-app"}
    return "Bearer " + jwt.encode(claims, KEY, algorithm="RS256")


def test_only_the_compliance_role_lists_flagged_email():
    auth = EntraTokens(TENANT, [AUD], key_for=lambda t: KEY.public_key())
    api = OfficerApi(MemoryHoldStore(), MockDelivery(), MemoryNoticeStore(), auth)
    assert api.handle("GET", "/api/flagged", _token(["Holds.Appeal", "Drafts.Register"]), b"")[0] == 403
    assert api.handle("GET", "/api/flagged", _token(["Holds.Review"]), b"")[0] == 200
