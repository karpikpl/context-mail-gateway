"""Withdrawn text: a claim whose approval has ended is held when an email still carries it."""
import json
from datetime import datetime, timezone

import pytest

from checker import approved
from checker.approved import Block, Withdrawn
from checker.check import Checker
from checker.model import MockDecisionClient
from gateway.approved_set import ApprovedSource, BadSet, canonical_sha256, parse
from gateway.audit import checked_record

PACK_BLOCKS = json.load(open("packs/pharma/approved.json"))["blocks"]
BLOCKS = [Block(b["id"], b["kind"], b["text"], b.get("name", "")) for b in PACK_BLOCKS]
DOSE = next(b for b in PACK_BLOCKS if b["id"] == "PA-DOSE-03")
GONE = {"id": "PA-EFF-09", "text": "Product A cleared plaques in 9 of 10 patients within two weeks.",
        "name": "the Product A claim \u201cProduct A cleared plaques in 9 of\u2026\u201d", "since": "2026-12-31",
        "why": "withdrawn"}
URL = "https://library.blob.core.windows.net/approved-set/current.json"
WALL = 1_800_000_000.0


def w(entry=GONE) -> Withdrawn:
    return Withdrawn(**entry)


def email(*lines: str) -> str:
    return "Hi Dr. Moss,\n\n" + "\n\n".join(lines) + "\n\nBest regards,\nSam"


def test_a_withdrawn_claim_word_for_word_is_found():
    r = approved.check(email("As promised: " + GONE["text"]), BLOCKS, withdrawn=[w()])
    assert [(h.block_id, h.since, h.why, h.overlap) for h in r.withdrawn] == [("PA-EFF-09", "2026-12-31", "withdrawn", 1.0)]
    assert r.edited == []


def test_a_withdrawn_claim_with_a_word_changed_is_found():
    edited = GONE["text"].replace("two weeks", "three weeks")
    r = approved.check(email(edited), BLOCKS, withdrawn=[w()])
    assert [h.block_id for h in r.withdrawn] == ["PA-EFF-09"] and r.withdrawn[0].overlap < 1.0


def test_ordinary_text_and_approved_text_are_not_withdrawn():
    r = approved.check(email("Thanks for your time on Tuesday.", DOSE["text"]), BLOCKS, withdrawn=[w()])
    assert r.withdrawn == [] and r.exact == ["PA-DOSE-03"]


def test_a_withdrawn_entry_that_is_also_approved_text_is_ignored():
    same = {**GONE, "id": "PA-OLD-03", "text": DOSE["text"]}
    r = approved.check(email(DOSE["text"]), BLOCKS, withdrawn=[w(same)])
    assert r.withdrawn == [] and r.exact == ["PA-DOSE-03"]


def test_a_sentence_closer_to_approved_text_stays_an_approved_finding():
    # An old wording of the dose claim, withdrawn, and an edit of the current wording: the edit is
    # nearer the approved text, so it goes back to the rep as edited approved text.
    old = {**GONE, "id": "PA-DOSE-02", "text": DOSE["text"].replace(".", " in adults.", 1)}
    edited_current = DOSE["text"].replace(".", " daily.", 1)
    near_current = approved.jaccard(approved.tokens(edited_current), approved.tokens(DOSE["text"]))
    near_old = approved.jaccard(approved.tokens(edited_current), approved.tokens(old["text"]))
    assert near_current > near_old >= approved.NEAR_MISS
    r = approved.check(email(edited_current), BLOCKS, withdrawn=[w(old)])
    assert r.withdrawn == [] and [e.block_id for e in r.edited] == ["PA-DOSE-03"]


def test_the_old_wording_itself_is_withdrawn_text():
    old = {**GONE, "id": "PA-DOSE-02", "text": DOSE["text"].replace(".", " in adults.", 1)}
    r = approved.check(email(old["text"]), BLOCKS, withdrawn=[w(old)])
    assert [h.block_id for h in r.withdrawn] == ["PA-DOSE-02"] and r.edited == []


def test_a_withdrawn_claim_only_in_a_quoted_earlier_message_is_not_found():
    quote = "\n".join("> " + line for line in GONE["text"].split("\n"))
    text = "Re: Product A\nThanks, see you Thursday.\n\nOn Mon, 7 Dec 2026 at 10:02, Dr. Moss <moss@clinic.example> wrote:\n" + quote
    r = approved.check(text, BLOCKS, "Re: Product A", withdrawn=[w()])
    assert r.withdrawn == []
    r = approved.check("Re: Product A\n" + GONE["text"] + "\n\nOn Mon, 7 Dec 2026 at 10:02, Dr. Moss <moss@clinic.example> wrote:\n> Thanks.",
                       BLOCKS, "Re: Product A", withdrawn=[w()])
    assert [h.block_id for h in r.withdrawn] == ["PA-EFF-09"]


