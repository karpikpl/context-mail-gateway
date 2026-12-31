"""Earlier messages quoted in a reply are not the sender's edited copy of approved text."""
import json
import textwrap

from checker import quoted
from checker.approved import check, load_blocks
from gateway import audit

BLOCKS = load_blocks()
IND = next(b.text for b in BLOCKS if b.id == "PA-IND-01")
DOSE = next(b.text for b in BLOCKS if b.id == "PA-DOSE-03")
ISI = next(b.text for b in BLOCKS if b.id == "PA-ISI-01")
EARLIER = f"Hi Dr. Moss,\n\n{IND}\n\n{ISI}\n\nBest,\nSam"
REPLY = "Hi Dr. Moss,\n\nYes, Thursday at 2 works for me.\n\nBest,\nSam"
WROTE = "On Mon, 7 Dec 2026 at 10:02, Sam Rivera <sam.rivera@rep.example> wrote:"
OUTLOOK = ("From: Sam Rivera <sam.rivera@rep.example>\nSent: Monday, December 7, 2026 10:02 AM\n"
           "To: Dr. Moss <dr.moss@clinic.example>\nSubject: Product A")


def angle(text: str, width: int = 60, mark: str = "> ") -> str:
    """The way a plain-text mail client quotes: wrapped, with a marker before every line."""
    return "\n".join(mark + line if line else mark.rstrip()
                     for para in text.split("\n") for line in (textwrap.wrap(para, width) or [""]))


def kinds(text: str) -> list[str]:
    return [s.quoted for s in quoted.split(text)]


# -- recognising a quote

def test_an_email_with_no_quote_is_one_segment_unchanged():
    text = f"Product A\n{EARLIER}"
    assert [(s.text, s.quoted) for s in quoted.split(text)] == [(text, "")]
    assert check(text, BLOCKS).quoted is None


def test_angle_lines_with_and_without_a_space_and_nested():
    text = "Thanks.\n> one\n>two\n>> three\n> > four\nSee you."
    segs = quoted.split(text)
    assert [s.quoted for s in segs] == ["", "angle", ""]
    assert segs[1].text == "one\ntwo\nthree\nfour"


def test_wrote_line_with_angle_lines_keeps_the_reply_under_the_quote():
    text = f"{WROTE}\n> When can you come by?\n\nThursday at 2.\nSam"
    assert kinds(text) == ["wrote", "angle", ""]


def test_wrote_line_without_angle_lines_quotes_everything_under_it():
    assert kinds(f"{REPLY}\n\n{WROTE}\n\n{EARLIER}") == ["", "wrote"]


def test_wrote_line_wrapped_onto_two_lines():
    first, second = WROTE.rsplit(" ", 1)
    assert kinds(f"{REPLY}\n\n{first}\n{second}\n\n{EARLIER}") == ["", "wrote"]


def test_outlook_header_block_quotes_everything_under_it_with_its_divider():
    text = f"{REPLY}\n\n________________________________\n{OUTLOOK}\n\n{EARLIER}"
    segs = quoted.split(text)
    assert [s.quoted for s in segs] == ["", "header"]
    assert segs[1].text.startswith("____")


def test_a_lone_from_line_or_a_sentence_about_writing_is_not_a_quote():
    assert kinds("From: the desk of Sam\nSee you Thursday.") == [""]
    assert kinds("On Monday I wrote: see you Thursday.\nStill fine?") == [""]
    assert kinds("To: all\nSubject: lunch\nFrom here it is a short walk.") == [""]


def test_a_forwarded_message_is_not_a_quote():
    # Forwarded text is new to this recipient: the sender answers for it like their own.
    edited = EARLIER.replace("serious infections", "infections")
    by_subject = check(f"FW: Product A\nFYI.\n\n{OUTLOOK}\n\n{edited}", BLOCKS, "FW: Product A")
    by_line = check(f"Product A\nFYI.\n\n---------- Forwarded message ---------\n{OUTLOOK}\n\n{edited}", BLOCKS, "Product A")
    for r in (by_subject, by_line):
        assert r.quoted is None and {e.block_id for e in r.edited} == {"PA-ISI-01"}


def test_a_forward_is_checked_like_the_senders_own_text_end_to_end(checker):
    v = checker.check("Fwd: Product A", f"FYI.\n\n{OUTLOOK}\n\n{EARLIER.replace('serious infections', 'infections')}")
    assert v.outcome == "return" and v.quoted is None


# -- what the approved-text check does with it

def test_quoted_approved_text_matches_again_once_the_markers_are_off():
    for mark in ("> ", ">", ">> ", "> > "):
        r = check(f"Re: Product A\n{REPLY}\n\n{WROTE}\n{angle(EARLIER, mark=mark)}", BLOCKS)
        assert r.exact == ["PA-IND-01", "PA-ISI-01"] and not r.edited and not r.missing_safety, mark
        assert r.quoted["matched"] == ["PA-IND-01", "PA-ISI-01"]
        assert ">" not in r.masked_text.split("wrote:")[1]


def test_the_same_holds_under_a_wrote_line_and_under_an_outlook_header():
    for head in (WROTE, OUTLOOK):
        r = check(f"Re: Product A\n{REPLY}\n\n{head}\n\n{EARLIER}", BLOCKS)
        assert r.exact == ["PA-IND-01", "PA-ISI-01"] and not r.edited and not r.missing_safety


