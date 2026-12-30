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
