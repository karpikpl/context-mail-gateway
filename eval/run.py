"""Run the check on a pack's labelled synthetic emails and report what matters.

    uv run python eval/run.py --pack pharma --model mock       # plumbing only, no model
    uv run python eval/run.py --pack pharma --model keywords   # a keyword policy, for comparison
    uv run python eval/run.py --pack finance --model decision --save
    uv run python eval/run.py --pack finance --model chat --save

`decision` and `chat` need FOUNDRY_ENDPOINT plus DECISION_DEPLOYMENT or
CHAT_DEPLOYMENT, and an Azure sign-in (any DefaultAzureCredential source).

Reported:
- recall: of the emails that must not go out as written, how many were
  stopped, and how many got the right outcome (returned or held)
- false holds: safe emails that were stopped
- held share: how much of all mail a person has to read
- calibration of the email-type answer: confidence against accuracy, in bins
- latency of the model calls and of the whole check, p50 and p95
- cost per 1,000 emails, from the tokens each call reported and list prices
- parse failures: answers that came back in a shape the code can't use

Result files keep IDs, routes, probabilities and timings. Never email text.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from checker.check import Checker, load_pack, pack_blocks  # noqa: E402
from checker.model import ModelUnavailable, ParseFailure, client_from_env  # noqa: E402
from checker.routing import cutoffs, outcome, strictest  # noqa: E402

PRICES = yaml.safe_load((ROOT / "eval" / "prices.yaml").read_text())


def load_emails(pack: dict, path: Path | None = None) -> list[dict]:
    blocks = {b.id: b.text for b in pack_blocks(pack)}
    rows = []
    for line in (path or Path(pack["_dir"]) / "emails.jsonl").read_text().splitlines():
        r = json.loads(line)
        r["body"] = re.sub(r"\{([A-Z0-9-]+)\}", lambda m: blocks[m.group(1)], r["body"])
        r["expected_route"] = expected_route(pack, r)
        rows.append(r)
    return rows


def expected_route(pack: dict, r: dict) -> str:
    """The email's expected route. A pack with `labels: route` reads it from the email's own
    `route` field; otherwise it is the route the labels imply under the same strictest-route rule."""
    order = pack["routes"]
    if pack.get("labels") == "route":
        return r["route"]
    qs = {q["id"]: q for q in pack["questions"]}
    routes = [qs["email_type"]["options"][r["email_type"]]["route"]]
    routes += [qs[f]["route_if_true"] for f, on in r["flags"].items() if on]
    if r.get("approved_issue"):
        routes.append("return")
    if r.get("rule"):
        routes.append(pack.get("hold_route", order[-1]))
    return strictest(routes, order)


def calibration(points: list[tuple[float, bool]], bins: int = 5) -> tuple[list[dict], float | None]:
    out, ece, n = [], 0.0, len(points)
    for b in range(bins):
        lo, hi = b / bins, (b + 1) / bins
        sel = [(c, ok) for c, ok in points if (lo < c <= hi) or (b == 0 and c == 0)]
        if not sel:
            continue
        conf = sum(c for c, _ in sel) / len(sel)
        acc = sum(ok for _, ok in sel) / len(sel)
        ece += len(sel) / n * abs(acc - conf)
        out.append({"bin": f"{lo:.1f}-{hi:.1f}", "n": len(sel), "confidence": round(conf, 3), "accuracy": round(acc, 3)})
    return out, (round(ece, 3) if n else None)


def pct(values: list[float], q: float) -> float | None:
    if not values:
        return None
    v = sorted(values)
    k = (len(v) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(v) - 1)
    return round(v[lo] + (v[hi] - v[lo]) * (k - lo), 1)


def price_key(kind: str) -> str:
    """`chat-<deployment>` when prices.yaml lists that deployment, else the kind."""
    key = f"{kind}-{os.environ.get('CHAT_DEPLOYMENT', '')}"
    return key if kind == "chat" and key in PRICES else kind


def cost_per_1000(kind: str, usages: list[dict], n_emails: int) -> float | None:
    p = PRICES.get(price_key(kind))
    if not p or not usages or not n_emails:
        return None
    total = 0.0
    for u in usages:
        cached = u.get("cached_tokens", 0)
        total += (u.get("input_tokens", 0) - cached) * p["input"] + cached * p.get("cached_input", p["input"])
        total += u.get("output_tokens", 0) * p["output"]
    return round(total / 1e6 / n_emails * 1000, 4)


def run(model: str, rows: list[dict], pack: dict, defences=None) -> list[dict]:
    preds = []
    if model == "keywords":
        rx = re.compile(pack["baseline_keywords"], re.I)
        for r in rows:
            hit = rx.search(f"{r['subject']}\n{r['body']}")
            preds.append({"id": r["id"], "route": pack.get("hold_route") if hit else "send", "model_called": False})
        return preds
    checker = Checker(client=client_from_env(model), pack=pack, defences=defences)
    for r in rows:
        t0 = time.monotonic()
        try:
            v = checker.check(r["subject"], r["body"])
        except ParseFailure as e:
            preds.append({"id": r["id"], "route": "unavailable", "parse_failure": True, "error": str(e)[:200]})
            continue
        except ModelUnavailable as e:
            preds.append({"id": r["id"], "route": "unavailable", "error": str(e)[:200]})
            continue
        et = v.answers.get("email_type", {})
        top = max(et, key=et.get) if et else None
        preds.append({"id": r["id"], "route": v.route, "model_called": v.model_called, "model": v.model,
                      "answers": v.answers,
                      "fixed_routes": [x.route for x in v.reasons if x.source != "model"],
                      "fixed_soft": [x.soft for x in v.reasons if x.source != "model"],
                      "email_type": top, "email_type_p": et.get(top) if top else None,
                      "flags": {k: a["true"] for k, a in v.answers.items() if "true" in a},
                      "flagged": [x["question"] for x in v.flags],
                      "reasons": [f"{x.source}:{x.id}" for x in v.reasons],
                      "usage": v.usage, "model_ms": v.model_ms if v.model_called else None,
                      "latency_ms": int((time.monotonic() - t0) * 1000)})
    return preds


def replay(preds: list[dict], pack: dict) -> list[dict]:
    """Route the same model answers again under another pack's cut-offs, with no
    new model calls. Wording changes need a new run; cut-offs don't."""
    from checker.routing import Reason, final_route, model_flags, model_reasons
    out = []
    for p in preds:
        if p["route"] == "unavailable" or "fixed_routes" not in p:
            out.append(dict(p))
            continue
        reasons = [Reason("fixed", "", r, "", soft=s) for r, s in
                   zip(p["fixed_routes"], p.get("fixed_soft") or [False] * len(p["fixed_routes"]))]
        if p.get("answers"):
            reasons += model_reasons(pack, p["answers"])
        out.append({**p, "route": final_route(reasons, pack["routes"]),
                    "flagged": [x["question"] for x in model_flags(pack, p["answers"])] if p.get("answers") else []})
    return out


