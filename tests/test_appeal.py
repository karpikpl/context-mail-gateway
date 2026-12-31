"""A rep appeals a returned email: returned -> pending (queue appeal), then a reviewer releases it
as written or confirms the return. Every transition is in the audit record."""
import asyncio
import json
from email import message_from_bytes, policy
from types import SimpleNamespace

import pytest

from checker.check import Checker, load_pack
from checker.model import MockDecisionClient
from gateway.audit import MemoryAudit
from gateway.holds import AlreadyDecided, MemoryHoldStore, NotAppealable
from gateway.notices import MemoryNoticeStore, NoticeService
from gateway.officer import EntraTokens, OfficerApi
from gateway.server import GatewayHandler

from tests.test_notices import FakeSender
from tests.test_officer import AUD, KEY, RAW, RECORD, TENANT, FlakyDelivery, token

REP, DOCTOR = "sam.rivera@fernhill.example", "dr.moss@clinic.example"
MID = "<r1@fernhill.example>"
RETURNED = (b"From: Sam Rivera <" + REP.encode() + b">\r\nTo: Dr. Ada Moss <" + DOCTOR.encode() + b">\r\n"
            b"Subject: Product A\r\nMessage-ID: " + MID.encode() + b"\r\n\r\n"
            b"Hi Dr. Moss, between us it's the safest option out there and clears skin faster than "
            b"the pill they use.\r\n")


def rep_token(upn=REP, roles=("Holds.Appeal",), **claims):
    return token(preferred_username=upn, roles=list(roles), oid="rep-oid", name="Sam Rivera", **claims)


@pytest.fixture
def world():
    holds, notices, audit = MemoryHoldStore(), MemoryNoticeStore(), MemoryAudit()
    svc = NoticeService(notices, FakeSender(), load_pack("pharma"))
    svc.check_permission()
    delivery = FlakyDelivery(fail=False)
    gw = GatewayHandler(Checker(client=MockDecisionClient()), delivery, holds=holds, notices=svc, audit=audit)
    env = SimpleNamespace(content=RETURNED, mail_from=REP, rcpt_tos=[DOCTOR])
    reply = asyncio.run(gw.handle_DATA(None, None, env))
    assert reply.startswith("250 ") and "returned to the sender" in reply
    api = OfficerApi(holds, delivery, notices, EntraTokens(TENANT, [AUD], key_for=lambda t: KEY.public_key()), audit)
    return SimpleNamespace(holds=holds, notices=notices, audit=audit, delivery=delivery, api=api)


def call(api, method, path, auth=None, body=None):
    return api.handle(method, path, auth, json.dumps(body).encode() if body is not None else b"")


DEFAULT = object()


def appeal(w, auth=DEFAULT, mid=MID, question="The study is in the approved label; please look again.", **extra):
    return call(w.api, "POST", "/api/appeals", rep_token() if auth is DEFAULT else auth, {"message_id": mid, "question": question, **extra})


def without_audit_header(raw: bytes) -> tuple:
    m = message_from_bytes(raw, policy=policy.compat32)
    return [(k, v) for k, v in m.items() if k != "X-Gateway-Check"], m.get_payload()


def events(w):
    return [r["event"] for r in w.audit.items.values()]


def test_a_returned_email_is_kept_decided_and_out_of_the_lists(world):
    [h] = world.holds.recent()
    assert h.decision == "returned" and h.decided_by == "gateway" and h.record["returned_by"] == "check"
    assert h.record["message_id"] == MID and world.holds.pending() == []
    assert message_from_bytes(h.content)["X-Gateway-Check"].startswith("returned;") and b"safest option" in h.content
    assert call(world.api, "GET", "/api/holds?status=all", token())[1]["holds"] == []
    assert world.delivery.sent == []


def test_the_rep_appeals_once_and_the_reviewer_sees_the_question_and_the_reasons(world):
    status, body = appeal(world)
    assert status == 201 and body["status"] == "pending" and body["route"] == "appeal"
    assert body["audit"] == {"written": True} and "question" not in body and "reasons" not in body
    [h] = world.holds.pending("appeal")
    view = call(world.api, "GET", f"/api/holds/{h.id}", token())[1]
    assert view["status"] == "pending" and view["route"] == "appeal" and view["decision"] is None
    assert view["appeal"]["question"].startswith("The study is in the approved label")
    assert view["appeal"]["by"]["upn"] == REP and view["appeal"]["returned"]["by_check"] is True
    assert view["reasons"] and view["redacted_text"]
    assert [x["id"] for x in call(world.api, "GET", "/api/holds?status=all", token())[1]["holds"]] == [h.id]
    again = appeal(world, question="And again?")
    assert again[0] == 409 and again[1]["error"] == "already_appealed"
    assert events(world).count("appealed") == 1
    rec = next(r for r in world.audit.items.values() if r["event"] == "appealed")
    assert rec["decided_by"]["type"] == "rep" and rec["route"] == "appeal" and "question" not in json.dumps(rec)


def test_only_the_sender_may_appeal_and_only_with_the_appeal_role(world):
    assert appeal(world, rep_token(upn="other.rep@fernhill.example"))[0] == 404
    assert appeal(world, mid="<unknown@fernhill.example>")[0] == 404
    assert appeal(world, token())[0] == 403                        # a reviewer's token: no Holds.Appeal
    assert appeal(world, rep_token(roles=()))[0] == 403
    assert appeal(world, None)[0] == 401
    assert appeal(world, question=" ")[0] == 400
    assert world.holds.pending() == []
    # A rep's token can't use the reviewer endpoints.
    [h] = world.holds.recent()
    assert call(world.api, "POST", f"/api/holds/{h.id}/release", rep_token())[0] == 403


