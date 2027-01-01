"""A pack with `structured_state`: the model reads JSON, the approved blocks with their medicine,
and the sender's own words apart from quoted messages. And `one_drug_per_email`."""
import copy
import json

from checker.approved import Block, load_blocks, marker
from checker.check import Checker, load_pack
from checker.routing import model_reasons

BLOCKS = load_blocks()
IND = next(b.text for b in BLOCKS if b.id == "PA-IND-01")
ISI = next(b.text for b in BLOCKS if b.id == "PA-ISI-01")
# A second invented medicine, so an email can carry approved text for two.
PB_CLAIM = Block("PB-IND-01", "claim", "Product B is approved for adults with chronic plaque eczema.")
PB_ISI = Block("PB-ISI-01", "safety", "Important safety information: Product B can cause eye irritation.")


def pack(**extra) -> dict:
    p = copy.deepcopy(load_pack("pharma"))
    p.update({"structured_state": True, "block_drugs": {"PA-IND-01": "Product A", "PA-EFF-02": "Product A",
                                                        "PA-DOSE-03": "Product A", "PA-ISI-01": "Product A"}})
    p.update(extra)
    return p


def test_the_model_reads_json_with_the_blocks_and_the_senders_words(spy):
    v = Checker(client=spy, pack=pack()).check("Material", f"Hi Dr. Moss,\n{IND}\n{ISI}\nSee you Monday.")
    state = json.loads(spy.calls[0])
    assert list(state) == ["how_to_read", "recipient", "medicines", "rep_own_words"]
    assert state["recipient"] == "external" and "external recipient" in state["how_to_read"]
    assert state["medicines"] == {"Product A": {"claims": ["PA-IND-01"], "safety_included": True, "pi_link": None}}
    words = state["rep_own_words"]
    assert "[APPROVED CLAIM PA-IND-01 \u00b7 Product A]" in words and "[APPROVED SAFETY PA-ISI-01 \u00b7 Product A]" in words
    assert IND not in words and "Moss" not in words and "See you Monday." in words
    assert "context_previous_message" not in state
    assert v.model_state == spy.calls[0]
    assert "Moss" not in v.review_text and "[APPROVED CLAIM PA-IND-01" in v.review_text


def test_the_previous_message_is_context_only_and_older_ones_are_left_out(spy):
    body = ("Thursday works.\n\nOn Mon, 7 Dec 2026 at 10:02, Dr. Moss <dr.moss@clinic.example> wrote:\n"
            "> Can Product A be taken by teenagers?\n>\n"
            "> On Sun, 6 Dec 2026 at 09:00, Sam Rivera <sam@rep.example> wrote:\n>> An older message.\n")
    Checker(client=spy, pack=pack()).check("Re: question", body)
    state = json.loads(spy.calls[0])
    assert "teenagers" not in state["rep_own_words"] and "Thursday works." in state["rep_own_words"]
    ctx = state["context_previous_message"]
    assert "teenagers" in ctx and "older message" not in ctx
    assert "moss@" not in spy.calls[0]


def test_the_previous_message_stops_at_an_outlook_header_with_a_name():
    from checker.check import previous_message
    t = ("From: Ann Moss <[EMAIL1]> Sent: Wednesday 4:12 PM To: Sam <[EMAIL2]> Subject: Dose Is the dose different? "
         "From: Sam Rivera <[EMAIL2]> Sent: Monday 9:02 AM To: Ann <[EMAIL1]> Subject: Visit See you.")
    assert previous_message(t).endswith("Is the dose different?")


def test_a_long_previous_message_is_capped():
    from checker.check import PREVIOUS_CHARS, previous_message
    out = previous_message("word " * 2000)
    assert len(out) <= PREVIOUS_CHARS + 2 and out.endswith("\u2026")


