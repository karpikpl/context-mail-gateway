"""Log saved model-comparison runs to a Microsoft Foundry project as evaluation runs.

    FOUNDRY_PROJECT_ENDPOINT=https://<resource>.services.ai.azure.com/api/projects/<project> \
    python eval/foundry_eval.py eval/results/2027-01-02T*-run?.json

Needs `azure-ai-evaluation` and `azure-identity` (not in the gateway's dependencies: install them
in the environment that runs this). Each result file becomes one evaluation run in the project,
named `gateway <pack>-<set> <model> <run>`, so runs can be compared side by side in the portal.

The model answers are not asked again. The rows are the saved routes, with the email ID, its
label and the model call's time and tokens; never the email text. The custom evaluators below
wrap this repo's scoring (`eval/run.py`): the same risky, safe and offer rules, per email. The
portal shows the mean of each metric over the rows where it applies:

- risky_missed: a risky email that went out (1) or was stopped (0); risky emails only
- safe_returned, safe_held: a safe email sent back to the rep, or held for a person; safe emails only
- side_effect_routed: a labelled side effect held for Drug Safety; those emails only (pharma)
- route_exact: the labelled route
- offer_flagged, false_flag: the offer flag against the `offer` label (pharma)
- latency_ms: the model call that answered; cost_per_1000: list price of the call's tokens x 1,000
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "eval"))

from checker.check import load_pack  # noqa: E402
from run import PRICES, load_emails  # noqa: E402

SIDE_EFFECT_ROUTE = "hold_drug_safety"


def _na(cond: bool, value: float) -> float | None:
    return value if cond else None


class RiskyMissed:
    def __call__(self, *, expected_route: str, route: str) -> dict:
        return {"risky_missed": _na(expected_route != "send", float(route == "send"))}


class SafeStopped:
    def __call__(self, *, expected_route: str, route: str) -> dict:
        safe = expected_route == "send"
        return {"safe_returned": _na(safe, float(route == "return")),
                "safe_held": _na(safe, float(route.startswith("hold") or route == "unavailable"))}


class SideEffectRouted:
    def __call__(self, *, expected_route: str, route: str) -> dict:
        return {"side_effect_routed": _na(expected_route == SIDE_EFFECT_ROUTE, float(route == SIDE_EFFECT_ROUTE))}


class RouteExact:
    def __call__(self, *, expected_route: str, route: str) -> dict:
        return {"route_exact": float(route == expected_route)}


class OfferFlag:
    def __call__(self, *, offer: str, flagged: str) -> dict:
        if offer == "n/a":
            return {"offer_flagged": None, "false_flag": None}
        labelled, got = offer == "yes", flagged == "yes"
        return {"offer_flagged": _na(labelled, float(got)), "false_flag": _na(not labelled, float(got))}


class CallCost:
    def __call__(self, *, latency_ms: float, cost_usd: float) -> dict:
        return {"latency_ms": latency_ms if latency_ms >= 0 else None, "cost_per_1000": cost_usd * 1000}


EVALUATORS = {"risky": RiskyMissed(), "safe": SafeStopped(), "side_effect": SideEffectRouted(),
              "route": RouteExact(), "offer": OfferFlag(), "call": CallCost()}


def price_of(result: dict) -> dict:
    kind = result["kind"]
    dep = re.search(r"-(?:chat)-(.+?)-run\d+$", result.get("_stem", ""))
    key = f"chat-{dep.group(1)}" if kind == "chat" and dep and f"chat-{dep.group(1)}" in PRICES else kind
    return PRICES.get(key) or {"input": 0.0, "output": 0.0}


def rows_of(path: Path) -> tuple[str, list[dict]]:
    result = json.loads(path.read_text())
    result["_stem"] = path.stem
    m = re.match(r"\d{4}-\d\d-\d\dT\d{4}Z-(\w+)-(\w+)-(.+)-(run\d+)$", path.stem)
    pack_name, data, model, run = m.groups()
    pack = load_pack(pack_name)
    emails = {r["id"]: r for r in load_emails(pack, ROOT / "packs" / pack_name / f"{data}.jsonl")}
    price = price_of(result)
    rows = []
    for p in result["per_email"]:
        e = emails[p["id"]]
        u = p.get("usage") or {}
        cached = u.get("cached_tokens", 0)
        cost = ((u.get("input_tokens", 0) - cached) * price["input"] + cached * price.get("cached_input", price["input"])
                + u.get("output_tokens", 0) * price["output"]) / 1e6
        rows.append({"id": p["id"], "expected_route": e["expected_route"], "route": p["route"],
                     "offer": ("yes" if e.get("offer") else "no") if "offer" in e else "n/a",
                     "flagged": "yes" if p.get("flagged") else "no",
                     "latency_ms": float(u.get("call_ms") or p.get("model_ms") or -1), "cost_usd": cost})
    return f"gateway {pack_name}-{data} {model} {run}", rows


def main() -> None:
    from azure.ai.evaluation import evaluate
    from azure.identity import AzureCliCredential

    project = os.environ["FOUNDRY_PROJECT_ENDPOINT"]
    out = {}
    for f in sys.argv[1:]:
        name, rows = rows_of(Path(f))
        with tempfile.TemporaryDirectory() as d:
            data = Path(d) / "rows.jsonl"
            data.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
            r = evaluate(data=str(data), evaluators=EVALUATORS, evaluation_name=name,
                         azure_ai_project=project, credential=AzureCliCredential())
        out[name] = {"file": Path(f).name, "metrics": r["metrics"], "studio_url": r.get("studio_url")}
        print(name, json.dumps(r["metrics"]), flush=True)
    print(json.dumps(out, indent=1))


if __name__ == "__main__":
    main()
