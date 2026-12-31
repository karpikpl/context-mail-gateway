"""A rep reads the results of their own emails (GET /api/mine): what their notice says, nothing about
anyone else's email."""
import asyncio
from types import SimpleNamespace

from checker.check import Checker, load_pack
from checker.model import MockDecisionClient
from gateway.audit import MemoryAudit
from gateway.holds import MemoryHoldStore
from gateway.notices import MemoryNoticeStore, NoticeService, render
from gateway.officer import MAX_MINE, EntraTokens, OfficerApi
from gateway.server import GatewayHandler

from tests.test_appeal import DOCTOR, MID, REP, appeal, call, rep_token
from tests.test_appeal import world as world  # noqa: F401 (the fixture)
from tests.test_notices import FakeSender
from tests.test_officer import AUD, KEY, RAW, RECORD, TENANT, FlakyDelivery, token

CLEAN_MID = "<c1@fernhill.example>"
CLEAN = (b"From: Sam Rivera <" + REP.encode() + b">\r\nTo: Dr. Ada Moss <" + DOCTOR.encode() + b">\r\n"
         b"Subject: Thursday\r\nMessage-ID: " + CLEAN_MID.encode() + b"\r\n\r\n"
         b"Hi Dr. Moss, does Thursday at 2 still work for a short visit?\r\n")


def mine(api, *mids, auth=None, rep=None):
    q = "&".join(f"message_id={m}" for m in mids) + (f"&rep={rep}" if rep else "")
    return call(api, "GET", f"/api/mine?{q}", auth if auth is not None else rep_token())


def test_the_rep_reads_their_returned_email_with_the_notice_reasons(world):
    status, body = mine(world.api, MID)
    assert status == 200
    [e] = body["emails"]
    assert e["status"] == "returned" and e["returned_by"] == "check" and e["message_id"] == MID
    assert e["reasons"] and all(set(r) == {"flagged", "why", "fix"} for r in e["reasons"])
    assert e["id"] and e["decided_at"] and e["appeal"] is None and e["reviewer_note"] is None
    assert "redacted_text" not in e and "recipients" not in e and "sender" not in e


def test_nobody_else_learns_about_the_email(world):
    assert mine(world.api, MID, auth=rep_token(upn="other.rep@fernhill.example"))[1] == {"emails": []}
    assert mine(world.api, "<unknown@fernhill.example>")[1] == {"emails": []}
    assert mine(world.api, MID, auth=token())[0] == 403          # a reviewer's token: no Holds.Appeal
    assert mine(world.api, MID, auth=rep_token(roles=()))[0] == 403
    assert call(world.api, "GET", f"/api/mine?message_id={MID}", None)[0] == 401
    assert call(world.api, "POST", "/api/mine", rep_token(), {})[0] == 405
    assert mine(world.api)[0] == 400
    assert mine(world.api, *[f"<m{i}@x>" for i in range(MAX_MINE + 1)])[0] == 400


def test_an_app_names_the_rep(world):
    app = token(scp=None, roles=["Holds.Appeal"], azp="crm-app", oid="app-oid")
    assert mine(world.api, MID, auth=app)[0] == 400
    assert mine(world.api, MID, auth=app, rep="someone.else@fernhill.example")[1] == {"emails": []}
    assert mine(world.api, MID, auth=app, rep=REP)[1]["emails"][0]["status"] == "returned"


def test_an_appeal_then_a_confirmed_return_reads_as_such_and_the_notice_says_the_rep_asked(world):
    appeal(world)
    assert mine(world.api, MID)[1]["emails"][0]["status"] == "appealed"
    [h] = world.holds.pending("appeal")
    before = len(world.notices.items)
    call(world.api, "POST", f"/api/holds/{h.id}/confirm-return", token(), {"reason": "The comparison isn't in the label"})
    [e] = mine(world.api, MID)[1]["emails"]
    assert e["status"] == "return_confirmed" and e["reviewer_note"] == "The comparison isn't in the label"
    assert e["appeal"]["outcome"] == "return_confirmed" and e["returned_by"] == "reviewer" and e["reasons"]
    [n] = list(world.notices.items.values())[before:]
    _, html_body, text = render(n, load_pack("pharma"))
    assert text.startswith("You asked for a review. The compliance officer confirmed the return: "
                           "The comparison isn't in the label.")
    assert "Reviewer's note" not in text and "You asked for a review." in html_body


def test_a_released_appeal_reads_released(world):
    appeal(world)
    [h] = world.holds.pending("appeal")
    call(world.api, "POST", f"/api/holds/{h.id}/release", token(), {})
    [e] = mine(world.api, MID)[1]["emails"]
    assert e["status"] == "released" and e["appeal"]["outcome"] == "released"


def test_a_held_email_reads_held_without_a_fix():
    store = MemoryHoldStore()
    api = OfficerApi(store, FlakyDelivery(fail=False), MemoryNoticeStore(),
                     EntraTokens(TENANT, [AUD], key_for=lambda t: KEY.public_key()))
    store.put("hold_compliance", "rep@example.com", ["dr@example.org"], RAW, dict(RECORD))
    [e] = mine(api, "<m1@example.com>", auth=rep_token(upn="rep@example.com"))[1]["emails"]
    assert e["status"] == "held" and e["queue"] == "hold_compliance" and e["decided_at"] is None
    assert e["reasons"] and all("fix" not in r for r in e["reasons"])


def test_a_sent_email_reads_sent_from_the_audit_record_for_its_sender_only():
    holds, audit = MemoryHoldStore(), MemoryAudit()
    svc = NoticeService(MemoryNoticeStore(), FakeSender(), load_pack("pharma"))
    svc.check_permission()
    delivery = FlakyDelivery(fail=False)
    gw = GatewayHandler(Checker(client=MockDecisionClient()), delivery, holds=holds, notices=svc, audit=audit)
    reply = asyncio.run(gw.handle_DATA(None, None, SimpleNamespace(content=CLEAN, mail_from=REP, rcpt_tos=[DOCTOR])))
    assert reply.startswith("250 ") and "Checked and sent" in reply
    [rec] = audit.items.values()
    assert rec["sender_sha256"] and REP not in str(rec)
    api = OfficerApi(holds, delivery, svc.store, EntraTokens(TENANT, [AUD], key_for=lambda t: KEY.public_key()), audit)
    [e] = mine(api, CLEAN_MID, auth=rep_token(upn=REP.upper()))[1]["emails"]
    assert e["status"] == "sent" and e["id"] is None and e["reasons"] == []
    assert mine(api, CLEAN_MID, auth=rep_token(upn="other.rep@fernhill.example"))[1] == {"emails": []}
