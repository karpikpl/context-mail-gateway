"""Routing in code: thresholds and "strictest route wins".

The model gives probabilities. It never picks the route. Our code does, so a
threshold change is a reviewed change to the pack, and the same answers
always give the same route.

Each pack lists its routes from least to most strict. `send` and `return`
are always first; every other route is a hold queue.
"""
from __future__ import annotations

from dataclasses import dataclass

# The pharma pack's order, kept as the default for callers that pass no pack.
ROUTE_ORDER = ["send", "return", "hold_medical_information", "hold_compliance"]


def outcome(route: str) -> str:
    """send, return or hold."""
    return route if route in ("send", "return") else "hold"


@dataclass
class Reason:
    source: str   # approved, rules, signal, model
    id: str       # block, rule, signal or question ID
    route: str
    text: str     # short, for the check record and logs
    flagged: str = ""   # what the rep reads: what was flagged
    why: str = ""       # why it matters
    fix: str = ""       # how to fix it
    soft: bool = False  # a close call: held only if nothing is sure enough to return


def final_route(reasons: list[Reason], order: list[str] | None = None) -> str:
    """Strictest route wins, with one exception: a close call (soft hold) gives
    way to a sure return. When one check is sure the email must go back, the
    rep gets it back with the fix; a person isn't needed to confirm it. Holds
    for findings that need a person (an unapproved use, an offer of value, a
    complaint) always win."""
    sure_return = any(r.route == "return" and not r.soft for r in reasons)
    return strictest([r.route for r in reasons if not (r.soft and sure_return)], order)


def strictest(routes: list[str], order: list[str] | None = None) -> str:
    order = order or ROUTE_ORDER
    return max(routes, key=order.index, default="send")


def cutoffs(q: dict) -> tuple[float | None, float]:
    """(return_at, hold_at) of a yes-or-no question. return_at is None when the
    flag can only hold. `threshold` is the older name for hold_at."""
    hold_at = float(q.get("hold_at", q.get("threshold", 0.5)))
    return (float(q["return_at"]) if "return_at" in q else None), hold_at


def model_reasons(pack: dict, answers: dict) -> list[Reason]:
    """Reasons from the model's answers, in three bands for anything that can
    send an email back to the rep:

    - sure (at or above return_at): return, with what, why and how to fix it;
    - possible (at or above hold_at, below return_at): hold for a person;
    - below hold_at: no reason from this check.

    Close calls are marked soft; final_route lets a sure return override them.

    An email goes back to the rep only when the check is sure. A close call
    waits for a person instead. Hold routes and "unsure of the type" work as
    one cut-off: at or above it, hold.
    """
    out: list[Reason] = []
    hold = pack.get("hold_route", "hold_compliance")
    for q in pack["questions"]:
        if q.get("report_only") or q["type"] == "score":
            # Asked and kept in the check record, but it routes nothing. A score question sets
            # queue order only (see `urgency`), and a client that can't ask it leaves it out.
            continue
        a = answers[q["id"]]
        if q["type"] == "choice" and "send_if" in q:
            r = send_if_reason(pack, q, a)
            if r:
                out.append(r)
        elif q["type"] == "choice":
            top = max(a, key=a.get)
            p = a[top]
            opt = q["options"][top]
            if p < pack["accept_threshold"]:
                # Unsure about the type means a person looks. Never "send by default".
                out.append(Reason("model", q["id"], hold,
                                  f"model unsure of the email type (top {top} at {p:.2f})", soft=True))
            elif opt["route"] == "return" and p < float(q.get("return_at", pack["accept_threshold"])):
                out.append(Reason("model", q["id"], hold,
                                  f"possibly {top} at {p:.2f}, under return_at {q.get('return_at')}: a person decides",
                                  opt.get("flagged", ""), opt.get("why", ""), opt.get("fix", ""), soft=True))
            else:
                out.append(Reason("model", q["id"], opt["route"], f"email type {top} at {p:.2f}",
                                  opt.get("flagged", ""), opt.get("why", ""), opt.get("fix", "")))
        elif q["type"] == "noul" and q.get("flag_if_true") and not q.get("route_if_true"):
            continue   # a flag, not a route: see model_flags
        elif q["type"] == "noul":
            p = a["true"]
            return_at, hold_at = cutoffs(q)
            route = q["route_if_true"]
            if route == "return" and return_at is not None:
                if p >= return_at:
                    out.append(Reason("model", q["id"], "return", f"{q['id']} at {p:.2f}, return_at {return_at:.2f}",
                                      q.get("flagged", ""), q.get("why", ""), q.get("fix", "")))
                elif p >= hold_at:
                    out.append(Reason("model", q["id"], hold,
                                      f"possibly {q['id']} at {p:.2f}, between hold_at {hold_at:.2f} and return_at "
                                      f"{return_at:.2f}: a person decides",
                                      q.get("flagged", ""), q.get("why", ""), q.get("fix", ""), soft=True))
            elif p >= hold_at:
                out.append(Reason("model", q["id"], route, f"{q['id']} at {p:.2f}, hold_at {hold_at:.2f}",
                                  q.get("flagged", ""), q.get("why", ""), q.get("fix", "")))
    return out


