"""Draft registration: the whole check before send (POST /api/drafts), then on transport a registered
email unchanged is sent with no model call, an added or changed sentence is judged alone with the rest as context,
and anything else is checked whole. Never a send on a registration alone."""
import asyncio
import base64
import json
import time
from email.message import EmailMessage
from types import SimpleNamespace

import pytest

from checker.approved import Withdrawn, load_blocks
from checker.check import PACKS, Checker, load_pack
from checker.fingerprint import REF, fingerprint, strip_ref
from checker.model import ModelUnavailable
from gateway.audit import MemoryAudit
from gateway.drafts import DraftStoreError, FileDrafts, MemoryDrafts, drafts_from_env
from gateway.holds import MemoryHoldStore
from gateway.officer import EntraTokens, NoAuth, OfficerApi
from gateway.server import GatewayHandler

from tests.conftest import SpyClient
from tests.test_officer import AUD, KEY, TENANT, FlakyDelivery, token

REP, DOCTOR = "sam.rivera@fernhill.example", "dr.moss@clinic.example"
CLEAN = ("Hi Dr. Moss, does Thursday at 2 still work for a short visit?",
         "I can bring the leaflets you asked for.")
RISKY = "Between us it's the safest option out there and clears skin faster than the pill they use."


def rep_token(upn=REP, roles=("Drafts.Register",), **claims):
    return token(preferred_username=upn, roles=list(roles), oid="rep-oid", name="Sam Rivera", **claims)


def draft(sentences=CLEAN, ref=None, sender=REP, to=DOCTOR, subject="Thursday", cte=None, mid="<d1@fernhill.example>"):
    """A CRM-style email: HTML with a footer, and the same words as plain text."""
    body = " ".join(sentences)
    footer = f"Fernhill Pharma, 1 Example Way.{f' Ref {ref}' if ref else ''}"
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"], msg["Message-ID"] = f"Sam Rivera <{sender}>", f"Dr. Ada Moss <{to}>", subject, mid
    msg.set_content(f"{body}\n\n{footer}\n", cte=cte)
    msg.add_alternative(f"<html><body><p>{body}</p><p style='font-size:11px'>{footer}</p></body></html>",
                        subtype="html", cte=cte)
    return msg


@pytest.fixture
def world():
    spy = SpyClient()
    checker = Checker(client=spy, pack=load_pack(PACKS / "pharma"))
    holds, audit, drafts, delivery = MemoryHoldStore(), MemoryAudit(), MemoryDrafts(), FlakyDelivery(fail=False)
    api = OfficerApi(holds, delivery, None, EntraTokens(TENANT, [AUD], key_for=lambda t: KEY.public_key()), audit,
                     checker=checker, drafts=drafts)
    gw = GatewayHandler(checker, delivery, holds=holds, audit=audit, drafts=drafts)
    return SimpleNamespace(spy=spy, checker=checker, holds=holds, audit=audit, drafts=drafts, delivery=delivery, api=api, gw=gw)


def register(w, msg, auth=None, draft_id="DR-1"):
    body = {"draft_id": draft_id, "mime": base64.b64encode(bytes(msg)).decode()}
    return w.api.handle("POST", "/api/drafts", rep_token() if auth is None else auth, json.dumps(body).encode())


def send(w, msg, mail_from=REP, rcpt=(DOCTOR,)):
    env = SimpleNamespace(content=bytes(msg), mail_from=mail_from, rcpt_tos=list(rcpt))
    return asyncio.run(w.gw.handle_DATA(None, None, env))


def last(w):
    return list(w.audit.items.values())[-1]


def registered(w, sentences=CLEAN):
    status, body = register(w, draft(sentences))
    assert status == 201, body
    return body["ref"]


# ---------------------------------------------------------------- registration

def test_a_clean_draft_is_checked_once_and_registered_with_a_footer_reference(world):
    status, body = register(world, draft())
    assert status == 201 and body["outcome"] == "send" and body["findings"] == []
    assert REF.fullmatch(body["footer_line"]) and body["footer_line"] == f"Ref {body['ref']}" and body["expires"]
    assert len(world.spy.calls) == 1
    reg = world.drafts.get(body["ref"])
    assert reg["expires"] - reg["created"] == pytest.approx(14 * 86400)
    assert "Moss" not in json.dumps(reg) and "Thursday" not in json.dumps(reg)   # no text, no addresses
    assert REP not in json.dumps(reg) and DOCTOR not in json.dumps(reg)
    ev = last(world)
    assert ev["event"] == "registered" and ev["registration"]["ref"] == body["ref"] and ev["model"]["called"]


def test_a_risky_draft_is_answered_with_its_findings_and_not_registered(world):
    status, body = register(world, draft((CLEAN[0], RISKY)))
    assert status == 200 and body["outcome"] == "return" and body["ref"] is None and body["footer_line"] is None
    assert body["findings"] and all(set(f) == {"flagged", "why", "fix"} for f in body["findings"])
    assert world.drafts.items == {} and last(world)["event"] == "registered"


