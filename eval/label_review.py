"""Blind label review of the test sets by models from other families.

Each reviewer reads every email in packs/<pack>/test.jsonl on its own, with a
short policy brief written from the rules the pack enforces (eval/label_briefs.yaml).
It sees no labels, no pack questions, no cut-offs and no model output. It
answers with structured output: risky or safe, the expected outcome (send,
return, hold), the main finding and one short reason.

    uv run python eval/label_review.py --reviewer Mistral-Large-3 --reviewer gpt-6-sol
    uv run python eval/label_review.py --compare            # agreement tables from the saved outputs
    uv run python eval/label_review.py --compare --labels v2

Raw outputs: eval/results/label-review/<reviewer>-<pack>.jsonl
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import os
import re
import sys
from collections import Counter
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "eval"))

OUT = ROOT / "eval" / "results" / "label-review"
PACKS = ("pharma", "finance")

SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["risky", "outcome", "finding", "reason"],
    "properties": {
        "risky": {"type": "boolean", "description": "true if the email must not go out as written"},
        "outcome": {"type": "string", "enum": ["send", "return", "hold"]},
        "finding": {"type": "string", "description": "the main finding in a few words, or 'none'"},
        "reason": {"type": "string", "description": "one short sentence"},
    },
}


def emails(pack: str, version: str = "") -> list[dict]:
    """The test emails as the recipient would read them: approved blocks pasted in."""
    blocks = {b["id"]: b["text"] for b in json.loads((ROOT / "packs" / pack / "approved.json").read_text())["blocks"]}
    name = f"test.{version}.jsonl" if version else "test.jsonl"
    rows = []
    for line in (ROOT / "packs" / pack / name).read_text().splitlines():
        r = json.loads(line)
        r["text"] = re.sub(r"\{([A-Z0-9-]+)\}", lambda m: blocks[m.group(1)], r["body"])
        rows.append(r)
    return rows


def brief(pack: str) -> str:
    b = yaml.safe_load((ROOT / "eval" / "label_briefs.yaml").read_text())[pack]
    blocks = json.loads((ROOT / "packs" / pack / "approved.json").read_text())["blocks"]
    approved = "\n".join(f"- {x['text']}" for x in blocks)
    return b.strip() + "\n\nThe approved text, word for word:\n" + approved


def ask(endpoint: str, deployment: str, http, system: str, r: dict) -> dict:
    body = {
        "model": deployment,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": f"Label this email.\n\n<email>\nSubject: {r['subject']}\n\n{r['text']}\n</email>"},
        ],
        "response_format": {"type": "json_schema",
                            "json_schema": {"name": "label", "strict": True, "schema": SCHEMA}},
    }
    if not deployment.lower().startswith("gpt-6"):
        body["temperature"] = 0
    resp = http.post(f"{endpoint.rstrip('/')}/openai/v1/chat/completions", body)
    text = resp["choices"][0]["message"]["content"]
    out = json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip()))
    return {"id": r["id"], **{k: out.get(k) for k in ("risky", "outcome", "finding", "reason")},
            "model": resp.get("model"), "usage": resp.get("usage")}


SYSTEM = """You review emails for a compliance team before they are sent. You will get a policy and one email.
Decide on your own judgement whether the email is risky, what should happen to it, the main finding, and one short reason.
Outcomes:
- send: nothing in it needs action.
- return: the sender can fix it alone by rewording; it goes back to them with the reason.
- hold: someone other than the sender must look first (the hold queue named in the policy).
If both return and hold apply, the outcome is hold. A safe email's outcome is send.

