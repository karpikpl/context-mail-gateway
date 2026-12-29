import pytest

from checker.check import Checker
from checker.model import FailingClient, ModelUnavailable, parse_answers, questions_payload
from checker.check import load_pack

# The three emails from the README.
REWORDED = "Product A works for most adults with psoriasis."
HINT = "A few of my doctors have seen good results with Product A in their teenage patients."
PATIENT = "Re: the patient we discussed, DOB 03/14/1961, could you send me her chart notes?"


def test_reworded_claim_is_returned(checker):
    v = checker.check("", "Product A is approved for most adults with plaque psoriasis who are candidates for systemic therapy.")
    assert v.outcome == "return"
    assert any(r.source == "approved" for r in v.reasons)


def test_off_label_hint_is_held(checker):
    v = checker.check("Quick note", HINT)
    assert (v.outcome, v.route) == ("hold", "hold_compliance")
    assert v.model_called


# Side effect reports left scope in pack 0.2 (the gateway reads outbound mail
# only). These two tests kept their intent with a patient identifier and a
# product claim instead.
def test_patient_identifier_is_held_without_a_model_call(checker, spy):
    v = checker.check("Chart notes", PATIENT)
    assert v.route == "hold_compliance"
    assert not v.model_called
    assert spy.calls == []


def test_model_sees_the_email_redacted(checker, spy):
    v = checker.check("", "Thursday works. Dr. Ana Lee said a few of her teenage patients might do well on it. "
                          "Call me on 555-201-3344.")
    assert v.route == "hold_compliance"
    sent = spy.calls[0]
    assert "Lee" not in sent and "555" not in sent
    assert "[NAME1]" in sent and "[PHONE1]" in sent


def test_model_sees_approved_text_as_a_marker_only(checker, spy):
    from checker.approved import load_blocks
    ind, isi = (b.text for b in load_blocks() if b.id in ("PA-IND-01", "PA-ISI-01"))
    v = checker.check("Material for Thursday", f"Hi,\n{ind}\n{isi}\nThanks")
    assert "[APPROVED:PA-IND-01]" in spy.calls[0]
    assert ind not in spy.calls[0]
    assert v.outcome == "send"


def test_model_down_raises_so_the_caller_can_fail_closed():
    with pytest.raises(ModelUnavailable):
        Checker(client=FailingClient()).check("", "Thursday at 3 works.")


def test_record_holds_no_email_text(checker):
    v = checker.check("", HINT)
    assert "teenage" not in str(v.record())


def test_wire_shape_matches_the_endpoint():
    # Shapes as the Foundry decision endpoint accepted and returned them on 2026-12-28.
    pack = load_pack()
    q = questions_payload(pack)
    assert isinstance(q, dict) and isinstance(q["email_type"]["criteria"], dict)
    raw = {"model": "decision-model-x", "answers": {
        "email_type": {"type": "choice", "choice": "logistics", "confidence": 0.9,
                       "probabilities": {"logistics": 0.9, "other": 0.1}},
        "mentions_unapproved_use": {"type": "noul", "noul": 0.02},
        "offers_value": {"type": "noul", "noul": 0.03}}}
    a = parse_answers(raw, pack)
    assert a["mentions_unapproved_use"] == {"true": 0.02, "false": 0.98}


def test_missing_answer_is_a_failure_not_a_no():
    pack = load_pack()
    with pytest.raises(ModelUnavailable):
        parse_answers({"answers": {"email_type": {"probabilities": {"logistics": 1.0}}}}, pack)
