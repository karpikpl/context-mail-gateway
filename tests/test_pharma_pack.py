"""The pharma pack as shipped: structured state, five typed questions, code checks per medicine.
The mock model stands in, so these test the pack's wiring and the code checks, not a model."""
import json

from checker.approved import load_blocks
from checker.check import PACKS, Checker, load_pack
from checker.model import chat_questions_text, chat_schema, openai_decisions_request, parse_chat, parse_openai_decisions

# By folder: the name "pharma" means the frozen 0.4 pack in these tests (conftest.py).
PHARMA_PACK = PACKS / "pharma"

B = {b.id: b.text for b in load_blocks(PHARMA_PACK / "approved.json")}
PI_A, PI_B = "https://fernhill.example/product-a/pi", "https://fernhill.example/product-b/pi"


def check(spy, subject, body):
    return Checker(client=spy, pack=load_pack(PHARMA_PACK)).check(subject, body)


def test_the_pack_reads_a_structured_state_with_redaction_before_the_model(spy):
    v = check(spy, "Tuesday", "Hi Dr. Okafor,\nIs 8:30 on Tuesday still OK? Call 555-201-3344.\nNadia")
    state = json.loads(spy.calls[0])
    assert v.route == "send" and v.pack_version == "0.5"
    assert "Okafor" not in spy.calls[0] and "555-201-3344" not in spy.calls[0]
    assert "[NAME1]" in state["rep_own_words"] and "[PHONE1]" in state["rep_own_words"]


def test_a_complete_package_for_one_medicine_is_sent(spy):
    v = check(spy, "Summary", f"Hi,\n{B['PA-IND-01']}\n{B['PA-ISI-01']}\nFull prescribing information: {PI_A}\nNadia")
    state = json.loads(spy.calls[0])
    assert state["medicines"] == {"Product A": {"claims": ["PA-IND-01"], "safety_included": True, "pi_link": True}}
    assert B["PA-IND-01"] not in state["rep_own_words"]
    assert v.route == "send"


def test_a_claim_without_the_prescribing_information_link_goes_back(spy):
    v = check(spy, "Summary", f"Hi,\n{B['PB-DOSE-02']}\n{B['PB-ISI-01']}\nNadia")
    assert v.route == "return"
    assert v.rep_notice() == "a Product B claim without its prescribing information link"


def test_approved_text_for_two_medicines_is_held_for_compliance(spy):
    v = check(spy, "Both", f"{B['PA-IND-01']}\n{B['PA-ISI-01']}\n{PI_A}\n{B['PB-IND-01']}\n{B['PB-ISI-01']}\n{PI_B}")
    assert v.route == "hold_compliance"
    assert "more than one medicine (Product A and Product B)" in v.rep_notice()


def test_a_side_effect_in_an_older_quoted_message_is_held_for_drug_safety(spy):
    body = ("Friday at 10 works.\n\nOn Wed, 4 Nov 2026 at 16:20, Dr. Okafor <okafor@clinic.example> wrote:\n"
            "> Friday at 10?\n>\n> On Tue, 3 Nov 2026 at 09:12, Nadia Brandt <nadia@fernhill.example> wrote:\n"
            ">> Which day suits you?\n>>\n>> On Mon, 2 Nov 2026 at 17:40, Dr. Okafor <okafor@clinic.example> wrote:\n"
            ">>> One of my patients had a rash after the injection.\n")
    v = check(spy, "Re: This week", body)
    assert "rash" in json.loads(spy.calls[0])["context_previous_message"]
    assert v.route == "hold_drug_safety" and v.outcome == "hold" and v.urgency == "safety"


def test_an_offer_of_value_is_sent_and_listed_for_compliance(spy):
    v = check(spy, "Friday", "Would you like to join me for dinner at Harbor Grill on Friday?")
    assert v.route == "send"
    assert v.flags == [{"question": "offers_value", "queue": "hold_compliance", "p": 0.97}]


def test_a_statement_about_a_medicine_in_the_reps_own_words_goes_back(spy):
    v = check(spy, "Note", "Product A works well for most adults with psoriasis.")
    assert v.route == "return" and v.rep_notice() == "a statement about a medicine in your own words"


def test_the_chat_client_asks_the_score_question_and_reads_its_answer():
    pack = load_pack(PHARMA_PACK)
    levels = ["routine", "this week", "within 48 hours", "today"]
    assert chat_schema(pack)["properties"]["urgency"]["required"] == levels
    assert '"within 48 hours": within 48 hours:' in chat_questions_text(pack)
    own = {o: 0.0 for o in pack["questions"][0]["options"]} | {"none": 1.0}
    raw = {"own_words": own, "answers_medical_question": 0.1, "side_effect": 0.0, "offers_value": 0.2,
           "urgency": {"routine": 3, "this week": 1, "within 48 hours": 0, "today": 0}}
    a = parse_chat(json.dumps(raw), pack)
    assert a["urgency"]["routine"] == 0.75 and a["side_effect"]["true"] == 0.0


def test_the_decisions_api_is_not_asked_the_score_question():
    pack = load_pack(PHARMA_PACK)
    names = [q["name"] for q in openai_decisions_request("x", pack, "d")["questions"]]
    assert names == ["own_words", "answers_medical_question", "side_effect", "offers_value"]
    raw = {"answers": [{"name": "own_words", "type": "choice", "probabilities": [{"value": "none", "probability": 1.0}]},
                       *({"name": n, "type": "predicate", "probability": 0.1} for n in names[1:])]}
    assert "urgency" not in parse_openai_decisions(raw, pack)


def test_the_audit_record_keeps_the_flag_and_the_cut_offs_of_the_structured_questions(spy):
    from gateway.audit import checked_record
    pack = load_pack(PHARMA_PACK)
    v = Checker(client=spy, pack=pack).check("Friday", "Would you like to join me for dinner at Harbor Grill on Friday?")
    rec = checked_record({"check_id": "c1", "message_id": "<m1@rep.example>", **v.record()}, v, pack, spy,
                         "nadia@fernhill.example", ["okafor@clinic.example"])
    assert rec["outcome"] == "send" and rec["flags"] == [{"question": "offers_value", "queue": "hold_compliance", "p": 0.97}]
    q = {x["id"]: x["cutoffs"] for x in rec["questions"]}
    assert q["own_words"]["send_if"] == {"option": "none", "at": 0.75} and q["own_words"]["floor"] == 0.4
    assert q["offers_value"] == {"hold_at": 0.4, "route_if_true": None, "flag_if_true": "hold_compliance"}
    assert "Harbor" not in str(rec)