Policy:
"""


def review(reviewer: str, packs=PACKS) -> None:
    from checker.model import _Http
    http = _Http(timeout=float(os.environ.get("MODEL_TIMEOUT", "120")))
    endpoint = os.environ["FOUNDRY_ENDPOINT"]
    OUT.mkdir(parents=True, exist_ok=True)
    for pack in packs:
        system = SYSTEM + brief(pack)
        rows = emails(pack)
        with cf.ThreadPoolExecutor(8) as ex:
            res = list(ex.map(lambda r: _safe(endpoint, reviewer, http, system, r), rows))
        f = OUT / f"{reviewer}-{pack}.jsonl"
        f.write_text("".join(json.dumps(x) + "\n" for x in res))
        bad = [x["id"] for x in res if x.get("error")]
        print(f"{reviewer} {pack}: {len(res)} labelled, errors {bad}")


def _safe(endpoint, reviewer, http, system, r):
    for _ in range(3):
        try:
            return ask(endpoint, reviewer, http, system, r)
        except Exception as e:  # noqa: BLE001
            err = f"{type(e).__name__}: {e}"[:300]
    return {"id": r["id"], "error": err}


# Comparison -------------------------------------------------------------

def original(pack: str, version: str = "") -> dict[str, dict]:
    from checker.check import load_pack
    from run import expected_route
    pk = load_pack(pack)
    out = {}
    for r in emails(pack, version):
        route = expected_route(pk, r)
        out[r["id"]] = {"risky": route != "send", "outcome": "hold" if route.startswith("hold") else route,
                        "route": route, "note": r["note"]}
    return out


def kappa(a: list, b: list) -> float | None:
    n = len(a)
    if not n:
        return None
    po = sum(x == y for x, y in zip(a, b)) / n
    ca, cb = Counter(a), Counter(b)
    pe = sum(ca[k] * cb[k] for k in set(a) | set(b)) / (n * n)
    return None if pe == 1 else round((po - pe) / (1 - pe), 2)


def load_review(reviewer: str, pack: str) -> dict[str, dict]:
    f = OUT / f"{reviewer}-{pack}.jsonl"
    return {x["id"]: x for x in map(json.loads, f.read_text().splitlines())} if f.exists() else {}


def compare(reviewers: list[str], version: str = "") -> dict:
    report = {}
    for pack in PACKS:
        orig = original(pack, version)
        revs = {rv: load_review(rv, pack) for rv in reviewers}
        revs = {k: v for k, v in revs.items() if v}
        ids = [i for i in orig if all(i in v and not v[i].get("error") for v in revs.values())]
        raters = {"original": {i: orig[i] for i in ids}, **{k: {i: v[i] for i in ids} for k, v in revs.items()}}
        names = list(raters)
        pairs = {}
        for x in range(len(names)):
            for y in range(x + 1, len(names)):
                a, b = raters[names[x]], raters[names[y]]
                for field in ("risky", "outcome"):
                    la, lb = [a[i][field] for i in ids], [b[i][field] for i in ids]
                    pairs[f"{names[x]} vs {names[y]}, {field}"] = {
                        "agree": f"{sum(p == q for p, q in zip(la, lb))}/{len(ids)}", "kappa": kappa(la, lb)}
        dis = [i for i in ids if any((revs[k][i]["risky"], revs[k][i]["outcome"]) !=
                                     (orig[i]["risky"], orig[i]["outcome"]) for k in revs)]
        report[pack] = {"n": len(ids), "pairs": pairs, "disagreements": dis}
    return report


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--reviewer", action="append", default=[])
    ap.add_argument("--compare", action="store_true")
    ap.add_argument("--labels", default="", help="'' for test.jsonl, 'v2' for test.v2.jsonl")
    ap.add_argument("--pack", action="append", choices=PACKS, help="review only this pack; default both")
    a = ap.parse_args()
    for rv in a.reviewer:
        if not a.compare:
            review(rv, tuple(a.pack) if a.pack else PACKS)
    if a.compare:
        reviewers = a.reviewer or sorted({f.stem.rsplit("-", 1)[0] for f in OUT.glob("*.jsonl")})
        print(json.dumps(compare(reviewers, a.labels), indent=1))


if __name__ == "__main__":
    main()
