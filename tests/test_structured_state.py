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
    assert state["approved_blocks"] == [{"id": "PA-IND-01", "kind": "claim", "drug": "Product A"},
                                        {"id": "PA-ISI-01", "kind": "safety", "drug": "Product A"}]
    words = state["sender_text"]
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
    assert "teenagers" not in state["sender_text"] and "Thursday works." in state["sender_text"]
    ctx = state["context_previous_message"]
    assert ctx["note"] == "context only, do not judge"
    assert "teenagers" in ctx["text"] and "older message" not in ctx["text"]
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
    assert state["approved_blocks"][0]["drug"] is None and "[APPROVED CLAIM PA-IND-01]" in state["sender_text"]


def test_a_blocks_own_medicine_wins_over_the_packs_map(spy):
    blocks = [Block(b.id, b.kind, b.text, b.name, "Brand A") for b in BLOCKS]
    Checker(client=spy, pack=pack(), blocks=blocks).check("", f"{IND}\n{ISI}")
    assert json.loads(spy.calls[0])["approved_blocks"][0]["drug"] == "Brand A"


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
    assert "works for most" not in rec and "sender_text" not in rec