def test_a_block_without_a_known_medicine_has_none(spy):
    Checker(client=spy, pack=pack(block_drugs={})).check("", f"{IND}\n{ISI}")
    state = json.loads(spy.calls[0])
    assert list(state["medicines"]) == ["medicine not known"] and "[APPROVED CLAIM PA-IND-01]" in state["rep_own_words"]


def test_a_blocks_own_medicine_wins_over_the_packs_map(spy):
    blocks = [Block(b.id, b.kind, b.text, b.name, "Brand A") for b in BLOCKS]
    Checker(client=spy, pack=pack(), blocks=blocks).check("", f"{IND}\n{ISI}")
    assert list(json.loads(spy.calls[0])["medicines"]) == ["Brand A"]


def test_without_the_switch_the_model_reads_plain_text_as_before(spy):
    Checker(client=spy, pack=load_pack("pharma")).check("", f"{IND}\n{ISI}\nThanks")
    assert "[APPROVED:PA-IND-01]" in spy.calls[0]
    assert not spy.calls[0].startswith("{")


def test_markers_name_the_kind_and_the_medicine():
    assert marker("X-1", "claim", "Brand") == "[APPROVED CLAIM X-1 \u00b7 Brand]"
    assert marker("X-2", "safety", "Brand") == "[APPROVED SAFETY X-2 \u00b7 Brand]"
    assert marker("LAYOUT-01", "template", "Brand") == "[APPROVED TEXT LAYOUT-01]"
    assert marker("X-3", "claim") == "[APPROVED CLAIM X-3]"


def test_approved_text_for_two_medicines_is_held_with_a_plain_reason(spy):
    blocks = [*BLOCKS, PB_CLAIM, PB_ISI]
    p = pack(one_drug_per_email=True, block_drugs={"PA-IND-01": "Product A", "PA-ISI-01": "Product A",
                                                   "PB-IND-01": "Product B", "PB-ISI-01": "Product B"})
    v = Checker(client=spy, pack=p, blocks=blocks).check("", f"Hi,\n{IND}\n{ISI}\n{PB_CLAIM.text}\n{PB_ISI.text}\nThanks")
    assert v.outcome == "hold"
    r = next(r for r in v.reasons if r.id == "one-medicine")
    assert r.route == "hold_compliance" and "Product A and Product B" in r.flagged


def test_approved_text_for_one_medicine_passes_the_one_medicine_check(spy):
    v = Checker(client=spy, pack=pack(one_drug_per_email=True)).check("", f"Hi,\n{IND}\n{ISI}\nThanks")
    assert not any(r.id == "one-medicine" for r in v.reasons)


def test_a_report_only_question_routes_nothing():
    p = pack()
    p["questions"] = [dict(q, report_only=True) if q["id"] == "email_type" else q for q in p["questions"]]
    answers = {q["id"]: ({o: (0.5 if o == "product_claim" else 0.5 / (len(q["options"]) - 1)) for o in q["options"]}
                         if q["type"] == "choice" else {"true": 0.0, "false": 1.0}) for q in p["questions"]}
    assert model_reasons(p, answers) == []


def test_a_yes_or_no_question_sends_its_criteria():
    from checker.model import questions_payload
    p = pack()
    p["questions"].append({"id": "own_words", "type": "noul", "instructions": "Judge only sender_text.",
                           "criteria": {"true": "a drug claim", "false": "no drug claim"}, "route_if_true": "return"})
    out = questions_payload(p)
    assert out["own_words"]["criteria"] == {"true": "a drug claim", "false": "no drug claim"}
    assert all("criteria" not in v for k, v in out.items() if k != "own_words" and v["type"] == "noul")


def test_the_check_record_keeps_no_model_state(spy):
    v = Checker(client=spy, pack=pack()).check("", "Dr. Moss, Product A works for most adults.")
    rec = json.dumps(v.record())
    assert "works for most" not in rec and "rep_own_words" not in rec


# -- Design of 31 Dec: required text per medicine, routing math, flags, urgency

