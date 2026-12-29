from checker.approved import check, load_blocks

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