def send_if_reason(pack: dict, q: dict, a: dict[str, float]) -> Reason | None:
    """A choice question with `send_if: {option, at}` and `floor`. One line:
    send only if P(option) >= at; else the strictest other option with P >= floor;
    if no other option reaches floor, hold (the model is unsure)."""
    order = pack.get("routes") or ROUTE_ORDER
    ok, at, floor = q["send_if"]["option"], float(q["send_if"]["at"]), float(q["floor"])
    if a.get(ok, 0.0) >= at:
        return None
    cands = [o for o, p in a.items() if o != ok and o in q["options"] and p >= floor]
    if not cands:
        return Reason("model", q["id"], pack.get("hold_route", "hold_compliance"),
                      f"P({ok}) {a.get(ok, 0.0):.2f} < {at:.2f} and no other option at or above {floor:.2f}: a person decides")
    pick = max(cands, key=lambda o: (order.index(q["options"][o]["route"]), a[o]))
    opt = q["options"][pick]
    return Reason("model", q["id"], opt["route"],
                  f"P({ok}) {a.get(ok, 0.0):.2f} < {at:.2f}; strictest at or above {floor:.2f}: {pick} {a[pick]:.2f}",
                  opt.get("flagged", ""), opt.get("why", ""), opt.get("fix", ""))


def model_flags(pack: dict, answers: dict) -> list[dict]:
    """Flags: a yes-or-no question with `flag_if_true: <queue>` lists the email for that queue when
    P(yes) >= hold_at. One line: flag if P(yes) >= hold_at. Alone it stops nothing (the email is sent);
    with `route_if_true` as well, the email also takes that route at the same cut-off, and the flag
    stays in the check record."""
    out = []
    for q in pack["questions"]:
        if q["type"] == "noul" and q.get("flag_if_true") and q["id"] in answers:
            p = answers[q["id"]]["true"]
            if p >= cutoffs(q)[1]:
                out.append({"question": q["id"], "queue": q["flag_if_true"], "p": round(p, 3)})
    return out


def urgency(pack: dict, answers: dict) -> str:
    """The `urgency_question`'s most likely level, for queue order only; it routes nothing.
    Answers keyed by level text or by level index are both read."""
    qid = pack.get("urgency_question")
    q = next((x for x in pack["questions"] if x["id"] == qid), None)
    if not q or qid not in answers or not answers[qid]:
        return ""
    levels = list(q.get("level_names") or q["levels"])
    a = {(levels[int(k)] if str(k).isdigit() and int(k) < len(levels) else k): v for k, v in answers[qid].items()}
    return max(a, key=a.get)