def test_the_checker_holds_an_email_with_withdrawn_text_and_says_when():
    c = Checker(client=MockDecisionClient(), pack="pharma", withdrawn=[w()])
    v = c.check("Plaque results", email(GONE["text"]))
    assert v.outcome == "hold" and v.withdrawn_ids == ["PA-EFF-09"]
    r = next(x for x in v.reasons if x.source == "withdrawn")
    assert r.route == v.route
    assert r.flagged == f"this claim was withdrawn on 31 December 2026: {GONE['name']}"


def test_an_expired_claim_without_a_date_says_so_without_one():
    c = Checker(client=MockDecisionClient(), pack="pharma", withdrawn=[w({**GONE, "since": "", "why": "expired"})])
    v = c.check("Plaque results", email(GONE["text"]))
    r = next(x for x in v.reasons if x.source == "withdrawn")
    assert r.flagged.startswith("this claim was expired: ")


def test_the_audit_record_lists_the_withdrawn_text():
    c = Checker(client=MockDecisionClient(), pack="pharma", withdrawn=[w()])
    v = c.check("Plaque results", email(GONE["text"]))
    rec = {"check_id": "c1", "message_id": "<m1@example.com>", **v.record()}
    out = checked_record(rec, v, c.pack, c.client, "rep@example.com", ["dr@example.org"])
    assert out["approved_blocks"]["withdrawn"] == ["PA-EFF-09"]
    assert GONE["text"] not in json.dumps(out)


# -- the set format


def set_body(blocks, withdrawn=None, sha=None):
    return json.dumps({"sha256": sha or canonical_sha256(blocks, withdrawn), "data_version": "v8", "blocks": blocks,
                       **({"withdrawn": withdrawn} if withdrawn is not None else {})}).encode()


def test_a_set_without_withdrawn_text_keeps_its_hash():
    assert canonical_sha256(PACK_BLOCKS, []) == canonical_sha256(PACK_BLOCKS)
    assert parse(set_body(PACK_BLOCKS)).withdrawn == ()


def test_the_hash_covers_the_withdrawn_list():
    s = parse(set_body(PACK_BLOCKS, [GONE]))
    assert [x.id for x in s.withdrawn] == ["PA-EFF-09"] and s.withdrawn[0].since == "2026-12-31"
    assert canonical_sha256(PACK_BLOCKS, [GONE]) != canonical_sha256(PACK_BLOCKS)
    with pytest.raises(BadSet):   # a withdrawn entry added after the hash was computed
        parse(set_body(PACK_BLOCKS, [GONE], sha=canonical_sha256(PACK_BLOCKS)))


@pytest.mark.parametrize("bad", [{**GONE, "since": "31/12/2026"}, {**GONE, "why": "paused"}, {**GONE, "text": " "},
                                 {"id": "X", "since": "2026-12-31"}])
def test_a_bad_withdrawn_entry_rejects_the_set(bad):
    with pytest.raises(BadSet):   # checked before the hash
        parse(set_body(PACK_BLOCKS, [bad], sha="0" * 64))


def test_the_live_set_brings_its_withdrawn_text_to_the_checker():
    sha = canonical_sha256(PACK_BLOCKS, [GONE])
    pointer = json.dumps({"sha256": sha, "data_version": "v8", "count": len(PACK_BLOCKS), "set": f"sets/{sha}.json",
                          "checked_at": datetime.fromtimestamp(WALL, timezone.utc).isoformat()}).encode()
    blobs = {"current.json": pointer, f"sets/{sha}.json": set_body(PACK_BLOCKS, [GONE])}

    def get(url, headers):
        name = url.split("/approved-set/", 1)[1]
        return (200, blobs[name], {"etag": '"1"'}) if name in blobs else (404, b"", {})

    src = ApprovedSource(URL, lambda: "token", get=get, clock=lambda: 1000.0, wall=lambda: WALL)
    assert src.refresh() and src.info()["withdrawn"] == 1
    c = Checker(client=MockDecisionClient(), pack="pharma")
    c.approved_source = src
    v = c.check("Plaque results", email(GONE["text"]))
    assert v.outcome == "hold" and v.withdrawn_ids == ["PA-EFF-09"] and v.approved_set["sha256"] == sha


def test_a_pack_approved_json_can_list_withdrawn_text(tmp_path):
    f = tmp_path / "approved.json"
    f.write_text(json.dumps({"blocks": PACK_BLOCKS, "withdrawn": [GONE]}))
    assert [x.id for x in approved.load_withdrawn(f)] == ["PA-EFF-09"]
    f.write_text(json.dumps({"blocks": PACK_BLOCKS}))
    assert approved.load_withdrawn(f) == []