def test_a_claim_without_its_medicines_safety_text_goes_back(spy):
    v = Checker(client=spy, pack=pack()).check("", f"Hi,\n{IND}\nThanks")
    r = next(r for r in v.reasons if r.id == "required-text")
    assert r.route == "return" and "Product A" in r.text and "safety information" in r.text


def test_safety_text_for_another_medicine_does_not_count(spy):
    blocks = [*BLOCKS, PB_ISI]
    p = pack(block_drugs={"PA-IND-01": "Product A", "PA-ISI-01": "Product A", "PB-ISI-01": "Product B"})
    v = Checker(client=spy, pack=p, blocks=blocks).check("", f"Hi,\n{IND}\n{PB_ISI.text}\nThanks")
    assert any(r.id == "required-text" and "Product A" in r.text for r in v.reasons)


def test_the_pi_link_is_required_when_the_pack_names_one_and_order_does_not_matter(spy):
    p = pack(pi_links={"Product A": "https://example.com/pi/product-a"})
    v = Checker(client=spy, pack=p).check("", f"Hi,\n{ISI}\n{IND}\nThanks")
    assert any(r.id == "required-text" and "prescribing information link" in r.text for r in v.reasons)
    v = Checker(client=spy, pack=p).check("", f"Full PI: https://example.com/pi/product-a\n{ISI}\n{IND}")
    assert not any(r.id == "required-text" for r in v.reasons)
    assert json.loads(spy.calls[-1])["medicines"]["Product A"]["pi_link"] is True


def test_a_hidden_pi_link_does_not_count():
    from email.message import EmailMessage
    from checker.model import MockDecisionClient
    p = pack(pi_links={"Product A": "https://example.com/pi/product-a"})
    msg = EmailMessage()
    msg["Subject"] = "Product A"
    msg.set_content(f"{IND}\n{ISI}")
    msg.add_alternative(f"<p>{IND}</p><p>{ISI}</p><a style='display:none' href='https://example.com/pi/product-a'>PI</a>",
                        subtype="html")
    v = Checker(client=MockDecisionClient(), pack=p).check_message(msg)
    assert any(r.id == "required-text" and "prescribing information link" in r.text for r in v.reasons)


def test_a_pi_link_only_in_the_quoted_message_does_not_count(spy):
    p = pack(pi_links={"Product A": "https://example.com/pi/product-a"})
    quote = ("\n\nFrom: Dr. Moss\nSent: Monday\nTo: Rep\nSubject: Product A\n\n"
             "Thanks. Full PI: https://example.com/pi/product-a")
    v = Checker(client=spy, pack=p).check("RE: Product A", f"Hi,\n{IND}\n{ISI}\nThanks{quote}")
    assert any(r.id == "required-text" and "prescribing information link" in r.text for r in v.reasons)
    v = Checker(client=spy, pack=p).check("RE: Product A",
                                          f"Hi,\n{IND}\n{ISI}\nPI: https://example.com/pi/product-a{quote}")
    assert not any(r.id == "required-text" for r in v.reasons)


def test_an_html_pi_link_counts_only_in_the_senders_own_text():
    from email.message import EmailMessage
    from checker.model import MockDecisionClient
    p = pack(pi_links={"Product A": "https://example.com/pi/product-a"})
    link = "<a href='https://example.com/pi/product-a'>Prescribing Information</a>"
    quote = ("<hr><p>From: Dr. Moss<br>Sent: Monday<br>To: Rep<br>Subject: Product A</p>"
             f"<p>Thanks for the {link}.</p>")

    def check(own_link: str):
        msg = EmailMessage()
        msg["Subject"] = "RE: Product A"
        msg.set_content("x")
        msg.add_alternative(f"<p>Hi,</p><p>{IND}</p><p>{ISI}</p>{own_link}{quote}", subtype="html")
        return Checker(client=MockDecisionClient(), pack=p).check_message(msg)

    assert any(r.id == "required-text" and "prescribing information link" in r.text for r in check("").reasons)
    assert not any(r.id == "required-text" for r in check(f"<p>{link}</p>").reasons)