def test_only_the_signed_in_sender_registers_their_own_draft(world):
    assert register(world, draft(sender="someone.else@fernhill.example"))[0] == 403
    assert register(world, draft(), auth=rep_token(roles=("Holds.Appeal",)))[0] == 403
    assert register(world, draft(), auth=token(scp=None, roles=["Drafts.Register"], azp="crm", oid="app"))[0] == 403
    assert world.api.handle("POST", "/api/drafts", None, b"{}")[0] == 401
    assert world.api.handle("GET", "/api/drafts", rep_token(), b"")[0] == 405
    assert world.api.handle("POST", "/api/drafts", rep_token(), b'{"draft_id": "x", "mime": "%%%"}')[0] == 400
    assert world.drafts.items == {} and world.spy.calls == []


def test_registration_is_refused_when_off_or_the_model_is_down(world):
    off = OfficerApi(world.holds, world.delivery, None, NoAuth(), world.audit)
    assert off.handle("POST", "/api/drafts", None, json.dumps({"draft_id": "x", "mime": "eA=="}).encode())[0] == 503

    class Down(SpyClient):
        def ask(self, state, pack):
            raise ModelUnavailable("down")
    world.checker.client = Down()
    assert register(world, draft())[0] == 503 and world.drafts.items == {}


def test_a_store_that_fails_answers_503_and_registers_nothing(world):
    class Broken(MemoryDrafts):
        def put(self, reg):
            raise DraftStoreError("down")
    world.api.drafts = Broken()
    status, body = register(world, draft())
    assert status == 503 and body["error"] == "store_unavailable" and body["outcome"] == "send" and body["ref"] is None


# ---------------------------------------------------------------- transport

def test_the_registered_email_unchanged_is_sent_with_no_model_call(world):
    ref = registered(world)
    calls = len(world.spy.calls)
    reply = send(world, draft(ref=ref, cte="quoted-printable", mid="<sent1@fernhill.example>"))
    assert reply.startswith("250 2.0.0 Checked and sent")
    assert len(world.spy.calls) == calls                  # no model call
    ev = last(world)
    assert ev["event"] == "registered_send" and ev["outcome"] == "send" and ev["model"]["called"] is False
    assert ev["registration"]["ref"] == ref and ev["registration"]["match"] == "unchanged"
    assert ev["questions"] and all(q["scores"] for q in ev["questions"])   # the registered scores, on record
    assert len(world.delivery.sent) == 1


def test_a_sentence_added_after_registration_is_judged_alone_with_the_rest_as_context(world):
    ref = registered(world)
    calls = len(world.spy.calls)
    reply = send(world, draft((*CLEAN, RISKY), ref=ref))
    assert "returned" in reply or "550" in reply
    assert len(world.spy.calls) == calls + 1
    state = json.loads(world.spy.calls[-1])
    assert "safest option" in state["rep_own_words"] and "leaflets" not in state["rep_own_words"]
    assert "leaflets" in state["context_checked_text"] and "context_checked_text" in state["how_to_read"]
    ev = last(world)
    assert ev["event"] == "checked" and ev["registration"]["match"] == "added" and ev["outcome"] != "send"
    assert world.delivery.sent == []


def test_a_harmless_added_sentence_is_judged_and_sent(world):
    ref = registered(world)
    calls = len(world.spy.calls)
    assert send(world, draft((*CLEAN, "Thanks again."), ref=ref)).startswith("250 2.0.0 Checked and sent")
    assert len(world.spy.calls) == calls + 1 and json.loads(world.spy.calls[-1])["rep_own_words"] == "Thanks again."
    assert last(world)["event"] == "checked" and last(world)["registration"]["match"] == "added"


def test_a_changed_sentence_is_judged_alone_with_the_rest_as_context(world):
    ref = registered(world)
    calls = len(world.spy.calls)
    send(world, draft((CLEAN[0], RISKY), ref=ref))
    assert len(world.spy.calls) == calls + 1
    state = json.loads(world.spy.calls[-1])
    assert "safest option" in state["rep_own_words"] and "Thursday at 2" not in state["rep_own_words"]
    assert "Thursday at 2" in state["context_checked_text"]
    assert last(world)["registration"]["match"] == "edited" and world.delivery.sent == []


def test_a_new_subject_is_judged_as_a_changed_sentence(world):
    ref = registered(world)
    calls = len(world.spy.calls)
    send(world, draft(ref=ref, subject="Thursday and the study"))
    assert len(world.spy.calls) == calls + 1
    state = json.loads(world.spy.calls[-1])
    assert "Thursday and the study" in state["rep_own_words"] and "leaflets" in state["context_checked_text"]
    assert last(world)["registration"]["match"] == "edited"


@pytest.mark.parametrize("change", ["removed", "reordered", "mostly_rewritten"])
def test_any_other_change_is_judged_whole(world, change):
    ref = registered(world)
    calls = len(world.spy.calls)
    msg = {"removed": draft(CLEAN[:1], ref=ref), "reordered": draft(CLEAN[::-1], ref=ref),
           "mostly_rewritten": draft(("Hi Dr. Moss, does Friday at 3 still work for a short visit?",
                                      "I can bring the new leaflets."), ref=ref)}[change]
    send(world, msg)
    assert len(world.spy.calls) == calls + 1
    state = json.loads(world.spy.calls[-1])
    assert "context_checked_text" not in state and "visit?" in state["rep_own_words"]
    assert last(world)["registration"]["match"] == "changed" and last(world)["event"] == "checked"


