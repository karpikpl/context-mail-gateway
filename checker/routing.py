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
        if q.get("report_only"):
            # Asked and kept in the check record, but it routes nothing.
            continue
        a = answers[q["id"]]
        if q["type"] == "choice":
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