def test_safety_text_edited_inside_the_quote_is_not_the_senders_edit():
    # The recipient trimmed the quote, or a client mangled it: not something this sender changed.
    cut = EARLIER.replace("serious infections", "infections")
    assert cut != EARLIER
    r = check(f"Re: Product A\n{REPLY}\n\n{WROTE}\n{angle(cut)}", BLOCKS)
    assert not r.edited and not r.missing_safety
    assert r.quoted["matched"] == ["PA-IND-01"] and "PA-ISI-01" in r.quoted["near"]
    # The changed sentence is not masked, so the model reads it.
    assert "can cause infections" in r.masked_text


def test_the_senders_own_edit_is_still_returned_in_a_reply():
    own = REPLY.replace("Yes,", IND.replace("adults", "most adults") + " Yes,")
    r = check(f"Re: Product A\n{own}\n\n{WROTE}\n{angle(EARLIER)}", BLOCKS)
    assert [e.block_id for e in r.edited] == ["PA-IND-01"]


def test_a_claim_in_the_senders_own_text_still_needs_the_safety_text():
    own = REPLY.replace("Yes,", DOSE + " Yes,")
    trimmed = f"Hi Dr. Moss,\n\n{IND}\n\nBest,\nSam"
    r = check(f"Re: Product A\n{own}\n\n{WROTE}\n{angle(trimmed)}", BLOCKS)
    assert r.missing_safety
    # The safety text anywhere in the email, quoted or not, is in front of the reader.
    r = check(f"Re: Product A\n{own}\n\n{WROTE}\n{angle(EARLIER)}", BLOCKS)
    assert not r.missing_safety


def test_a_quoted_claim_whose_safety_text_was_trimmed_away_does_not_return_the_reply():
    trimmed = f"Hi Dr. Moss,\n\n{IND}\n\nBest,\nSam"
    r = check(f"Re: Product A\n{REPLY}\n\n{WROTE}\n{angle(trimmed)}", BLOCKS)
    assert r.exact == ["PA-IND-01"] and not r.missing_safety and not r.edited


def test_text_under_the_quote_is_the_senders_again():
    # Bottom posting: the reply sits under the quoted lines, and an edit there is the sender's.
    edit = IND.replace("adults", "most adults")
    r = check(f"{WROTE}\n{angle('When can you come by?')}\n\n{edit}\nSam", BLOCKS)
    assert [e.block_id for e in r.edited] == ["PA-IND-01"]


def test_spans_point_into_the_checked_text():
    text = f"Re: Product A\n{REPLY}\n\n{WROTE}\n{angle(EARLIER)}\n\nSee you then."
    r = check(text, BLOCKS)
    assert [s["kind"] for s in r.quoted["spans"]] == ["wrote", "angle"]
    assert all(0 <= s["start"] < s["end"] for s in r.quoted["spans"])
    assert r.quoted["spans"][0]["end"] < r.quoted["spans"][1]["start"]


# -- the whole check and the record

def test_a_reply_over_a_quoted_approved_email_is_sent(checker):
    v = checker.check("Re: Product A", f"{REPLY}\n\n{WROTE}\n{angle(EARLIER)}")
    assert v.outcome == "send" and not [r for r in v.reasons if r.source == "approved"]
    assert v.quoted["matched"] == ["PA-IND-01", "PA-ISI-01"]


def test_the_model_still_reads_quoted_text(checker, spy):
    checker.check("Re: Thursday", f"{REPLY}\n\n{WROTE}\n{angle('Could you bring the brochure about the quokka study?')}")
    assert "quokka study" in spy.calls[0]


def test_the_packs_rules_still_run_on_quoted_text(checker):
    v = checker.check("Re: notes", f"{REPLY}\n\n{WROTE}\n> Re: the patient we discussed, DOB 03/14/1961, please send her chart notes.")
    assert v.route == "hold_compliance" and not v.model_called


def test_the_audit_record_says_what_was_treated_as_quoted_without_any_text(checker):
    v = checker.check("Re: Product A", f"{REPLY}\n\n{WROTE}\n{angle(EARLIER.replace('serious infections', 'infections'))}")
    rec = audit.checked_record({"check_id": "c1", "message_id": "<m1@rep.example>", **v.record()}, v, checker.pack,
                               checker.client, "sam.rivera@rep.example", ["dr.moss@clinic.example"])
    q = rec["approved_blocks"]["quoted"]
    assert [s["kind"] for s in q["spans"]] == ["wrote", "angle"] and set(q["spans"][0]) == {"kind", "start", "end"}
    assert q["matched"] == ["PA-IND-01"] and q["near"] == ["PA-ISI-01"]
    assert rec["approved_blocks"]["changed"] == []
    text = json.dumps(rec)
    for word in ("Thursday", "Moss", "infections", "Rivera"):
        assert word not in text


def test_an_email_with_no_quote_has_no_quoted_key_in_the_record(checker):
    v = checker.check("Thursday", REPLY)
    rec = audit.checked_record({"check_id": "c2", "message_id": "<m2@rep.example>", **v.record()}, v, checker.pack,
                               checker.client, "sam.rivera@rep.example", ["dr.moss@clinic.example"])
    assert v.quoted is None and "quoted" not in rec["approved_blocks"]
