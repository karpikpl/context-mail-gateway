from checker.check import load_pack
from checker.routing import model_reasons, strictest

PACK = load_pack()


def answers(top="logistics", p=0.9, unapproved=0.01, value=0.01):
    opts = next(q for q in PACK["questions"] if q["id"] == "email_type")["options"]
    rest = (1 - p) / (len(opts) - 1)
    return {"email_type": {o: (p if o == top else rest) for o in opts},
            "mentions_unapproved_use": {"true": unapproved, "false": 1 - unapproved},
            "offers_value": {"true": value, "false": 1 - value}}


def route(**kw):
    return strictest([r.route for r in model_reasons(PACK, answers(**kw))])


def test_confident_logistics_sends():
    assert route() == "send"


def test_unsure_type_holds_for_compliance():
    assert route(p=0.6) == "hold_compliance"


def test_flag_makes_route_stricter():
    assert route(top="logistics", value=0.4) == "hold_compliance"


def test_flag_at_its_threshold_holds_a_claim_that_would_return():
    # A product claim alone goes back to the rep. A hint at an unapproved use
    # in the same email needs a person, and the hold wins.
    assert route(top="product_claim") == "return"
    assert route(top="product_claim", unapproved=0.30) == "hold_compliance"


def test_flag_below_threshold_never_relaxes_a_route():
    assert route(top="unapproved_use", unapproved=0.0) == "hold_compliance"


def test_strictest_order():
    assert strictest(["send", "return"]) == "return"
    assert strictest(["return", "hold_medical_information"]) == "hold_medical_information"
    assert strictest(["hold_compliance", "hold_medical_information", "send"]) == "hold_compliance"
    assert strictest([]) == "send"


# Three bands for anything that can send an email back to the rep.
BANDED = {
    "accept_threshold": 0.70, "hold_route": "hold_supervision",
    "questions": [
        {"id": "email_type", "type": "choice", "return_at": 0.90,
         "options": {"logistics": {"route": "send"}, "guarantee": {"route": "return", "flagged": "a promise"},
                     "gift": {"route": "hold_supervision"}}},
        {"id": "promises", "type": "noul", "route_if_true": "return", "hold_at": 0.30, "return_at": 0.80,
         "flagged": "a promise"},
        {"id": "complaint", "type": "noul", "route_if_true": "hold_supervision", "hold_at": 0.20},
    ]}
ORDER = ["send", "return", "hold_supervision"]


def banded(top="logistics", p=0.95, promises=0.0, complaint=0.0):
    rest = (1 - p) / 2
    return strictest([r.route for r in model_reasons(BANDED, {
        "email_type": {o: (p if o == top else rest) for o in ("logistics", "guarantee", "gift")},
        "promises": {"true": promises, "false": 1 - promises},
        "complaint": {"true": complaint, "false": 1 - complaint}})], ORDER)


def test_flag_sure_returns():
    assert banded(promises=0.85) == "return"


def test_flag_possible_holds_for_a_person():
    assert banded(promises=0.50) == "hold_supervision"


def test_flag_below_hold_at_adds_nothing():
    assert banded(promises=0.29) == "send"


def test_return_type_needs_return_at_to_return():
    assert banded(top="guarantee", p=0.95) == "return"
    assert banded(top="guarantee", p=0.80) == "hold_supervision"


def test_unsure_type_still_holds():
    assert banded(top="guarantee", p=0.60) == "hold_supervision"


def test_hold_flag_has_one_cut_off():
    assert banded(complaint=0.20) == "hold_supervision"
    assert banded(complaint=0.19) == "send"


def test_possible_reason_carries_what_a_reviewer_needs():
    rs = model_reasons(BANDED, {"email_type": {"logistics": 0.95, "guarantee": 0.03, "gift": 0.02},
                                "promises": {"true": 0.5, "false": 0.5}, "complaint": {"true": 0, "false": 1}})
    [r] = [r for r in rs if r.id == "promises"]
    assert r.route == "hold_supervision" and "possibly" in r.text and r.flagged == "a promise"


def test_close_call_gives_way_to_a_sure_return():
    # Sure about a promise, possibly a type that would also return: back to the rep.
    assert banded(top="guarantee", p=0.80, promises=0.90) == "return"
    # A hold-type finding still wins over a sure return.
    assert banded(promises=0.90, complaint=0.5) == "hold_supervision"


def banded(top="logistics", p=0.95, promises=0.0, complaint=0.0):  # noqa: F811
    from checker.routing import final_route
    rest = (1 - p) / 2
    return final_route(model_reasons(BANDED, {
        "email_type": {o: (p if o == top else rest) for o in ("logistics", "guarantee", "gift")},
        "promises": {"true": promises, "false": 1 - promises},
        "complaint": {"true": complaint, "false": 1 - complaint}}), ORDER)


def _flag_pack(**q):
    return {"accept_threshold": 0.65, "questions": [
        {"id": "offers_value", "type": "noul", "hold_at": 0.4, "flag_if_true": "hold_compliance", **q}]}


def test_a_flag_alone_sends_and_lists_the_email():
    from checker.routing import model_flags
    p, a = _flag_pack(), {"offers_value": {"true": 0.9, "false": 0.1}}
    assert strictest([r.route for r in model_reasons(p, a)]) == "send"
    assert model_flags(p, a) == [{"question": "offers_value", "queue": "hold_compliance", "p": 0.9}]


def test_a_flag_with_a_route_holds_and_keeps_the_flag():
    from checker.routing import model_flags
    p = _flag_pack(route_if_true="hold_compliance")
    assert strictest([r.route for r in model_reasons(p, {"offers_value": {"true": 0.4, "false": 0.6}})]) == "hold_compliance"
    assert model_flags(p, {"offers_value": {"true": 0.4, "false": 0.6}})[0]["queue"] == "hold_compliance"
    assert model_reasons(p, {"offers_value": {"true": 0.39, "false": 0.61}}) == []
    assert model_flags(p, {"offers_value": {"true": 0.39, "false": 0.61}}) == []
