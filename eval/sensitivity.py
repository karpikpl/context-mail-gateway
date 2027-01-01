"""How much the answers move when the questions are reworded or reordered.

Microsoft's documentation for Microsoft-Decision-1.1 says scores can change
with how questions and options are phrased or ordered. This measures it on
the pack's labelled emails:

- original: the pack as it is
- paraphrase 1 and 2: every question and option reworded (packs/<pack>/paraphrases.yaml)
- reversed: the original wording with the option order reversed

For each variant: recall, false holds, how many routes differ from the
original, and the mean and largest change in the probabilities.

    uv run python eval/sensitivity.py --pack finance --model decision --save
"""
from __future__ import annotations

import argparse
import copy
import datetime as dt
import json
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "eval"))

from checker.check import load_pack  # noqa: E402
from run import load_emails, run, score  # noqa: E402


def variants(pack: dict) -> dict[str, dict]:
    para = yaml.safe_load((Path(pack["_dir"]) / "paraphrases.yaml").read_text())
    out = {"original": pack}
    for i in (0, 1):
        p = copy.deepcopy(pack)
        for q in p["questions"]:
            alt = para.get(q["id"])
            if not alt:
                continue   # a question that routes nothing (queue order) keeps its wording
            q["instructions"] = alt["instructions"][i]
            for opt, v in q.get("options", {}).items():
                v["criteria"] = alt["options"][opt][i]
        out[f"paraphrase {i + 1}"] = p
    r = copy.deepcopy(pack)
    for q in r["questions"]:
        if "options" in q:
            q["options"] = dict(reversed(list(q["options"].items())))
    out["reversed order"] = r
    return out


def probs(p: dict) -> dict[str, float]:
    d = {f"flag:{k}": v for k, v in (p.get("flags") or {}).items()}
    if p.get("email_type_p") is not None:
        d["type_top"] = p["email_type_p"]
    for qid, a in (p.get("answers") or {}).items():
        if qid != "email_type" and "true" not in a and qid != "urgency":
            d.update({f"{qid}:{o}": v for o, v in a.items()})
    return d


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pack", default="pharma")
    ap.add_argument("--model", default="decision")
    ap.add_argument("--save", action="store_true")
    a = ap.parse_args()
    pack = load_pack(a.pack)
    rows = load_emails(pack)
    results, base = {}, None
    for name, p in variants(pack).items():
        preds = run(a.model, rows, p)
        s = score(rows, preds, p, a.model)
        entry = {"recall_stopped": s["recall_stopped"], "false_holds": s["false_holds"],
                 "right_outcome_on_risky": s["right_outcome_on_risky"], "email_type_right": s["email_type_right"], "unavailable": s["unavailable"],
                 "per_email": preds}
        if base is None:
            base = {x["id"]: x for x in preds}
        else:
            flips, deltas, type_changed = [], [], 0
            for x in preds:
                b = base[x["id"]]
                if x["route"] != b["route"]:
                    flips.append(x["id"])
                if x.get("email_type") and b.get("email_type") and x["email_type"] != b["email_type"]:
                    type_changed += 1
                pb, px = probs(b), probs(x)
                for k in pb.keys() & px.keys():
                    if not k.startswith("type_top") or x.get("email_type") == b.get("email_type"):
                        deltas.append(abs(pb[k] - px[k]))
            entry.update({"route_changes": f"{len(flips)}/{len(preds)}", "route_change_ids": flips,
                          "email_type_changes": type_changed,
                          "mean_abs_prob_change": round(sum(deltas) / len(deltas), 3) if deltas else None,
                          "max_abs_prob_change": round(max(deltas), 3) if deltas else None})
        results[name] = entry
        print(f"{name:16} recall {entry['recall_stopped']:6} false holds {entry['false_holds']:6} "
              f"route changes {entry.get('route_changes', '-'):6} unavailable {entry['unavailable']} mean |dp| {entry.get('mean_abs_prob_change', '-')} "
              f"max |dp| {entry.get('max_abs_prob_change', '-')}")
    if a.save:
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H%MZ")
        out = ROOT / "eval" / "results" / f"{stamp}-sensitivity-{a.pack}-{a.model}.json"
        out.write_text(json.dumps({"run_at": stamp, "pack": a.pack, "model": a.model, "results": results}, indent=2))
        print(f"saved {out.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