@pytest.mark.parametrize("case,match", [("other_sender", "other_sender"), ("other_recipient", "other_recipient"),
                                        ("expired", "expired"), ("unknown", "not_found"), ("other_pack", "other_pack"),
                                        ("store_down", "store_unavailable"), ("off", "not_configured")])
def test_a_reference_that_does_not_hold_means_the_whole_check(world, case, match):
    ref = registered(world)
    calls = len(world.spy.calls)
    msg, kw = draft(ref=ref), {}
    if case == "other_sender":
        msg, kw = draft(ref=ref, sender="other.rep@fernhill.example"), {"mail_from": "other.rep@fernhill.example"}
    elif case == "other_recipient":
        kw = {"rcpt": (DOCTOR, "someone@elsewhere.example")}
    elif case == "expired":
        world.drafts.items[ref]["expires"] = time.time() - 1
    elif case == "unknown":
        msg = draft(ref="D-" + "2" * 12)
    elif case == "other_pack":
        world.drafts.items[ref]["pack"]["hash"] = "sha256:other"
    elif case == "store_down":
        class Down(MemoryDrafts):
            def get(self, ref):
                raise DraftStoreError("down")
        world.gw.drafts = Down()
    elif case == "off":
        world.gw.drafts = None
    assert send(world, msg, **kw).startswith("250 ")
    assert len(world.spy.calls) == calls + 1                       # judged whole, as any email
    state = json.loads(world.spy.calls[-1])
    assert "context_checked_text" not in state and "leaflets" in state["rep_own_words"]
    assert last(world)["event"] == "checked" and last(world)["registration"]["match"] == match


def test_the_whole_check_fails_closed_when_the_model_is_down(world):
    ref = registered(world)

    class Down(SpyClient):
        def ask(self, state, pack):
            raise ModelUnavailable("down")
    world.checker.client = Down()
    assert send(world, draft((*CLEAN, RISKY), ref=ref)).startswith("451 ")
    assert world.delivery.sent == []


def test_a_claim_withdrawn_after_registration_still_holds_the_registered_email(world):
    blocks = load_blocks()
    ind, isi = (next(b for b in blocks if b.id == i) for i in ("PA-IND-01", "PA-ISI-01"))
    words = (CLEAN[0], ind.text, isi.text, "Prescribing information: https://fernhill.example/product-a/pi")
    ref = registered(world, words)
    calls = len(world.spy.calls)
    world.checker.blocks = [b for b in blocks if b.id != ind.id]
    world.checker.withdrawn = [Withdrawn(ind.id, ind.text, "the Product A indication", "2027-01-02")]
    assert send(world, draft(words, ref=ref)).startswith("250 2.0.0 Held")
    assert len(world.spy.calls) == calls                   # held by code, no model needed
    assert last(world)["approved_blocks"]["withdrawn"] == [ind.id]


def test_the_sender_reads_a_registered_send_as_sent(world):
    ref = registered(world)
    send(world, draft(ref=ref, mid="<sent9@fernhill.example>"))
    status, body = world.api.handle("GET", "/api/mine?message_id=<sent9@fernhill.example>",
                                    rep_token(roles=("Holds.Appeal",)), b"")
    assert status == 200 and body["emails"][0]["status"] == "sent"


# ---------------------------------------------------------------- pieces

def test_the_reference_line_is_not_content():
    ex = Checker(client=SpyClient(), pack=load_pack(PACKS / "pharma")).extract(draft(ref="D-7K2Q9XHM4P3A"))
    ref, stripped = strip_ref(ex)
    assert ref == "D-7K2Q9XHM4P3A" and "D-7K2Q9XHM4P3A" not in stripped.text
    plain = Checker(client=SpyClient(), pack=load_pack(PACKS / "pharma")).extract(draft())
    assert fingerprint(stripped) == fingerprint(plain)
    assert strip_ref(plain) == (None, plain)


def test_the_file_store_keeps_a_registration_across_processes(tmp_path, monkeypatch):
    monkeypatch.setenv("DRAFT_STORE", "file")
    monkeypatch.setenv("DRAFT_DIR", str(tmp_path))
    a, b = drafts_from_env(), drafts_from_env()
    assert isinstance(a, FileDrafts)
    a.put({"ref": "D-AAAAAAAAAAAA", "x": 1})
    assert b.get("D-AAAAAAAAAAAA") == {"ref": "D-AAAAAAAAAAAA", "x": 1} and b.get("D-BBBBBBBBBBBB") is None
    with pytest.raises(DraftStoreError):
        a.put({"ref": "D-AAAAAAAAAAAA"})          # never overwritten
    monkeypatch.setenv("DRAFT_STORE", "off")
    assert drafts_from_env() is None