OWN = {"id": "own_words", "type": "choice", "instructions": "x", "send_if": {"option": "none", "at": 0.7}, "floor": 0.2,
       "options": {"none": {"criteria": "a", "route": "send"},
                   "statement_about_medicine": {"criteria": "b", "route": "return"},
                   "comparison": {"criteria": "c", "route": "hold_compliance"},
                   "cannot_tell": {"criteria": "d", "route": "hold_compliance"}}}


def _route(a: dict) -> str:
    from checker.routing import final_route
    p = {"routes": ["send", "return", "hold_medical_information", "hold_compliance"], "hold_route": "hold_compliance",
         "questions": [OWN]}
    return final_route(model_reasons(p, {"own_words": a}), p["routes"])


def test_own_words_send_only_if_none_is_sure_else_the_strictest_option_over_the_floor():
    assert _route({"none": 0.70, "statement_about_medicine": 0.2, "comparison": 0.05, "cannot_tell": 0.05}) == "send"
    assert _route({"none": 0.30, "statement_about_medicine": 0.6, "comparison": 0.05, "cannot_tell": 0.05}) == "return"
    assert _route({"none": 0.30, "statement_about_medicine": 0.45, "comparison": 0.25, "cannot_tell": 0.0}) == "hold_compliance"
    assert _route({"none": 0.60, "statement_about_medicine": 0.15, "comparison": 0.15, "cannot_tell": 0.1}) == "hold_compliance"


def test_a_flag_question_sends_and_lists_the_email_for_a_queue():
    from checker.routing import model_flags
    q = {"id": "offers_value", "type": "noul", "instructions": "x", "flag_if_true": "hold_compliance", "hold_at": 0.3}
    p = {"questions": [q]}
    assert model_reasons(p, {"offers_value": {"true": 0.9, "false": 0.1}}) == []
    assert model_flags(p, {"offers_value": {"true": 0.9, "false": 0.1}}) == \
        [{"question": "offers_value", "queue": "hold_compliance", "p": 0.9}]
    assert model_flags(p, {"offers_value": {"true": 0.1, "false": 0.9}}) == []


def test_urgency_is_the_most_likely_level_and_routes_nothing():
    from checker.routing import urgency
    q = {"id": "urgency", "type": "score", "instructions": "x", "levels": ["a", "b", "c", "d"],
         "level_names": ["routine", "this week", "within 48 hours", "today"]}
    p = {"urgency_question": "urgency", "questions": [q]}
    assert urgency(p, {"urgency": {"routine": 0.1, "this week": 0.2, "within 48 hours": 0.1, "today": 0.6}}) == "today"
    assert urgency(p, {"urgency": {"0": 0.7, "1": 0.1, "2": 0.1, "3": 0.1}}) == "routine"
    assert model_reasons(p, {"urgency": {"0": 1.0}}) == []


def test_the_event_date_is_read_by_code():
    from checker.check import event_date
    assert event_date("Can we meet next Thursday at noon?") == "next thursday"
    assert event_date("Dinner on Jan 12 at 7") == "jan 12"
    assert event_date("Thanks for your email.") == ""


def test_with_context_messages_all_the_older_messages_are_read_too(spy):
    body = ("Thursday works.\n\nOn Mon, 7 Dec 2026 at 10:02, Dr. Moss <dr.moss@clinic.example> wrote:\n"
            "> Lunch at noon is fine.\n>\n"
            "> On Sun, 6 Dec 2026 at 09:00, Dr. Moss <dr.moss@clinic.example> wrote:\n"
            ">> My patient got a rash after starting Product A.\n")
    Checker(client=spy, pack=pack(context_messages="all")).check("Re: lunch", body)
    ctx = json.loads(spy.calls[0])["context_previous_message"]
    assert "Lunch at noon" in ctx and "rash after starting" in ctx and "moss@" not in ctx
