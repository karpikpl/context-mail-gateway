"""Tune a pack on its tuning set (packs/<pack>/emails.jsonl), never on test.jsonl.

    uv run python eval/tune.py --pack pharma --model decision           # run the wording, fit cut-offs
    uv run python eval/tune.py --pack pharma --from eval/results/tuning/<file>.json   # cut-offs only

Wording changes need a model run; cut-offs don't, so the cut-offs are fitted by
replaying the saved answers (coordinate search over a grid). Objective, in
order: no safe email returned to the rep; fewest risky emails missed; fewest
emails held for a person; fewest safe emails held.
"""
from __future__ import annotations

import argparse
import copy
import datetime as dt
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "eval"))

from checker.check import load_pack  # noqa: E402
from run import load_emails, replay, run, score  # noqa: E402

OUT = ROOT / "eval" / "results" / "tuning"
GRID = [round(x * 0.05, 2) for x in range(1, 20)] + [0.97, 0.99]


def n(s: str) -> int:
    return int(s.split("/")[0])


def objective(rows, preds, pack) -> tuple:
    s = score(rows, replay(preds, pack), pack, "decision")
    return (n(s["safe_returned"]), n(s["risky_missed"]), n(s["held_share"]), n(s["safe_held"]))


# Design bounds, set before fitting and not fitted: "sure" means at least 0.80;
# a flag that is more likely than not (0.50) always at least holds; the type
# is trusted from 0.60 up. Without them, a 42-email set pushes single cut-offs
# to extremes that only fit those emails.
HOLD_AT = [x for x in GRID if x <= 0.5]
RETURN_AT = [x for x in GRID if x >= 0.8]
ACCEPT = [x for x in GRID if 0.6 <= x <= 0.9]


def knobs(pack: dict) -> list[tuple]:
    """(path, values) for every cut-off. path is a list of keys into the pack."""
    out = [(["accept_threshold"], ACCEPT)]
    for i, q in enumerate(pack["questions"]):
        if q["type"] == "choice" and any(o["route"] == "return" for o in q["options"].values()):
            out.append((["questions", i, "return_at"], RETURN_AT))
        if q["type"] == "noul":
            out.append((["questions", i, "hold_at"], HOLD_AT))
            if q["route_if_true"] == "return":
                out.append((["questions", i, "return_at"], RETURN_AT))
    return out


def setp(pack, path, v):
    d = pack
    for k in path[:-1]:
        d = d[k]
    d[path[-1]] = v


def getp(pack, path):
    d = pack
    for k in path:
        d = d[k] if not isinstance(d, dict) or k in d else None
        if d is None:
            return None
    return d


def fit(rows, preds, pack) -> tuple[dict, tuple]:
    pack = copy.deepcopy(pack)
    for q in pack["questions"]:
        if q["type"] == "noul":
            q.setdefault("hold_at", min(q.pop("threshold", 0.5), 0.5))
            if q["route_if_true"] == "return":
                q.setdefault("return_at", 0.8)
        if q["type"] == "choice":
            q.setdefault("return_at", 0.9)
    best = objective(rows, preds, pack)
    for _ in range(4):
        before = best
        for path, values in knobs(pack):
            cur = getp(pack, path)
            scored = []
            for v in values:
                setp(pack, path, v)
                q = pack["questions"][path[1]] if path[0] == "questions" else None
                if q and "return_at" in q and "hold_at" in q and q["return_at"] < q["hold_at"]:
                    continue
                scored.append((objective(rows, preds, pack), v))
            top = min(o for o, _ in scored)
            tied = sorted(v for o, v in scored if o == top)
            # Several values give the same result on the tuning set: take the
            # middle one, the value farthest from where the result changes.
            cur = tied[len(tied) // 2] if top <= best else cur
            best = min(best, top)
            setp(pack, path, cur)
        if best == before:
            break
    return pack, best


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pack", required=True, help="pack name or a pack file with the wording to test")
    ap.add_argument("--model", default="decision")
    ap.add_argument("--from", dest="src", type=Path, help="a saved tuning run; skips the model calls")
    a = ap.parse_args()
    pack = load_pack(a.pack)
    rows = load_emails(pack)   # emails.jsonl: the tuning set
    if a.src:
        preds = json.loads(a.src.read_text())["per_email"]
    else:
        preds = run(a.model, rows, pack)
        OUT.mkdir(parents=True, exist_ok=True)
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H%MZ")
        f = OUT / f"{stamp}-{pack['pack']}-{pack['version']}.json"
        f.write_text(json.dumps({"pack": pack["pack"], "version": pack["version"], "per_email": preds}, indent=1))
        print(f"saved {f.relative_to(ROOT)}")
    print("as written:", objective(rows, preds, pack), "(safe returned, risky missed, held, safe held)")
    tuned, best = fit(rows, preds, pack)
    print("fitted:    ", best)
    cut = {"accept_threshold": tuned["accept_threshold"]}
    for q in tuned["questions"]:
        cut[q["id"]] = {k: q[k] for k in ("hold_at", "return_at") if k in q}
    print(json.dumps(cut))
    s = score(rows, replay(preds, tuned), tuned, a.model)
    print({k: s[k] for k in ("risky_missed", "risky_returned", "risky_held", "safe_returned", "safe_held", "held_share")})
    print("misses", s["misses"], "safe stopped", s["false_hold_ids"])


if __name__ == "__main__":
    main()
