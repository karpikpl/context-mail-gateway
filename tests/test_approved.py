from email.message import EmailMessage
from pathlib import Path

import pytest

from checker.approved import check, load_blocks

PACKS = Path(__file__).resolve().parent.parent / "packs"

BLOCKS = load_blocks()
IND = next(b.text for b in BLOCKS if b.id == "PA-IND-01")
ISI = next(b.text for b in BLOCKS if b.id == "PA-ISI-01")


def test_exact_block_is_masked_and_not_flagged():
    r = check(f"Hi Dr. Moss,\n{IND}\n{ISI}\nBest, Sam", BLOCKS)
    assert r.exact == ["PA-IND-01", "PA-ISI-01"]
    assert not r.edited
    assert not r.missing_safety
    assert "[APPROVED:PA-IND-01]" in r.masked_text


def test_client_formatting_is_not_an_edit():
    # Outlook swaps in typographic quotes, non-breaking spaces and line wraps.
    wrapped = IND.replace(" adults", "\u00a0adults").replace(" who are", "\n who are")
    r = check(f"{wrapped}\n{ISI.replace(':', ':  ')}", BLOCKS)
    assert r.exact == ["PA-IND-01", "PA-ISI-01"]
    assert not r.edited


def test_reworded_claim_is_an_edited_block():
    r = check("Product A is approved for most adults with plaque psoriasis who are candidates for systemic therapy.", BLOCKS)
    assert [e.block_id for e in r.edited] == ["PA-IND-01"]


def test_one_changed_word_is_an_edit():
    r = check(IND.replace("moderate to severe", "mild to severe") + "\n" + ISI, BLOCKS)
    assert r.exact == ["PA-ISI-01"]
    assert [e.block_id for e in r.edited] == ["PA-IND-01"]


def test_claim_without_safety_text_is_flagged():
    r = check(IND, BLOCKS)
    assert r.missing_safety


def test_plain_logistics_mentions_nothing():
    r = check("Thursday at 3 works for me. I'll bring the brochure you asked for.", BLOCKS)
    assert not r.exact and not r.edited and not r.missing_safety


# ---- word for word, in both packs and through the whole check

@pytest.mark.parametrize("pack", ["pharma", "finance"])
def test_every_approved_block_matches_itself_and_nothing_else(pack):
    blocks = load_blocks(PACKS / pack / "approved.json")
    for b in blocks:
        r = check(b.text, blocks)
        assert r.exact == [b.id] and not r.edited, b.id


@pytest.mark.parametrize("change", [
    lambda t: t.replace("adults", "Adults"),              # case is part of the wording
    lambda t: t.replace("moderate to severe ", ""),       # words left out
    lambda t: t.replace("adults", "adults and teenagers"),  # words added
    lambda t: t.rstrip(".") + " and scalp psoriasis.",    # a new ending
])
def test_any_change_to_the_words_is_an_edit(change):
    r = check(change(IND) + "\n" + ISI, BLOCKS)
    assert "PA-IND-01" not in r.exact
    assert [e.block_id for e in r.edited] == ["PA-IND-01"]


def test_a_changed_number_in_finance_text_is_an_edit():
    blocks = load_blocks(PACKS / "finance" / "approved.json")
    fee = next(b for b in blocks if b.id == "QF-FEE-03")
    risk = next(b for b in blocks if b.kind == "safety")
    assert "0.62%" in fee.text
    r = check(fee.text.replace("0.62%", "0.26%") + "\n" + risk.text, blocks)
    assert fee.id not in r.exact and [e.block_id for e in r.edited] == [fee.id]


def test_changed_safety_text_does_not_count_as_the_safety_text():
    r = check(IND + "\n" + ISI.replace("serious infections", "mild infections"), BLOCKS)
    assert r.exact == ["PA-IND-01"] and r.missing_safety
    assert "PA-ISI-01" in [e.block_id for e in r.edited]


def test_exact_text_in_an_html_email_is_sent_and_the_model_sees_only_markers(checker, spy):
    m = EmailMessage()
    m["Subject"] = "Product A"
    m.set_content("See the HTML part.")
    m.add_alternative(f"<html><body><p>Hi Dr. Moss,</p><p>{IND}</p><p>{ISI}</p><p>Best, Sam</p></body></html>",
                      subtype="html")
    v = checker.check_message(m)
    assert v.outcome == "send" and v.approved_ids == ["PA-IND-01", "PA-ISI-01"]
    assert all("plaque psoriasis" not in c and "[APPROVED:PA-IND-01]" in c for c in spy.calls)


def test_an_edited_block_goes_back_to_the_sender_whatever_the_model_says(checker):
    v = checker.check("", IND.replace("moderate to severe", "mild to severe") + "\n" + ISI)
    assert v.outcome == "return"
    assert [r.id for r in v.rep_reasons() if r.source == "approved"] == ["PA-IND-01"]


def test_an_edited_block_is_named_for_people_when_the_pack_names_it(spy):
    from dataclasses import replace
    from checker.check import Checker, load_pack
    pack = load_pack("pharma")
    pack["approved_notices"] = {"edited_block": {"flagged": "{block_name} was changed",
                                                 "fix": "paste {block_name} ({block}) without edits"}}
    named = [replace(b, name="the approved indication statement for Product A") if b.id == "PA-IND-01" else b
             for b in BLOCKS]
    v = Checker(client=spy, pack=pack, blocks=named).check("", IND.replace("moderate to severe", "mild to severe"))
    [r] = [r for r in v.reasons if r.source == "approved" and r.id == "PA-IND-01"]
    assert r.flagged == "the approved indication statement for Product A was changed"
    assert r.fix == "paste the approved indication statement for Product A (PA-IND-01) without edits"
    assert r.text == "approved text PA-IND-01 was changed"          # the ID stays for audit
    v = Checker(client=spy, pack=pack, blocks=BLOCKS).check("", IND.replace("moderate to severe", "mild to severe"))
    assert [r.flagged for r in v.reasons if r.id == "PA-IND-01"] == ["approved text PA-IND-01 was changed"]