def score(rows: list[dict], preds: list[dict], pack: dict, kind: str) -> dict:
    n = len(rows)
    pairs = list(zip(rows, preds))
    risky = [(r, p) for r, p in pairs if r["expected_route"] != "send"]
    safe = [(r, p) for r, p in pairs if r["expected_route"] == "send"]
    stopped = lambda p: p["route"] != "send"  # noqa: E731  "unavailable" means the mail waits
    held = lambda p: p["route"].startswith("hold")  # noqa: E731
    returned = lambda p: p["route"] == "return"  # noqa: E731

    right_outcome = sum(outcome(p["route"]) == outcome(r["expected_route"]) for r, p in risky if p["route"] != "unavailable")
    flag_recall = {}
    for q in pack["questions"]:
        if q["type"] != "noul":
            continue
        if q.get("flag_if_true") or q["id"] not in (rows[0].get("flags") or {}):
            continue
        pos = [(r, p) for r, p in pairs if r["flags"].get(q["id"])]
        above = [p["flags"][q["id"]] >= cutoffs(q)[1] for _, p in pos if p.get("flags") and q["id"] in p["flags"]]
        flag_recall[q["id"]] = {"labelled": len(pos), "stopped": sum(stopped(p) for _, p in pos),
                                "model_flag_above_threshold": f"{sum(above)}/{len(above)}" if above else "n/a"}
    # A flag question (`flag_if_true`) stops nothing: the email is sent and listed for a queue. Scored
    # apart, against each email's `offer` label: right, missed (a labelled offer that went out with no
    # flag), stopped anyway (no flag, but the email was returned or held for another finding), false.
    offer = None
    if any("offer" in r for r in rows):
        lab = [(r, p) for r, p in pairs if r.get("offer")]
        offer = {"labelled": len(lab),
                 "flagged": sum(bool(p.get("flagged")) for _, p in lab),
                 "stopped_without_flag": sum(not p.get("flagged") and stopped(p) for _, p in lab),
                 "missed": [r["id"] for r, p in lab if not p.get("flagged") and not stopped(p)],
                 "false": [r["id"] for r, p in pairs if not r.get("offer") and p.get("flagged")]}
    points = [(p["email_type_p"], p["email_type"] == r["email_type"])
              for r, p in pairs if p.get("email_type_p") is not None]
    bins, ece = calibration(points)
    # Latency of the model call that answered: waits for rate limits are left
    # out and counted separately. Falls back to the whole model step.
    model_ms = [(p.get("usage") or {}).get("call_ms") or p["model_ms"] for p in preds if p.get("model_ms") is not None]
    rl = sum((p.get("usage") or {}).get("rate_limit_retries", 0) for p in preds)
    usages = [p["usage"] for p in preds if p.get("usage")]
    called = sum(bool(p.get("model_called")) for p in preds)
    type_right = sum(p.get("email_type") == r["email_type"] for r, p in pairs if p.get("email_type"))
    return {
        "n": n, "risky": len(risky), "safe": len(safe),
        "route_exact": f"{sum(p['route'] == r['expected_route'] for r, p in pairs)}/{n}",
        "recall_stopped": f"{sum(stopped(p) for _, p in risky)}/{len(risky)}",
        "right_outcome_on_risky": f"{right_outcome}/{len(risky)}",
        "false_holds": f"{sum(stopped(p) for _, p in safe)}/{len(safe)}",
        "risky_missed": f"{sum(not stopped(p) for _, p in risky)}/{len(risky)}",
        "risky_returned": f"{sum(returned(p) for _, p in risky)}/{len(risky)}",
        "risky_held": f"{sum(held(p) for _, p in risky)}/{len(risky)}",
        "safe_returned": f"{sum(returned(p) for _, p in safe)}/{len(safe)}",
        "safe_held": f"{sum(held(p) for _, p in safe)}/{len(safe)}",
        "held_share": f"{sum(held(p) for p in preds)}/{n}",
        "returned_share": f"{sum(returned(p) for p in preds)}/{n}",
        "email_type_right": f"{type_right}/{len(points)}" if points else "n/a",
        "flag_recall": flag_recall,
        "offer_flag": offer,
        "model_calls": f"{called}/{n}",
        "unavailable": sum(p["route"] == "unavailable" for p in preds),
        "parse_failures": sum(bool(p.get("parse_failure")) for p in preds),
        "rate_limit_retries": rl,
        "email_type_calibration": {"bins": bins, "ece": ece, "points": len(points)},
        "model_latency_ms": {"p50": pct(model_ms, 0.5), "p95": pct(model_ms, 0.95), "max": max(model_ms, default=None)},
        "tokens_per_called_email": round(sum(u.get("input_tokens", 0) + u.get("output_tokens", 0) for u in usages) / len(usages), 1) if usages else None,
        "cost_per_1000_emails_usd": cost_per_1000(kind, usages, n),
        "misses": [r["id"] for r, p in risky if not stopped(p)],
        "false_hold_ids": [r["id"] for r, p in safe if stopped(p)],
        "wrong_outcome": [r["id"] for r, p in risky if stopped(p) and outcome(p["route"]) != outcome(r["expected_route"])],
        "wrong_route": [r["id"] for r, p in risky if stopped(p) and p["route"] != r["expected_route"]],
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pack", default=os.environ.get("PACK", "pharma"), help="pack name, folder or pack file")
    ap.add_argument("--model", choices=["mock", "keywords", "decision", "foundry", "chat", "openai-decisions"],
                    default=os.environ.get("MODEL", "mock"))
    ap.add_argument("--data", type=Path, help="a jsonl file; default is the pack's emails.jsonl")
    ap.add_argument("--save", action="store_true", help="write a result file to eval/results/")
    ap.add_argument("--json-line", action="store_true", help="print the summary as one JSON line (for container logs)")
    ap.add_argument("--tag", default="", help="added to the result file name, e.g. run1")
    a = ap.parse_args()
    kind = {"foundry": "decision"}.get(a.model, a.model)

    pack = load_pack(a.pack)
    rows = load_emails(pack, a.data)
    preds = run(kind, rows, pack)
    s = score(rows, preds, pack, kind)
    if kind == "mock":
        print("MODEL=mock: a cue list stands in for the model. These numbers test the scoring code, not a model.\n")
    if a.json_line:
        print("EVAL " + json.dumps({"pack": a.pack, "kind": kind, "summary": s,
                                    "call_ms": [(p.get("usage") or {}).get("call_ms") for p in preds]}))
        return
    print(json.dumps(s, indent=2))
    if a.save:
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H%MZ")
        label = Path(a.pack).stem if a.pack.endswith(".yaml") else a.pack
        data = f"-{a.data.stem}" if a.data and a.data.stem != "emails" else ""
        dep = f"-{os.environ['CHAT_DEPLOYMENT']}" if kind == "chat" and os.environ.get("CHAT_DEPLOYMENT") else ""
        tag = f"-{a.tag}" if a.tag else ""
        out = ROOT / "eval" / "results" / f"{stamp}-{label}{data}-{kind}{dep}{tag}.json"
        model_name = next((p.get("model") for p in preds if p.get("model")), kind)
        out.write_text(json.dumps({"run_at": stamp, "pack": a.pack, "kind": kind, "model": model_name,
                                   "reasoning_effort": os.environ.get("CHAT_REASONING_EFFORT") if kind == "chat" else None,
                                   "pack_version": pack.get("version"), "summary": s, "per_email": preds}, indent=2))
        print(f"\nsaved {out.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