def test_the_address_in_the_from_header_counts_and_case_does_not_matter(world):
    assert appeal(world, rep_token(upn="sam.rivera@other.example", email=REP.upper()))[0] == 201


def test_release_relays_the_original_as_returned(world):
    appeal(world)
    [h] = world.holds.pending("appeal")
    status, body = call(world.api, "POST", f"/api/holds/{h.id}/release", token(), {"note": "In the label"})
    assert status == 200 and body["status"] == "released" and body["appeal"]["outcome"] == "released"
    [(frm, rcpt, content)] = world.delivery.sent
    assert frm == REP and rcpt == [DOCTOR]
    assert f"X-Gateway-Check: released; id={h.id}".encode() in content
    assert without_audit_header(content) == without_audit_header(h.content)
    assert events(world)[-2:] == ["appealed", "released"]
    assert call(world.api, "POST", f"/api/holds/{h.id}/confirm-return", token(), {"reason": "x"})[0] == 409


def test_confirm_return_answers_the_rep_and_closes_the_appeal(world):
    appeal(world)
    [h] = world.holds.pending("appeal")
    before = len(world.notices.items)
    status, body = call(world.api, "POST", f"/api/holds/{h.id}/confirm-return", token(),
                        {"reason": "The comparison isn't in the label; use the approved claim."})
    assert status == 200 and body["status"] == "returned" and body["appeal"]["outcome"] == "return_confirmed"
    assert body["decision"]["action"] == "confirm_return"
    assert world.delivery.sent == [] and world.holds.pending() == []
    [n] = list(world.notices.items.values())[before:]
    assert n.kind == "returned" and n.record["reviewer_note"].startswith("The comparison")
    assert events(world)[-2:] == ["appealed", "return_confirmed"]
    assert appeal(world)[1]["error"] == "already_appealed"
    assert call(world.api, "POST", f"/api/holds/{h.id}/confirm-return", token(), {})[0] == 400


def test_confirm_return_needs_an_appeal():
    store = MemoryHoldStore()
    api = OfficerApi(store, FlakyDelivery(fail=False), MemoryNoticeStore(),
                     EntraTokens(TENANT, [AUD], key_for=lambda t: KEY.public_key()))
    h = store.put("hold_compliance", "rep@example.com", ["dr@example.org"], RAW, dict(RECORD))
    status, body = call(api, "POST", f"/api/holds/{h.id}/confirm-return", token(), {"reason": "No"})
    assert status == 409 and body["error"] == "not_appealed" and store.pending() == [store.get(h.id)]


def test_a_held_email_cannot_be_appealed_and_a_reviewer_return_can():
    store, notices = MemoryHoldStore(), MemoryNoticeStore()
    api = OfficerApi(store, FlakyDelivery(fail=False), notices,
                     EntraTokens(TENANT, [AUD], key_for=lambda t: KEY.public_key()))
    h = store.put("hold_compliance", "rep@example.com", ["dr@example.org"], RAW, dict(RECORD))
    body = {"message_id": "<m1@example.com>", "question": "Why?"}
    status, out = call(api, "POST", "/api/appeals", rep_token(upn="rep@example.com"), body)
    assert status == 409 and out["error"] == "not_returned"
    call(api, "POST", f"/api/holds/{h.id}/return", token(), {"reason": "Please remove the lunch"})
    status, out = call(api, "POST", "/api/appeals", rep_token(upn="rep@example.com"), body)
    assert status == 201
    view = call(api, "GET", f"/api/holds/{h.id}", token())[1]
    assert view["appeal"]["returned"]["by_check"] is False
    assert view["appeal"]["returned"]["reason"] == "Please remove the lunch"
    assert view["appeal"]["returned"]["by"]["upn"] == "officer@example.com"


def test_an_app_names_the_rep_and_it_is_kept_as_not_authenticated(world):
    app = token(scp=None, roles=["Holds.Appeal"], azp="crm-app", oid="app-oid")
    assert appeal(world, app)[0] == 400                               # no rep named
    assert appeal(world, app, rep="someone.else@fernhill.example")[0] == 404
    status, _ = appeal(world, app, rep=REP)
    assert status == 201
    [h] = world.holds.pending("appeal")
    assert h.record["appeal"]["by"]["asserted_rep"] == {"value": REP, "authenticated": False}
    rec = next(r for r in world.audit.items.values() if r["event"] == "appealed")
    assert rec["decided_by"]["asserted_rep"] == REP


def test_two_appeals_at_once_make_one():
    store = MemoryHoldStore()
    h = store.put("return", "rep@example.com", ["dr@example.org"], RAW, {"message_id": "<m@x>"}, "returned", "gateway")
    store.appeal(h.id, {"upn": "rep@example.com"}, "first")
    with pytest.raises(NotAppealable):
        store.appeal(h.id, {"upn": "rep@example.com"}, "second")
    store.release(h.id, "officer", FlakyDelivery(fail=False))
    with pytest.raises(AlreadyDecided):
        store.release(h.id, "officer", FlakyDelivery(fail=False))


def test_a_failed_hold_write_still_returns_the_email():
    class Broken(MemoryHoldStore):
        def put(self, *a, **k):
            raise RuntimeError("storage down")
    svc = NoticeService(MemoryNoticeStore(), FakeSender(), load_pack("pharma"))
    svc.check_permission()
    gw = GatewayHandler(Checker(client=MockDecisionClient()), FlakyDelivery(fail=False), holds=Broken(), notices=svc)
    reply = asyncio.run(gw.handle_DATA(None, None, SimpleNamespace(content=RETURNED, mail_from=REP, rcpt_tos=[DOCTOR])))
    assert reply.startswith("250 ") and len(svc.store.items) == 1