def test_a_block_name_is_read_from_approved_json(tmp_path):
    (tmp_path / "approved.json").write_text(
        '{"blocks": [{"id": "X-1", "kind": "safety", "text": "Some safety text.", "name": "the safety text"},'
        ' {"id": "X-2", "kind": "claim", "text": "A claim."}]}')
    assert [(b.id, b.name) for b in load_blocks(tmp_path / "approved.json")] == [("X-1", "the safety text"), ("X-2", "")]


# ---- a block inside another block (a safety text that repeats a claim sentence)

CLAIM_IN_SAFETY = "Take the tablet with or without food."
SAFETY_WITH_CLAIM = ("Important safety information: Product B can cause serious infections. "
                     "\u2022 Tell patients to report fever or cough. " + CLAIM_IN_SAFETY +
                     " \u2022 Do not start Product B during an active infection. See the full prescribing information.")


def nested_blocks():
    from checker.approved import Block
    # Pack order puts the short claim first, as a real pack did (30 Dec 2026).
    return [Block("PB-DOSE-01", "claim", CLAIM_IN_SAFETY), Block("PB-ISI-01", "safety", SAFETY_WITH_CLAIM)]


def test_a_claim_inside_the_safety_text_does_not_break_the_safety_text():
    r = check(f"Hi Dr. Moss,\n{CLAIM_IN_SAFETY}\n\n{SAFETY_WITH_CLAIM}\nBest, Sam", nested_blocks())
    assert r.exact == ["PB-DOSE-01", "PB-ISI-01"] and not r.edited and not r.missing_safety
    assert r.masked_text.count("[APPROVED:PB-ISI-01]") == 1 and r.masked_text.count("[APPROVED:PB-DOSE-01]") == 1


def test_the_safety_text_on_its_own_counts_once_and_not_as_its_claim():
    r = check(SAFETY_WITH_CLAIM, nested_blocks())
    assert r.exact == ["PB-ISI-01"] and not r.edited


def test_bullets_as_list_lines_still_match_word_for_word():
    as_lines = SAFETY_WITH_CLAIM.replace(" \u2022 ", "\n\u2022 ")
    r = check(f"{CLAIM_IN_SAFETY}\n{as_lines}", nested_blocks())
    assert "PB-ISI-01" in r.exact and not r.edited


def test_one_word_changed_in_the_safety_text_is_still_caught():
    changed = SAFETY_WITH_CLAIM.replace("serious infections", "rare infections")
    r = check(f"{CLAIM_IN_SAFETY}\n{changed}", nested_blocks())
    assert "PB-ISI-01" not in r.exact and r.missing_safety
    assert "PB-ISI-01" in [e.block_id for e in r.edited]


def test_one_word_changed_in_the_nested_claim_on_its_own_is_still_caught():
    r = check(f"{CLAIM_IN_SAFETY.replace('with or without', 'only with')}\n{SAFETY_WITH_CLAIM}", nested_blocks())
    assert r.exact == ["PB-ISI-01"]
    assert [e.block_id for e in r.edited] == ["PB-DOSE-01"]


def test_one_word_changed_in_the_claim_inside_the_safety_text_is_still_caught():
    changed = SAFETY_WITH_CLAIM.replace(CLAIM_IN_SAFETY, CLAIM_IN_SAFETY.replace("with or without", "only with"))
    r = check(f"{CLAIM_IN_SAFETY}\n{changed}", nested_blocks())
    assert "PB-ISI-01" not in r.exact and r.missing_safety


def test_nested_blocks_through_an_html_list_email(checker, spy):
    from checker.check import Checker
    m = EmailMessage()
    m["Subject"] = "Your question"
    m.set_content("See the HTML part.")
    items = "".join(f"<li>\u2022 {s.strip()}</li>" for s in SAFETY_WITH_CLAIM.split("\u2022")[1:])
    head = SAFETY_WITH_CLAIM.split("\u2022")[0].strip()
    m.add_alternative(f"<html><body><p>Hi Dr. Moss,</p><p>{CLAIM_IN_SAFETY}</p><p>{head}</p><ul>{items}</ul>"
                      f"<p>Best, Sam</p></body></html>", subtype="html")
    c = Checker(client=spy, pack={**checker.pack}, blocks=nested_blocks())
    v = c.check_message(m)
    assert v.approved_ids == ["PB-DOSE-01", "PB-ISI-01"]
    assert not [r for r in v.reasons if r.source == "approved"]


def test_the_name_comes_from_the_block_that_was_changed_not_its_id():
    # Two sources can give one ID to two texts; the name must follow the text.
    from checker.approved import Block
    blocks = [Block("X-1", "claim", "Take the tablet with or without food at any time of day.", "the food claim"),
              Block("X-1", "claim", "The label includes the tablet for children aged two and older.", "the children claim")]
    [e] = check("Take the tablet with or without food at any hour of day.", blocks).edited
    assert (e.block_id, e.block_name) == ("X-1", "the food claim")
